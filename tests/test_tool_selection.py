import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from agent_core import MemoryManager, ProviderCapabilities, Skill, SkillRegistry
from agent_core.tools.selection import ToolSelectionContext, compose_tool_names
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
        self.context = ToolSelectionContext(configured=(), provider=self.text)

    def test_image_tool_uses_this_agents_provider_before_auxiliary_vision(self):
        for provider, vision_provider, expected in (
            (self.text, None, ()),
            (self.text, self.vision, ("analyze_image",)),
            (self.vision, None, ("read_image",)),
            (self.vision, self.vision, ("read_image",)),
        ):
            with self.subTest(provider=provider, vision_provider=vision_provider):
                context = replace(self.context, provider=provider,
                                  vision_provider=vision_provider, role="researcher")
                self.assertEqual(compose_tool_names(context), expected)

    def test_empty_skills_and_absent_memory_add_no_tools(self):
        for skills in (None, SkillRegistry()):
            with self.subTest(skills=skills):
                self.assertEqual(compose_tool_names(replace(
                    self.context, skills=skills, role="researcher",
                )), ())

    def test_contributor_order_and_first_occurrence_are_stable(self):
        context = replace(
            self.context,
            configured=("search_files", "read_file", "read_file", "read_skill"),
            provider=self.vision,
            skills=SkillRegistry((Skill("demo", "Demo", Path.cwd()),)),
            memory=Mock(spec=MemoryManager),
            dynamic_tools=("plugin__z", "remember", "plugin__a", "plugin__z", "read_file"),
        )
        expected = (
            "search_files", "read_file", "read_skill", "read_image",
            "ask_user", "present_file", "update_plan",
            "plugin__z", "remember", "plugin__a",
        )
        self.assertEqual(compose_tool_names(context), expected)

    def test_child_derives_capabilities_without_automatic_main_tools(self):
        # A role's name can itself be 'main'; only None denotes the main Agent.
        context = replace(
            self.context,
            configured=("read_file", "mcp__docs__echo"),
            vision_provider=self.vision,
            skills=SkillRegistry((Skill("demo", "Demo", Path.cwd()),)),
            memory=Mock(spec=MemoryManager),
            role="main",
        )
        self.assertEqual(compose_tool_names(context), (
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
            "main_agent": {"tools": {"read_file": True, "subagent": True}},
            "subagent_roles": {
                "reader": {"description": "Reads.", "tools": {"read_file": True}},
            },
        }))
        plane = bridge.host.planes.ensure(bridge.host.sessions)
        self.assertEqual(tuple(tool.name for tool in plane.agent._tools.definitions), (
            "read_file", "subagent", "read_image", "read_skill",
            "ask_user", "present_file", "update_plan", "echo", "remember",
        ))
        context = plane.agent._tools._context
        context.subagents.run("reader", "Inspect", context, attachments=())
        self.assertEqual(tuple(tool.name for tool in provider.requests[0].tools), (
            "read_file", "read_image", "read_skill", "remember",
        ))
