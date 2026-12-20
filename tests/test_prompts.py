import tempfile
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from xml.etree.ElementTree import fromstring

from agent_core import (
    LLMProvider,
    LLMResponse,
    SubagentRole,
    Workspace,
    WorkspaceInstruction,
    WorkspaceInstructions,
)
from agent_core.mcp.manager import McpServerInstructions
from agent_core.prompt_contributors import (
    PromptContributors, PromptRole, PromptSkill, SystemPromptFacts,
    available_skills, mcp_server_instructions, role_instructions, workspace_instructions,
)
from agent_core.prompting import render_subagent_prompt, render_system_prompt
from agent_core.skills import Skill, SkillRegistry


SYSTEM_TEMPLATE = "I am Nosis.\n\nCurrent workspace: {{workspace}}"
SUBAGENT_TEMPLATE = (
    "Role {{role}}: {{role_description}}\n\n"
    "Current workspace: {{workspace}}"
)


class _TextOnlyProvider(LLMProvider):
    """A role needs a provider; the prompt does not depend on which."""

    @property
    def max_context_tokens(self) -> int:
        return 1000

    def count_input_tokens(self, request) -> int:
        return 1

    def stream(self, request, on_text_delta, on_reasoning_delta=None):
        return LLMResponse(content="unused")


class PromptsTest(unittest.TestCase):
    def test_contributors_render_only_their_own_facts(self):
        workspace = Workspace(Path.cwd())
        empty = SystemPromptFacts(workspace)
        facts = SystemPromptFacts(
            workspace,
            instructions=self.instructions(workspace.path),
            skills=(PromptSkill("demo:review", "Inspect code."),),
            mcp_instructions=(McpServerInstructions("docs", "Search first."),),
            role=PromptRole("reviewer", "Review code.", "Report findings."),
        )
        for contribute, tag, selected in (
            (role_instructions, "role_instructions", {"role": facts.role}),
            (workspace_instructions, "workspace_instructions", {"instructions": facts.instructions}),
            (available_skills, "available_skills", {"skills": facts.skills}),
            (mcp_server_instructions, "mcp_server_instructions", {"mcp_instructions": facts.mcp_instructions}),
        ):
            with self.subTest(tag=tag):
                self.assertIsNone(contribute(empty))
                section = contribute(facts)
                self.assertTrue(section.startswith(f"<{tag}>\n"))
                self.assertTrue(section.endswith(f"\n</{tag}>"))
                self.assertEqual(contribute(replace(empty, **selected)), section)

    def test_fixed_placements_preserve_order_and_omit_empty_sections(self):
        workspace = Workspace(Path.cwd())
        role = SubagentRole("reviewer", "Review code.", (), _TextOnlyProvider())
        sources = PromptContributors(
            mcp=(lambda _: "last",),
            skills=(lambda _: "", lambda _: "one", lambda _: None, lambda _: "two"),
            workspace_instructions=(lambda facts: str(facts.workspace.path),),
            role=(lambda facts: facts.role.name if facts.role else None,),
        )
        for render, args, prefix in (
            (render_system_prompt, ("Main", workspace), "Main"),
            (render_subagent_prompt, ("{{role_description}}", workspace, role), "Review code.\n\nreviewer"),
        ):
            with self.subTest(render=render.__name__):
                self.assertEqual(
                    render(*args, contributors=sources),
                    f"{prefix}\n\n{workspace.path}\n\none\n\ntwo\n\nlast",
                )

    def test_contributors_share_one_immutable_snapshot_without_runtime_handles(self):
        workspace = Workspace(Path.cwd())
        registry = SkillRegistry((Skill("review", "Inspect code.", workspace.path, "demo"),))
        role = SubagentRole("reviewer", "Review code.", ("echo",), _TextOnlyProvider())
        instructions = self.instructions(workspace.path)
        servers = (McpServerInstructions("docs", "Search first."),)
        seen = []

        def observe(facts):
            seen.append(facts)
            return None

        sources = PromptContributors(role=(observe,), skills=(observe,))
        render_subagent_prompt(
            SUBAGENT_TEMPLATE, workspace, role, registry, instructions=instructions,
            mcp_instructions=servers, contributors=sources,
        )
        first, second = seen
        self.assertIs(first, second)
        self.assertEqual(first, SystemPromptFacts(
            workspace, instructions, (PromptSkill("demo:review", "Inspect code."),), servers,
            PromptRole("reviewer", "Review code.", ""),
        ))
        for obj, field in (
            (first, "workspace"), (first.role, "name"), (first.skills[0], "description"),
            (first.instructions.documents[0], "content"), (first.mcp_instructions[0], "instructions"),
        ):
            with self.subTest(field=field), self.assertRaises(FrozenInstanceError):
                setattr(obj, field, "changed")

    def test_markdown_template_values_are_literal_and_substituted_once(self):
        role = SubagentRole("a&b", "Check x < y -> z & <div>", (), _TextOnlyProvider())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "A&B-{{role}}"
            path.mkdir()
            workspace = Workspace(path)
            self.assertEqual(
                render_system_prompt(SYSTEM_TEMPLATE, workspace),
                f"I am Nosis.\n\nCurrent workspace: {workspace.path}",
            )
            self.assertEqual(
                render_subagent_prompt(SUBAGENT_TEMPLATE, workspace, role),
                f"Role {role.name}: {role.description}\n\nCurrent workspace: {workspace.path}",
            )

    def test_prompt_entries_escape_attributes_and_only_their_own_closing_delimiters(self):
        name = 'demo" source="extra&<tag>'
        body = '## Heading\n> a <= b -> <div>A & B</div> && &lt; "quoted"'

        def content(entry, block):
            return f"{body}\n</{entry}></{block} >"

        instructions = WorkspaceInstructions((
            WorkspaceInstruction(name, content("document", "workspace_instructions")),
        ), "fingerprint")
        servers = (McpServerInstructions(name, content("server", "mcp_server_instructions")),)
        role = SubagentRole(
            "reviewer", "Review", (), _TextOnlyProvider(),
            instructions=body + "</role_instructions>",
        )
        with tempfile.TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory))
            skills = SkillRegistry((Skill(name, content("skill", "available_skills"), workspace.path),))
            for render, args in (
                (render_system_prompt, (SYSTEM_TEMPLATE, workspace, skills)),
                (render_subagent_prompt, (SUBAGENT_TEMPLATE, workspace, role, skills)),
            ):
                with self.subTest(render=render.__name__):
                    prompt = render(*args, instructions=instructions, mcp_instructions=servers)
                    for block, entry, attribute in (
                        ("workspace_instructions", "document", "source"),
                        ("available_skills", "skill", "name"),
                        ("mcp_server_instructions", "server", "name"),
                    ):
                        section = prompt.split(f"<{block}>\n", 1)[1].split(f"\n</{block}>", 1)[0]
                        opening, text = section[section.index(f"<{entry} "):].split(">", 1)
                        self.assertEqual(fromstring(opening + "/>").attrib, {attribute: name})
                        self.assertEqual(text, f"{body}\n&lt;/{entry}>&lt;/{block} ></{entry}>")
                    if render is render_subagent_prompt:
                        self.assertIn(
                            f"<role_instructions>\n{body}&lt;/role_instructions>\n</role_instructions>",
                            prompt,
                        )

    def instructions(self, root: Path) -> WorkspaceInstructions:
        return WorkspaceInstructions(
            documents=(
                WorkspaceInstruction(
                    "~/.nosis/AGENTS.md", "global rule"
                ),
                WorkspaceInstruction(
                    "<workspace>/CLAUDE.md", "claude rule"
                ),
                WorkspaceInstruction(
                    "<workspace>/AGENTS.md", "agent rule"
                ),
            ),
            fingerprint="fingerprint",
        )

    def test_loads_system_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory))
            prompt = render_system_prompt(SYSTEM_TEMPLATE, workspace)

        self.assertTrue(prompt)
        self.assertIn("I am Nosis", prompt)
        self.assertIn(f"Current workspace: {workspace.path}", prompt)
        self.assertNotIn("{{workspace}}", prompt)
        self.assertNotIn(f"{{{{{workspace.path}}}}}", prompt)

    def test_system_prompt_includes_workspace_instruction_priority(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = Workspace(root)
            prompt = render_system_prompt(
                SYSTEM_TEMPLATE,
                workspace,
                instructions=self.instructions(root),
            )

        self.assertLess(prompt.index("global rule"), prompt.index("claude rule"))
        self.assertLess(prompt.index("claude rule"), prompt.index("agent rule"))
        self.assertIn("Earlier sources override later sources", prompt)

    def test_mcp_instructions_append_after_existing_main_and_subagent_prefixes(self) -> None:
        role = SubagentRole(
            name="reviewer", description="Review code.", instructions="Report findings.",
            tools=("mcp__review-kit_analyzer__echo",), provider=_TextOnlyProvider(),
        )
        guide = "Use echo for review.\n\nPreserve this second paragraph."
        entries = (
            McpServerInstructions("review-kit:analyzer", guide),
            McpServerInstructions("docs", "Search docs first."),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = Workspace(root)
            skills = SkillRegistry((Skill("review", "Inspect code.", root),))
            for render, args in (
                (render_system_prompt, (SYSTEM_TEMPLATE, workspace, skills)),
                (render_subagent_prompt, (SUBAGENT_TEMPLATE, workspace, role, skills)),
            ):
                with self.subTest(render=render.__name__):
                    prefix = render(*args, instructions=self.instructions(root))
                    prompt = render(
                        *args, instructions=self.instructions(root), mcp_instructions=entries,
                    )
                    self.assertNotIn("<mcp_server_instructions>", prefix)
                    self.assertTrue(prompt.startswith(prefix + "\n\n<mcp_server_instructions>"))
                    self.assertEqual(prompt.count(guide), 1)
                    self.assertIn(f'<server name="review-kit:analyzer">{guide}</server>', prompt)
                    self.assertNotIn("Tools:", prompt)
                    self.assertNotIn(role.tools[0], prompt)
                    self.assertLess(prompt.index('<server name="review-kit:analyzer">'), prompt.index('<server name="docs">'))
                    self.assertTrue(prompt.endswith("Search docs first.</server>\n</mcp_server_instructions>"))

    def test_loads_subagent_prompt_with_workspace_and_role(self) -> None:
        role = SubagentRole(
            name="researcher",
            description="Read the workspace and report findings.",
            tools=("read_file",),
            provider=_TextOnlyProvider(),
        )
        with tempfile.TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory))
            prompt = render_subagent_prompt(
                SUBAGENT_TEMPLATE, workspace, role
            )

        self.assertTrue(prompt)
        self.assertIn(f"Current workspace: {workspace.path}", prompt)
        self.assertIn("researcher", prompt)
        self.assertIn(role.description, prompt)
        self.assertNotIn("{{workspace}}", prompt)
        self.assertNotIn("{{role}}", prompt)
        self.assertNotIn("{{role_description}}", prompt)

    def test_subagent_prompt_inherits_workspace_instructions(self) -> None:
        role = SubagentRole(
            name="researcher",
            description="Read the workspace and report findings.",
            tools=("read_file",),
            provider=_TextOnlyProvider(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt = render_subagent_prompt(
                SUBAGENT_TEMPLATE,
                Workspace(root),
                role,
                instructions=self.instructions(root),
            )

        self.assertIn("global rule", prompt)
        self.assertIn("claude rule", prompt)
        self.assertIn("agent rule", prompt)

    def test_subagent_prompt_includes_role_instructions_after_template(self) -> None:
        role = SubagentRole(
            name="reviewer",
            description="Review code.",
            instructions="Inspect the diff and report only concrete findings.",
            tools=("read_file",),
            provider=_TextOnlyProvider(),
        )
        with tempfile.TemporaryDirectory() as directory:
            prompt = render_subagent_prompt(
                SUBAGENT_TEMPLATE,
                Workspace(Path(directory)),
                role,
            )

        self.assertLess(
            prompt.index(role.description),
            prompt.index(role.instructions),
        )
        self.assertIn("<role_instructions>", prompt)


if __name__ == "__main__":
    unittest.main()
