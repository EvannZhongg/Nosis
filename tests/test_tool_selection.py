import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_core import (
    ExecutionRouter, FULL_ACCESS_AUTHORITY, MemoryManager, ProviderCapabilities,
    Session, Skill, SkillRegistry, SubagentRole, ToolCapabilityFacts, ToolCatalog,
    ToolInvocation, TurnControl, WORKSPACE_ONLY_AUTHORITY,
    ToolExecutionContext, ToolRuntimeServices, Workspace, builtin_catalog,
)
from agent_core.tools.selection import compose_tool_names
from agent_runtime.plane_manager import ExecutionPlaneManager
from agent_runtime.plugins import PluginManager
from tests.agent_fixtures import EchoTool, MockProvider
from tests.bridge_fixtures import BridgeTestCase, open_session_message
from tests.skill_fixtures import write_skill


class ToolSelectionTest(unittest.TestCase):
    def setUp(self):
        self.text = MockProvider([])
        self.vision = MockProvider([], capabilities=ProviderCapabilities(
            input_modalities=frozenset({"text", "image"}),
        ))
        self.workspace = Workspace(Path.cwd())

    def test_main_and_child_identity_must_agree_with_session_ownership(self):
        for is_main, parent_id in ((True, "parent"), (False, None)):
            with self.subTest(is_main=is_main, parent_id=parent_id):
                with self.assertRaisesRegex(ValueError, "parent_session_id"):
                    ToolRuntimeServices(
                        self.workspace, Session(), is_main=is_main, parent_session_id=parent_id,
                    )

    def test_image_tool_uses_this_agents_provider_before_auxiliary_vision(self):
        for provider, vision_provider, expected in (
            (self.text, None, ()),
            (self.text, self.vision, ("analyze_image",)),
            (self.vision, None, ("read_image",)),
            (self.vision, self.vision, ("read_image",)),
        ):
            with self.subTest(provider=provider, vision_provider=vision_provider):
                context = ToolExecutionContext(ToolRuntimeServices(
                    self.workspace, Session(), is_main=False, parent_session_id="parent",
                    input_modalities=provider.capabilities.input_modalities,
                    vision_provider=vision_provider,
                ))
                self.assertEqual(compose_tool_names(context.facts), expected)
                tools = builtin_catalog().select(("analyze_image", "read_image"), context)
                self.assertEqual(tuple(tool.name for tool in tools.definitions), expected)

    def test_selection_and_schema_share_facts_and_refresh_only_dynamic_inputs(self):
        seen = []

        class Inspect(EchoTool):
            def available(self, facts):
                seen.append(facts)
                return True

            def definition(self, facts):
                seen.append(facts)
                return super().definition(facts)

        authority = FULL_ACCESS_AUTHORITY
        router = ExecutionRouter(Mock(), Mock(), authority=lambda: authority)
        context = ToolExecutionContext(ToolRuntimeServices(
            self.workspace, Session(), execution_router=router,
        ))
        initial = context.facts
        names = compose_tool_names(initial, ("echo",))
        tools = ToolCatalog((Inspect(),)).select(names, context)
        self.assertEqual(len(tools.definitions), 1)
        self.assertIs(initial, context.services.base_facts)
        self.assertEqual(initial, ToolCapabilityFacts.from_services(context.services))
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(facts is initial for facts in seen))

        authority = WORKSPACE_ONLY_AUTHORITY
        tools.definitions_for(TurnControl(interactive=False))
        self.assertIs(seen[-1], seen[-2])
        self.assertIs(seen[-1].authority, WORKSPACE_ONLY_AUTHORITY)
        self.assertFalse(seen[-1].interactive)
        self.assertTrue(context.facts.interactive)
        self.assertIs(initial.authority, FULL_ACCESS_AUTHORITY)

    def test_child_rebinds_vision_and_memory_and_inherits_only_shared_dependencies(self):
        parent = ToolExecutionContext(ToolRuntimeServices(
            self.workspace, Session(), input_modalities=self.vision.capabilities.input_modalities,
            memory=Mock(), jobs=Mock(), ask_user=Mock(), plan=Mock(), mcp=Mock(),
            image_generator=Mock(), screenshot=Mock(), computer=Mock(),
        ), ToolInvocation(
            execution=Mock(), hook_invocation=Mock(), job_id="job", origin_turn_id="origin",
            cancellation=TurnControl(interactive=False),
        ))
        role = SubagentRole("main", "Reads", (), self.text, vision_provider=self.vision)
        child = parent.for_child(role, Session(), None, Path.cwd())
        self.assertTrue(parent.facts.is_main)
        self.assertFalse(child.facts.is_main)
        self.assertEqual(compose_tool_names(child.facts), ("analyze_image",))
        self.assertIs(child.services.vision_provider, self.vision)
        self.assertIs(child.services.mcp, parent.services.mcp)
        self.assertEqual(child.services.parent_session_id, parent.services.session.session_id)
        for name in ("memory", "jobs", "plan", "ask_user", "image_generator", "screenshot", "computer"):
            self.assertIsNone(getattr(child.services, name))
        self.assertIsNone(child.invocation.execution)
        self.assertIsNone(child.invocation.hook_invocation)
        self.assertFalse(child.invocation.interactive)
        self.assertEqual(child.invocation.job_id, "job")
        self.assertEqual(child.invocation.origin_turn_id, "origin")
        self.assertIs(child.invocation.cancellation, parent.invocation.cancellation)
        self.assertEqual(parent.facts.vision, "native")
        self.assertTrue(parent.facts.memory)

    def test_empty_skills_and_absent_memory_add_no_tools(self):
        for skills in (None, SkillRegistry()):
            with self.subTest(skills=skills):
                services = ToolRuntimeServices(
                    self.workspace, Session(), is_main=False, parent_session_id="parent", skills=skills,
                )
                self.assertEqual(compose_tool_names(services.base_facts), ())

    def test_contributor_order_and_first_occurrence_are_stable(self):
        services = ToolRuntimeServices(
            self.workspace, Session(), input_modalities=self.vision.capabilities.input_modalities,
            skills=SkillRegistry((Skill("demo", "Demo", Path.cwd()),)),
            memory=Mock(spec=MemoryManager),
        )
        names = compose_tool_names(
            services.base_facts,
            configured=("search_files", "read_file", "read_file", "read_skill"),
            dynamic_tools=("plugin__z", "remember", "plugin__a", "plugin__z", "read_file"),
        )
        self.assertEqual(names, (
            "search_files", "read_file", "read_skill", "read_image",
            "ask_user", "present_file", "update_plan",
            "plugin__z", "remember", "plugin__a",
        ))

    def test_child_derives_capabilities_without_automatic_main_tools(self):
        services = ToolRuntimeServices(
            self.workspace, Session(), is_main=False, parent_session_id="parent", agent_role="main",
            vision_provider=self.vision,
            skills=SkillRegistry((Skill("demo", "Demo", Path.cwd()),)),
            memory=Mock(spec=MemoryManager),
        )
        self.assertEqual(compose_tool_names(services.base_facts, ("read_file", "mcp__docs__echo")), (
            "read_file", "mcp__docs__echo", "analyze_image", "read_skill", "remember",
        ))


class RuntimeToolSelectionTest(BridgeTestCase):
    def test_main_and_actual_child_use_composed_schema_order(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_skill(root / "skills", "demo", name="demo")
        provider = MockProvider(["Done."], capabilities=ProviderCapabilities(
            input_modalities=frozenset({"text", "image"}),
        ))
        self.enterContext(patch.object(
            ExecutionPlaneManager, "_provider_for",
            side_effect=lambda config, *_: provider if config is not None else None,
        ))
        self.enterContext(patch.object(
            PluginManager, "load_tools", return_value=((EchoTool(),), ()),
        ))
        bridge, _ = self.make_bridge([], root)
        bridge.open_session(open_session_message(root, agent_config={
            "max_same_tool_calls": 5,
            "output_reserve_tokens": 100,
            "workspace_instruction_files": [],
            "skills": {"global_paths": ["skills"], "workspace_paths": []},
            "main_agent": {"tools": {"read_file": True, "search_history": True, "subagent": True}},
            "subagent_roles": {
                "reader": {"description": "Reads.", "tools": {"read_file": True}},
            },
        }))
        plane = bridge.host.planes.ensure(bridge.host.sessions)
        self.assertEqual(tuple(tool.name for tool in plane.agent._tools.definitions), (
            "read_file", "search_history", "subagent", "read_image", "read_skill",
            "ask_user", "present_file", "update_plan", "echo", "remember",
        ))
        context = plane.agent._tools.context
        context.services.subagents.run("reader", "Inspect", context, attachments=())
        self.assertEqual(tuple(tool.name for tool in provider.requests[0].tools), (
            "read_file", "read_image", "read_skill", "remember",
        ))
