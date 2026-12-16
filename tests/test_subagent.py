import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from agent_core import (
    AgentConfig,
    AgentCancelled,
    FilePart,
    ImagePart,
    JobManager,
    JsonlSessionStore,
    LLMProvider,
    LLMResponse,
    MAX_TOOL_RESULT_CHARS,
    Message,
    ProviderCapabilities,
    Session,
    TextPart,
    SubagentRole,
    SubagentRoleRegistry,
    SubagentRuntime,
    SubagentTool,
    Tool,
    ToolCall,
    ToolCatalog,
    ToolConfig,
    ToolDefinition,
    ToolExecutionContext,
    ToolInvocation,
    ToolRuntimeServices,
    TurnControl,
    Workspace,
    WorkspaceInstruction,
    WorkspaceInstructions,
    builtin_catalog,
)
from agent_core.llm import LLMRequest
from agent_core.session_paths import session_directory, workspace_key
from agent_core.tools.config import ToolSettings, WebFetchConfig, WebSearchConfig
from tests.agent_fixtures import MockProvider


SUBAGENT_CONFIG = AgentConfig(
    max_same_tool_calls=5,
    output_reserve_tokens=100,
    tools=ToolConfig(enabled=()),
    workspace_instruction_files=(),
)
SUBAGENT_PROMPT = (
    "Role {{role}}: {{role_description}}\nWorkspace: {{workspace}}"
)
CONSOLIDATOR_PROMPT = "Consolidate the conversation."


class StaticProvider(LLMProvider):
    def __init__(self, answer: str = "child answer") -> None:
        self.answer = answer
        self.requests = []

    @property
    def max_context_tokens(self) -> int:
        return 1000

    def count_input_tokens(self, request: LLMRequest) -> int:
        return 1

    def stream(
        self,
        request: LLMRequest,
        on_text_delta,
        on_reasoning_delta=None,
    ) -> LLMResponse:
        self.requests.append(request)
        on_text_delta(self.answer)
        return LLMResponse(content=self.answer)


class ToolCallingProvider(StaticProvider):
    def __init__(self, call: ToolCall) -> None:
        super().__init__()
        self._responses = iter(
            (
                LLMResponse(
                    content=None,
                    tool_calls=(call,),
                ),
                LLMResponse(content=self.answer),
            )
        )

    def stream(
        self,
        request: LLMRequest,
        on_text_delta,
        on_reasoning_delta=None,
    ) -> LLMResponse:
        self.requests.append(request)
        response = next(self._responses)
        if response.content:
            on_text_delta(response.content)
        return response


class LargeOutputTool(Tool):
    name = "large_output"

    def definition(self, facts) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description="Return output larger than the inline tool budget.",
            parameters={"type": "object", "properties": {}},
        )

    def execute(self, arguments, context):
        return "x" * (MAX_TOOL_RESULT_CHARS + 1)


def role(
    name: str,
    description: str,
    tools: tuple[str, ...] = (),
    *,
    provider: LLMProvider | None = None,
) -> SubagentRole:
    return SubagentRole(
        name=name,
        description=description,
        tools=tools,
        provider=provider or StaticProvider(),
    )


RESEARCHER = role(
    "researcher",
    "Read the workspace and report findings.",
    ("read_file", "list_directory"),
)
CODER = role(
    "coder",
    "Implement a change.",
    ("read_file", "edit_file"),
)


def runtime(
    catalog,
    roles,
    instructions: WorkspaceInstructions | None = None,
) -> SubagentRuntime:
    return SubagentRuntime(
        config=SUBAGENT_CONFIG,
        catalog=catalog,
        roles=SubagentRoleRegistry(roles),
        subagent_prompt_template=SUBAGENT_PROMPT,
        consolidator_prompt=CONSOLIDATOR_PROMPT,
        workspace_instructions=(
            instructions or WorkspaceInstructions((), "empty")
        ),
    )


def context(root: Path, roles, *, session: Session | None = None):
    catalog = builtin_catalog()
    return ToolExecutionContext(ToolRuntimeServices(
        workspace=Workspace(root),
        session=session or Session(),
        sessions_directory=root / "sessions",
        subagents=runtime(catalog, roles),
    ))


class SubagentRoleRegistryTest(unittest.TestCase):
    def test_rejects_duplicate_role_names(self) -> None:
        with self.assertRaisesRegex(ValueError, "already registered"):
            SubagentRoleRegistry((RESEARCHER, RESEARCHER))

    def test_reports_available_roles_for_an_unknown_name(self) -> None:
        registry = SubagentRoleRegistry((RESEARCHER, CODER))

        with self.assertRaisesRegex(
            ValueError, "unknown subagent role 'writer'.*researcher, coder"
        ):
            registry.get("writer")


class SubagentToolTest(unittest.TestCase):
    def test_background_progress_is_bounded_and_excludes_final_report(self) -> None:
        final_entered = threading.Event()
        final_release = threading.Event()

        class ProgressProvider(StaticProvider):
            def stream(self, request, on_text_delta, on_reasoning_delta=None):
                self.requests.append(request)
                index = len(self.requests)
                if index <= 7:
                    text = f"step {index} " + "x" * 2000
                    on_text_delta(text)
                    return LLMResponse(
                        content=text, reasoning="private reasoning",
                        tool_calls=(ToolCall(
                            f"call-{index}", "list_directory",
                            {"path": "." if index == 7 else f"missing-{index}"},
                        ),),
                    )
                on_text_delta("FINAL REPORT SECRET")
                final_entered.set()
                final_release.wait(5)
                return LLMResponse("FINAL REPORT SECRET")

        with tempfile.TemporaryDirectory() as directory:
            session = Session("parent")
            provider = ProgressProvider()
            # Even an explicitly selected management tool stays unavailable in a child.
            worker = role("worker", "Inspect", ("list_directory", "job_control"), provider=provider)
            base = context(Path(directory), (worker,), session=session)
            jobs = JobManager(session)
            session.begin_turn("turn")
            try:
                handle = SubagentTool().execute(
                    {"role": "worker", "task": "inspect", "background": True},
                    ToolExecutionContext(replace(base.services, jobs=jobs), base.invocation),
                )
                self.assertTrue(final_entered.wait(3))
                snapshot = jobs.get(handle["job_id"])
                self.assertEqual(snapshot.status, "running")
                recent = snapshot.progress["recent_tools"]
                self.assertEqual([call["tool_call_id"] for call in recent],
                                 [f"call-{index}" for index in range(3, 8)])
                self.assertEqual([call["status"] for call in recent], ["failed"] * 4 + ["completed"])
                self.assertTrue(snapshot.progress["text"].startswith("step 7 "))
                self.assertEqual(len(snapshot.progress["text"]), 1000)
                self.assertNotIn("SECRET", json.dumps(snapshot.to_dict()))
                self.assertNotIn("private reasoning", json.dumps(snapshot.to_dict()))
                final_release.set()
                jobs.wait_for_idle()
                self.assertEqual(session.jobs[handle["job_id"]].result_content, "FINAL REPORT SECRET")
                terminal = jobs.get(handle["job_id"])
                self.assertEqual(terminal.progress, snapshot.progress)
                self.assertNotIn("SECRET", json.dumps(terminal.to_dict()))
                self.assertIsNone(terminal.result_summary)
                self.assertNotIn("job_control", [tool.name for tool in provider.requests[0].tools])
            finally:
                final_release.set()
                jobs.close()

    def test_background_child_can_be_cancelled_by_job_id(self) -> None:
        entered = threading.Event()

        class WaitingProvider(StaticProvider):
            def stream_cancellable(self, request, on_text_delta, on_reasoning_delta,
                                   check_cancelled):
                entered.set()
                for _ in range(500):
                    check_cancelled()
                    threading.Event().wait(0.01)
                return LLMResponse("unexpected completion")

        with tempfile.TemporaryDirectory() as directory:
            session = Session("parent")
            base = context(Path(directory), (role("worker", "Wait", provider=WaitingProvider()),), session=session)
            jobs = JobManager(session)
            session.begin_turn("turn")
            try:
                handle = SubagentTool().execute(
                    {"role": "worker", "task": "wait", "background": True},
                    ToolExecutionContext(replace(base.services, jobs=jobs), base.invocation),
                )
                self.assertTrue(entered.wait(2))
                jobs.cancel(handle["job_id"])
                jobs.wait_for_idle()
                self.assertEqual(jobs.get(handle["job_id"]).status, "cancelled")
                self.assertIsNone(jobs.get(handle["job_id"]).error)
            finally:
                jobs.close()

    def test_foreground_call_propagates_turn_cancellation_into_child_loop(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        class WaitingProvider(StaticProvider):
            def stream_cancellable(self, request, on_text_delta, on_reasoning_delta,
                                   check_cancelled):
                entered.set()
                while not release.wait(0.01):
                    check_cancelled()
                return LLMResponse("unexpected completion")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tool_context = context(root, (role("worker", "Waits.", provider=WaitingProvider()),))
            tools = builtin_catalog().select(("subagent",), tool_context)
            control = TurnControl()
            errors = []

            def run() -> None:
                try:
                    tools.execute(
                        ToolCall("delegate", "subagent", {"role": "worker", "task": "work"}),
                        turn_control=control,
                    )
                except BaseException as error:
                    errors.append(error)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                control.cancel()
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], AgentCancelled)
            finally:
                release.set()
                thread.join(3)

            store = JsonlSessionStore(
                session_directory(tool_context.services.sessions_directory, root,
                                  tool_context.services.session.session_id) / "subagents",
                group_by_workspace=False,
            )
            transcript = next(store.directory.rglob("*.jsonl"))
            child = store.load(transcript.parent.name)
            self.assertEqual([turn.status for turn in child.turns.values()], ["cancelled"])
            self.assertEqual([item.role for item in child.items], ["user"])
            self.assertIsNone(tool_context.invocation.cancellation)

    def test_exposes_every_role_in_its_schema(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            definition = SubagentTool().definition(
                context(Path(directory), (RESEARCHER, CODER)).facts
            )

        self.assertEqual(
            definition.parameters["properties"]["role"]["enum"],
            ["researcher", "coder"],
        )
        self.assertEqual(
            set(definition.parameters["required"]), {"role", "task"}
        )
        self.assertIn(RESEARCHER.description, definition.description)
        self.assertIn(CODER.description, definition.description)

    def test_is_available_only_with_roles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            empty_runtime = runtime(builtin_catalog(), ())

            self.assertFalse(
                SubagentTool().available(
                    ToolExecutionContext(ToolRuntimeServices(
                        workspace=Workspace(root), session=Session()
                    )).facts
                )
            )
            self.assertFalse(
                SubagentTool().available(
                    ToolExecutionContext(ToolRuntimeServices(
                        workspace=Workspace(root),
                        session=Session(),
                        subagents=empty_runtime,
                    )).facts
                )
            )
            self.assertTrue(
                SubagentTool().available(context(root, (RESEARCHER,)).facts)
            )

    def test_rejects_an_unknown_role(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "unknown subagent role"):
                SubagentTool().execute(
                    {"role": "writer", "task": "do it"},
                    context(Path(directory), (RESEARCHER,)),
                )

    def test_validates_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tool_context = context(Path(directory), (RESEARCHER,))
            tool = SubagentTool()

            with self.assertRaisesRegex(ValueError, "'role'"):
                tool.execute({"task": "do it"}, tool_context)
            with self.assertRaisesRegex(ValueError, "'task'"):
                tool.execute(
                    {"role": "researcher", "task": " "}, tool_context
                )
            with self.assertRaisesRegex(ValueError, "accepts only"):
                tool.execute(
                    {"role": "researcher", "task": "x", "extra": 1},
                    tool_context,
                )

    def test_background_call_returns_a_job_handle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = Session("parent")
            base = context(root, (RESEARCHER,), session=session)
            jobs = JobManager(session, max_workers=1)
            tool_context = ToolExecutionContext(replace(base.services, jobs=jobs), base.invocation)
            session.begin_turn("turn-1")

            result = SubagentTool().execute(
                {
                    "role": "researcher",
                    "task": "look around",
                    "background": True,
                },
                tool_context,
            )
            jobs.wait_for_idle()

            self.assertEqual(result["kind"], "subagent")
            self.assertEqual(result["status"], "submitted")
            self.assertEqual(jobs.get(result["job_id"]).status, "completed")
            self.assertEqual(jobs.get(result["job_id"]).details,
                             {"role": "researcher", "task": "look around"})
            self.assertIn(
                "background",
                SubagentTool().definition(tool_context.facts).parameters["properties"],
            )
            jobs.close()


class SubagentRuntimeTest(unittest.TestCase):
    def test_background_child_preserves_unattended_interaction_mode(self) -> None:
        modes = []

        class InspectMode(Tool):
            name = "inspect_mode"

            def definition(self, facts):
                return ToolDefinition(self.name, "Inspect interaction mode", {"type": "object"})

            def execute(self, arguments, context):
                modes.append(context.invocation.interactive)
                return {}

        with tempfile.TemporaryDirectory() as directory:
            parent = Session()
            parent.begin_turn("scheduled")
            provider = MockProvider([
                LLMResponse(None, tool_calls=(ToolCall("mode", "inspect_mode", {}),)), "done",
            ])
            worker = role("researcher", "Inspect", ("inspect_mode",), provider=provider)
            base = ToolExecutionContext(ToolRuntimeServices(
                Workspace(Path(directory)), parent, sessions_directory=Path(directory) / "sessions",
                subagents=runtime(ToolCatalog((InspectMode(),)), (worker,)),
            ), ToolInvocation(cancellation=TurnControl(interactive=False)))
            jobs = JobManager(parent)
            try:
                handle = SubagentTool().execute(
                    {"role": worker.name, "task": "inspect", "background": True},
                    ToolExecutionContext(replace(base.services, jobs=jobs), base.invocation),
                )
                jobs.wait_for_idle(timeout=3)
                self.assertEqual(jobs.get(handle["job_id"]).status, "completed")
                self.assertEqual(modes, [False])
            finally:
                jobs.close()

    def test_child_inherits_only_the_latest_human_attachments(self) -> None:
        image = ImagePart(path="typed.png", filename="typed.png", size_bytes=123)
        newer = ImagePart(path="new.png", filename="new.png", size_bytes=456)
        file = FilePart(path="report.pdf", filename="report.pdf",
                        mime_type="application/pdf", size_bytes=123)
        media = Message("user", (ImagePart(path="found.png"),), origin="tool_media")
        cases = (
            ("tool image", (Message("user", (image,)), media), (image,)),
            ("no human attachment", (Message("user", "inspect"), media), ()),
            ("newer attachment", (Message("user", (image,)), media,
                                  Message("user", (newer,))), (newer,)),
            ("file attachment", (Message("user", (file,)), media), (file,)),
            ("newer text", (Message("user", (image,)), media,
                            Message("user", "next task")), ()),
        )
        with tempfile.TemporaryDirectory() as directory:
            for name, items, expected in cases:
                with self.subTest(case=name):
                    parent = Session(items=list(items))
                    parent.begin_turn("parent-turn")
                    parent.record_user_interaction("User answer: header", "question_response")
                    original_items = list(parent.items)
                    provider = MockProvider(["child answer"], capabilities=ProviderCapabilities(
                        frozenset({"text", "image"}),
                    ))
                    tool_context = context(Path(directory), (
                        role("researcher", "Inspect", provider=provider),
                    ), session=parent)

                    result = SubagentTool().execute(
                        {"role": "researcher", "task": "inspect attachments"}, tool_context,
                    )

                    self.assertEqual(result, "child answer")
                    human = [message for message in provider.requests[0].messages
                             if message.role == "user" and message.origin == "conversation"]
                    self.assertEqual(len(human), 1)
                    self.assertEqual(human[0].parts, (TextPart("inspect attachments"), *expected))
                    self.assertEqual(parent.items, original_items)

    def test_queued_background_child_keeps_submission_attachments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent = Session()
            parent.begin_turn("first")
            original = ImagePart(path="original.png", filename="original.png", size_bytes=1)
            parent.add_item("user", "first input", attachments=(original,))
            provider = MockProvider(["report"], capabilities=ProviderCapabilities(frozenset({"text", "image"})))
            base = context(Path(directory), (role("researcher", "Inspect", provider=provider),), session=parent)
            jobs = JobManager(parent, max_workers=1)
            release = threading.Event()
            try:
                jobs.submit("test", "first", lambda job: release.wait(5), details={})
                handle = SubagentTool().execute(
                    {"role": "researcher", "task": "inspect", "background": True},
                    ToolExecutionContext(replace(base.services, jobs=jobs), base.invocation),
                )
                parent.finish_turn("completed")
                parent.begin_turn("second")
                parent.add_item("user", "new input", attachments=(ImagePart(path="new.png", filename="new.png", size_bytes=1),))
                release.set()
                jobs.wait_for_idle(timeout=3)
                self.assertEqual(jobs.get(handle["job_id"]).status, "completed")
                human = next(message for message in provider.requests[0].messages if message.role == "user")
                self.assertEqual(human.parts, (TextPart("inspect"), original))
            finally:
                release.set()
                jobs.close()

    def test_inherits_tool_settings_from_parent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            provider = StaticProvider()
            settings = ToolSettings(
                web_search=WebSearchConfig(provider="exa", api_key="key"),
                web_fetch=WebFetchConfig(provider="deepseek", api_key="key"),
            )
            worker = role("researcher", "Search", ("web_search", "web_fetch"), provider=provider)
            base = context(Path(directory), (worker,))
            parent = ToolExecutionContext(replace(base.services, tool_settings=settings))
            parent.services.subagents.run("researcher", "search", parent, attachments=())
            definition, fetch = provider.requests[0].tools
            self.assertEqual(definition.name, "web_search")
            self.assertIn("include_domains", definition.parameters["properties"])
            self.assertEqual(fetch.name, "web_fetch")
            self.assertEqual(fetch.parameters["properties"]["url"]["maxLength"], 8192)

    def test_inherits_workspace_instructions_in_system_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            provider = StaticProvider()
            configured_role = role(
                "researcher",
                "Reads.",
                provider=provider,
            )
            instructions = WorkspaceInstructions(
                (
                    WorkspaceInstruction(
                        "<workspace>/AGENTS.md",
                        "subagents must follow this rule",
                    ),
                ),
                "instructions",
            )
            tool_context = ToolExecutionContext(ToolRuntimeServices(
                workspace=Workspace(root),
                session=Session(),
                sessions_directory=root / "sessions",
                subagents=runtime(
                    builtin_catalog(),
                    (configured_role,),
                    instructions,
                ),
            ))

            SubagentTool().execute(
                {"role": "researcher", "task": "inspect"},
                tool_context,
            )

        self.assertIn(
            "subagents must follow this rule",
            provider.requests[0].system_prompt,
        )

    def test_keeps_child_transcript_out_of_the_session_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = Session()
            tool_context = context(root, (RESEARCHER,), session=parent)

            result = SubagentTool().execute(
                {
                    "role": "researcher",
                    "task": "write the quarterly summary",
                },
                tool_context,
            )

            subagents = (
                session_directory(
                    tool_context.services.sessions_directory,
                    tool_context.services.workspace.path,
                    parent.session_id,
                )
                / "subagents"
            )
            transcripts = list(subagents.rglob("*.jsonl"))
            child_id = transcripts[0].parent.name
            metadata = json.loads((transcripts[0].parent / "session.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["session_id"], child_id)
            self.assertEqual(metadata["workspace_id"], workspace_key(tool_context.services.workspace.path))
            self.assertLessEqual(metadata["created"], metadata["updated"])
            child = JsonlSessionStore(
                subagents, group_by_workspace=False
            ).load(child_id)
            visible_sessions = JsonlSessionStore(
                tool_context.services.sessions_directory
            ).list_sessions()

        self.assertEqual(result, "child answer")
        self.assertEqual(len(transcripts), 1)
        self.assertEqual(
            [item.content for item in child.items],
            ["write the quarterly summary", "child answer"],
        )
        self.assertEqual(visible_sessions, [])

    def test_paginates_large_child_tool_results_inline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(1200):
                (root / f"generated_module_{index:04d}.py").write_text(
                    "x", encoding="utf-8"
                )
            parent = Session("parent")
            provider = ToolCallingProvider(
                ToolCall("call-child", "list_directory", {"path": "."}),
            )
            child_role = role(
                "researcher",
                "Reads.",
                ("list_directory",),
                provider=provider,
            )
            tool_context = context(root, (child_role,), session=parent)

            result = SubagentTool().execute(
                {"role": "researcher", "task": "list the workspace"},
                tool_context,
            )

            subagents = (
                session_directory(
                    tool_context.services.sessions_directory,
                    tool_context.services.workspace.path,
                    parent.session_id,
                )
                / "subagents"
            )
            transcript = next(subagents.rglob("*.jsonl"))
            child = JsonlSessionStore(
                subagents, group_by_workspace=False
            ).load(transcript.parent.name)
            tool_message = next(
                item for item in child.items if item.role == "tool"
            )
            output = json.loads(tool_message.content)["output"]

            self.assertEqual(result, "child answer")
            self.assertEqual(len(output["entries"]), 200)
            self.assertTrue(output["has_more"])
            self.assertEqual(
                output["next_cursor"], "generated_module_0199.py"
            )

    def test_saves_child_tool_results_beside_the_child_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = Session("parent")
            provider = ToolCallingProvider(ToolCall("call-child", "large_output", {}))
            child_role = role(
                "researcher",
                "Reads.",
                ("large_output",),
                provider=provider,
            )
            catalog = builtin_catalog().extend((LargeOutputTool(),))
            tool_context = ToolExecutionContext(ToolRuntimeServices(
                workspace=Workspace(root),
                session=parent,
                sessions_directory=root / "sessions",
                subagents=runtime(catalog, (child_role,)),
            ))

            result = SubagentTool().execute(
                {"role": "researcher", "task": "produce the output"},
                tool_context,
            )

            subagents = (
                session_directory(
                    tool_context.services.sessions_directory,
                    tool_context.services.workspace.path,
                    parent.session_id,
                )
                / "subagents"
            )
            transcript = next(subagents.rglob("*.jsonl"))
            child_id = transcript.parent.name
            artifact = transcript.parent / "call-child.txt"
            child = JsonlSessionStore(
                subagents, group_by_workspace=False
            ).load(child_id)
            tool_message = next(
                item for item in child.items if item.role == "tool"
            )
            artifact_path = (
                f".nosis/sessions/{workspace_key(root)}/parent/subagents/"
                f"{child_id}/call-child.txt"
            )
            misplaced_artifact = (
                tool_context.services.sessions_directory
                / workspace_key(root)
                / child_id
                / "call-child.txt"
            )

            self.assertEqual(result, "child answer")
            self.assertTrue(artifact.is_file())
            self.assertEqual(
                json.loads(tool_message.content)["artifact_path"],
                artifact_path,
            )
            self.assertFalse(misplaced_artifact.exists())

    def test_role_receives_only_its_declared_tools(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reader_provider = StaticProvider()
            writer_provider = StaticProvider()
            roles = (
                role(
                    "reader",
                    "Reads.",
                    ("read_file", "list_directory"),
                    provider=reader_provider,
                ),
                role(
                    "writer",
                    "Writes.",
                    ("read_file", "edit_file"),
                    provider=writer_provider,
                ),
            )
            tool_context = context(root, roles)
            tool = SubagentTool()

            tool.execute({"role": "reader", "task": "look"}, tool_context)
            tool.execute({"role": "writer", "task": "change"}, tool_context)

        self.assertEqual(
            [item.name for item in reader_provider.requests[0].tools],
            ["read_file", "list_directory"],
        )
        self.assertEqual(
            [item.name for item in writer_provider.requests[0].tools],
            ["read_file", "edit_file"],
        )

    def test_child_cannot_delegate_again(self) -> None:
        captured = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalog = builtin_catalog()
            recursive = role(
                "recursive",
                "Tries to delegate again.",
                ("subagent", "read_file"),
            )
            subagents = runtime(catalog, (recursive,))
            tool_context = ToolExecutionContext(ToolRuntimeServices(
                workspace=Workspace(root),
                session=Session(),
                sessions_directory=root / "sessions",
                subagents=subagents,
            ))
            original_select = catalog.select

            def record_select(names, child_context, **kwargs):
                tools = original_select(names, child_context, **kwargs)
                captured.append(
                    (
                        [item.name for item in tools.definitions],
                        child_context.services.subagents,
                    )
                )
                return tools

            catalog.select = record_select
            SubagentTool().execute(
                {"role": "recursive", "task": "delegate again"},
                tool_context,
            )

        self.assertEqual(captured, [(["read_file"], None)])

    def test_roles_run_on_their_own_providers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            roles = (
                role("cheap", "Reads.", provider=StaticProvider("cheap")),
                role("strong", "Writes.", provider=StaticProvider("strong")),
            )
            tool_context = context(Path(directory), roles)
            tool = SubagentTool()

            cheap = tool.execute(
                {"role": "cheap", "task": "look"}, tool_context
            )
            strong = tool.execute(
                {"role": "strong", "task": "change"}, tool_context
            )

        self.assertEqual((cheap, strong), ("cheap", "strong"))
        for configured_role in roles:
            request = configured_role.provider.requests[0]
            self.assertIn(f"Role {configured_role.name}", request.system_prompt)
            self.assertIn(
                configured_role.description,
                request.system_prompt,
            )

    def test_parallel_calls_get_separate_transcripts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = Session()
            tool_context = context(
                root, (RESEARCHER, CODER), session=parent
            )
            tool = SubagentTool()
            subagents = tool_context.services.subagents
            assert subagents is not None
            original_run = subagents.run
            barrier = threading.Barrier(8, timeout=5)

            def synchronized_run(
                role_name: str,
                task: str,
                parent: ToolExecutionContext,
                **kwargs,
            ) -> str:
                barrier.wait()
                return original_run(role_name, task, parent, **kwargs)

            subagents.run = synchronized_run

            with ThreadPoolExecutor(max_workers=8) as executor:
                results = list(
                    executor.map(
                        lambda index: tool.execute(
                            {
                                "role": "researcher" if index % 2 else "coder",
                                "task": f"task {index}",
                            },
                            tool_context,
                        ),
                        range(8),
                    )
                )

            transcript_directory = (
                session_directory(
                    tool_context.services.sessions_directory,
                    tool_context.services.workspace.path,
                    parent.session_id,
                )
                / "subagents"
            )
            transcripts = list(transcript_directory.rglob("*.jsonl"))
            tasks: list[str] = []
            for transcript in transcripts:
                content = (
                    JsonlSessionStore(
                        transcript.parent.parent,
                        group_by_workspace=False,
                    )
                    .load(transcript.parent.name)
                    .items[0]
                    .content
                )
                if not isinstance(content, str):
                    self.fail("child task transcript is not text")
                tasks.append(content)

        self.assertEqual(results, ["child answer"] * 8)
        self.assertEqual(len(transcripts), 8)
        self.assertEqual(
            sorted(tasks), sorted(f"task {index}" for index in range(8))
        )


if __name__ == "__main__":
    unittest.main()
