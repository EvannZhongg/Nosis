import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from agent_core import (
    AgentCancelled,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    MemoryCandidate,
    MemoryDocument,
    MemoryManager,
    MemoryReconciler,
    MemoryStore,
    RememberTool,
    Session,
    ToolExecutionContext,
    ToolRuntimeServices,
    Workspace,
)


class ReconcilerProvider(LLMProvider):
    def __init__(self, responses: list[str]) -> None:
        self.responses = iter(responses)
        self.requests: list[LLMRequest] = []

    @property
    def max_context_tokens(self) -> int:
        return 10000

    def count_input_tokens(self, request: LLMRequest) -> int:
        return len(str(request.messages[0].content).split())

    def stream(self, request, on_text_delta, on_reasoning_delta=None):
        self.requests.append(request)
        content = next(self.responses)
        on_text_delta(content)
        return LLMResponse(content=content)


class MemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.store = MemoryStore(
            self.root / "MEMORY.md",
            self.root / "sessions",
        )
        self.store.initialize(self.workspace)

    def manager(self, provider: LLMProvider) -> MemoryManager:
        return MemoryManager(
            self.workspace,
            self.store,
            MemoryReconciler(
                provider,
                global_prompt="global prompt",
                workspace_prompt="workspace prompt",
                global_max_tokens=2000,
                workspace_max_tokens=3000,
            ),
        )

    def test_independent_store_waits_for_the_memory_lock(self) -> None:
        other = MemoryStore(self.store.global_path, self.store.sessions_directory)
        attempted, finished = Event(), Event()
        expected = self.store.load(self.workspace)

        def load_memory():
            attempted.set()
            try:
                return other.load(self.workspace)
            finally:
                finished.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.store._locked_files():
                result = pool.submit(load_memory)
                self.assertTrue(attempted.wait(2))
                self.assertFalse(finished.wait(0.1))
            self.assertEqual(result.result(timeout=5), expected)

    def test_remember_only_submits_a_candidate(self) -> None:
        provider = ReconcilerProvider([])
        manager = self.manager(provider)
        context = ToolExecutionContext(ToolRuntimeServices(
            workspace=Workspace(self.workspace),
            session=Session(),
            memory=manager,
        ))

        result = RememberTool().execute(
            {
                "kind": "preference",
                "scope": "global",
                "content": "Prefer concise answers.",
            },
            context,
        )

        self.assertEqual(result, {
            "accepted": True,
            "scope": "global",
            "kind": "preference",
        })
        self.assertEqual(
            manager.pending,
            (MemoryCandidate("preference", "global", "Prefer concise answers."),),
        )
        self.assertNotIn(
            "Prefer concise answers",
            (self.root / "MEMORY.md").read_text(encoding="utf-8"),
        )

    def test_batches_candidates_and_keeps_scopes_isolated(self) -> None:
        provider = ReconcilerProvider([
            json.dumps({
                "entries": [
                    {"kind": "preference", "content": "Prefer concise answers."},
                    {"kind": "fact", "content": "The user works in Shanghai."},
                ]
            }),
            json.dumps({
                "entries": [
                    {"kind": "decision", "content": "Use Bridge as the only runtime channel."}
                ]
            }),
        ])
        manager = self.manager(provider)
        manager.remember(MemoryCandidate("preference", "global", "Be concise."))
        manager.remember(MemoryCandidate("fact", "global", "Lives in Shanghai."))
        manager.remember(MemoryCandidate("decision", "workspace", "Use Bridge."))

        self.assertTrue(manager.reconcile_pending())

        self.assertEqual(len(provider.requests), 2)
        global_payload = json.loads(provider.requests[0].messages[0].content)
        workspace_payload = json.loads(provider.requests[1].messages[0].content)
        self.assertEqual(global_payload["scope"], "global")
        self.assertEqual(len(global_payload["candidates"]), 2)
        self.assertEqual(workspace_payload["scope"], "workspace")
        self.assertNotIn("max_tokens", global_payload)
        self.assertIsNone(provider.requests[0].max_generation_tokens)
        self.assertIsNone(provider.requests[1].max_generation_tokens)
        context = self.store.load(self.workspace)
        self.assertEqual(
            context.global_memory.preferences,
            ("Prefer concise answers.",),
        )
        self.assertEqual(
            context.workspace_memory.decisions,
            ("Use Bridge as the only runtime channel.",),
        )
        other = self.store.load(self.root / "other")
        self.assertTrue(other.workspace_memory.is_empty())

    def test_consecutive_reconciliations_use_the_latest_stored_memory(self) -> None:
        provider = ReconcilerProvider([
            json.dumps({
                "entries": [
                    {"kind": "fact", "content": "First durable fact."},
                ]
            }),
            json.dumps({
                "entries": [
                    {"kind": "fact", "content": "First durable fact."},
                    {"kind": "fact", "content": "Second durable fact."},
                ]
            }),
        ])
        manager = self.manager(provider)

        manager.remember(MemoryCandidate("fact", "global", "First fact."))
        self.assertTrue(manager.reconcile_pending())
        manager.remember(MemoryCandidate("fact", "global", "Second fact."))
        self.assertTrue(manager.reconcile_pending())

        second_payload = json.loads(provider.requests[1].messages[0].content)
        self.assertEqual(
            second_payload["current_memory"],
            [{"kind": "fact", "content": "First durable fact."}],
        )
        self.assertEqual(
            self.store.load(self.workspace).global_memory.facts,
            ("First durable fact.", "Second durable fact."),
        )

    def test_parallel_managers_preserve_both_memory_updates(self) -> None:
        class MergingProvider(ReconcilerProvider):
            def __init__(self) -> None:
                super().__init__([])

            def stream(self, request, on_text_delta, on_reasoning_delta=None):
                payload = json.loads(request.messages[0].content)
                time.sleep(0.02)
                content = json.dumps({
                    "entries": [
                        *payload["current_memory"],
                        *payload["candidates"],
                    ],
                })
                return LLMResponse(content=content)

        provider = MergingProvider()
        managers = [
            MemoryManager(
                self.workspace,
                self.store,
                MemoryReconciler(
                    provider,
                    global_prompt="global prompt",
                    workspace_prompt="workspace prompt",
                    global_max_tokens=2000,
                    workspace_max_tokens=3000,
                ),
            )
            for _ in range(2)
        ]
        for index, manager in enumerate(managers):
            manager.remember(MemoryCandidate("fact", "global", f"Fact {index}."))
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(
                list(pool.map(lambda manager: manager.reconcile_pending(), managers)),
                [True, True],
            )
        self.assertCountEqual(
            self.store.load(self.workspace).global_memory.facts,
            ("Fact 0.", "Fact 1."),
        )

    def test_token_limits_are_only_rendered_as_prompt_guidance(self) -> None:
        provider = ReconcilerProvider([
            json.dumps({
                "entries": [
                    {"kind": "fact", "content": "A durable fact."},
                ]
            })
        ])
        reconciler = MemoryReconciler(
            provider,
            global_prompt="Keep this around {{global_max_tokens}} tokens.",
            workspace_prompt=(
                "Keep this around {{workspace_max_tokens}} tokens."
            ),
            global_max_tokens=12,
            workspace_max_tokens=34,
        )

        reconciler.reconcile(
            "global",
            MemoryDocument(),
            (MemoryCandidate("fact", "global", "Remember this."),),
        )

        self.assertIn("around 12 tokens", provider.requests[0].system_prompt)
        self.assertIsNone(provider.requests[0].max_generation_tokens)

    def test_invalid_reconciliation_is_recorded(self) -> None:
        calls = []
        reconciler = MemoryReconciler(
            ReconcilerProvider(["not JSON"]),
            global_prompt="global", workspace_prompt="workspace",
            global_max_tokens=2000, workspace_max_tokens=3000,
            on_auxiliary_call=calls.append,
        )
        with self.assertRaisesRegex(ValueError, "invalid JSON"):
            reconciler.reconcile(
                "global", MemoryDocument(),
                (MemoryCandidate("fact", "global", "A fact."),),
            )
        self.assertEqual((calls[0].task, calls[0].scope, calls[0].status),
                         ("memory", "global", "invalid_response"))

    def test_empty_provider_error_is_recorded_as_null(self) -> None:
        class FailingProvider(ReconcilerProvider):
            def stream(self, request, on_text_delta, on_reasoning_delta=None):
                raise RuntimeError()

        calls = []
        reconciler = MemoryReconciler(
            FailingProvider([]),
            global_prompt="global", workspace_prompt="workspace",
            global_max_tokens=2000, workspace_max_tokens=3000,
            on_auxiliary_call=calls.append,
        )
        with self.assertRaises(RuntimeError):
            reconciler.reconcile(
                "global", MemoryDocument(),
                (MemoryCandidate("fact", "global", "A fact."),),
            )
        self.assertEqual(calls[0].status, "failed")
        self.assertIsNone(calls[0].error)

    def test_reconciliation_cancellation_is_recorded_and_propagated(self) -> None:
        for exception in (AgentCancelled, KeyboardInterrupt):
            with self.subTest(exception=exception):
                class CancellingProvider(ReconcilerProvider):
                    def stream(self, request, on_text_delta, on_reasoning_delta=None):
                        raise exception()

                calls = []
                reconciler = MemoryReconciler(
                    CancellingProvider([]),
                    global_prompt="global", workspace_prompt="workspace",
                    global_max_tokens=2000, workspace_max_tokens=3000,
                    on_auxiliary_call=calls.append,
                )
                with self.assertRaises(exception):
                    reconciler.reconcile(
                        "global", MemoryDocument(),
                        (MemoryCandidate("fact", "global", "A fact."),),
                    )
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0].status, "cancelled")

    def test_store_round_trips_stable_markdown(self) -> None:
        self.store.write_updates(
            self.workspace,
            global_memory=MemoryDocument(facts=("A stable fact.",)),
            workspace_memory=MemoryDocument(decisions=("A project decision.",)),
        )

        loaded = self.store.load(self.workspace)

        self.assertEqual(loaded.global_memory.facts, ("A stable fact.",))
        self.assertEqual(
            loaded.workspace_memory.decisions,
            ("A project decision.",),
        )
        self.assertIn("# Nosis Global Memory", self.store.global_path.read_text())
        self.assertIn(
            "# Nosis Workspace Memory",
            self.store.workspace_path(self.workspace).read_text(),
        )
        self.assertIn(
            "A project decision.",
            self.store.workspace_path(self.workspace).read_text(),
        )

    def test_load_all_returns_every_workspace_memory(self) -> None:
        other = self.root / "other"
        self.store.write_updates(
            self.workspace,
            global_memory=MemoryDocument(preferences=("Use Chinese.",)),
            workspace_memory=MemoryDocument(facts=("First project.",)),
        )
        self.store.write_updates(
            other,
            workspace_memory=MemoryDocument(decisions=("Use SQLite.",)),
        )

        global_memory, workspaces = self.store.load_all()

        self.assertEqual(global_memory.preferences, ("Use Chinese.",))
        self.assertEqual(
            workspaces[str(self.workspace.resolve())].facts,
            ("First project.",),
        )
        self.assertEqual(
            workspaces[str(other.resolve())].decisions,
            ("Use SQLite.",),
        )

    def test_unicode_separators_remain_inside_memory_entries_after_rewrite(self) -> None:
        for separator in ("\u2028", "\u2029", "\x85"):
            for newline in (b"\n", b"\r\n", b"\r"):
                with self.subTest(separator=repr(separator), newline=newline):
                    global_memory = MemoryDocument(
                        preferences=(f"global preference{separator}- continuation",),
                        facts=(f"global fact{separator}- continuation",),
                        decisions=(f"global decision{separator}- continuation",),
                    )
                    workspace_memory = MemoryDocument(
                        preferences=(f"workspace preference{separator}- continuation",),
                        facts=(f"workspace fact{separator}- continuation",),
                        decisions=(f"workspace decision{separator}- continuation",),
                    )
                    self.store.write_updates(
                        self.workspace, global_memory=global_memory, workspace_memory=workspace_memory,
                    )
                    paths = (self.store.global_path, self.store.workspace_path(self.workspace))
                    canonical = [path.read_bytes() for path in paths]
                    for path, content in zip(paths, canonical):
                        path.write_bytes(content.replace(b"\n", newline))

                    context = self.store.load(self.workspace)
                    self.assertEqual(context.global_memory, global_memory)
                    self.assertEqual(context.workspace_memory, workspace_memory)
                    all_global, workspaces = self.store.load_all()
                    self.assertEqual(all_global, global_memory)
                    self.assertEqual(workspaces[str(self.workspace.resolve())], workspace_memory)

                    self.store.write_updates(
                        self.workspace, global_memory=context.global_memory,
                        workspace_memory=context.workspace_memory, expected=context,
                    )
                    self.assertEqual([path.read_bytes() for path in paths], canonical)

    def test_each_workspace_uses_its_own_memory_file(self) -> None:
        other = self.root / "other"
        self.store.write_updates(
            self.workspace,
            workspace_memory=MemoryDocument(facts=("First project.",)),
        )
        self.store.write_updates(
            other,
            workspace_memory=MemoryDocument(facts=("Second project.",)),
        )

        first_path = self.store.workspace_path(self.workspace)
        second_path = self.store.workspace_path(other)

        self.assertNotEqual(first_path.parent, second_path.parent)
        self.assertEqual(first_path.name, "MEMORY.md")
        self.assertEqual(second_path.name, "MEMORY.md")
        self.assertIn("First project.", first_path.read_text(encoding="utf-8"))
        self.assertNotIn("Second project.", first_path.read_text(encoding="utf-8"))
        self.assertIn("Second project.", second_path.read_text(encoding="utf-8"))

    def test_prompt_states_memory_priority(self) -> None:
        self.store.write_updates(
            self.workspace,
            global_memory=MemoryDocument(preferences=("Use Chinese.",)),
        )

        section = self.store.load(self.workspace).prompt_section()

        self.assertIn("current request has highest priority", section)
        self.assertIn("workspace instructions and project rules come next", section)
        self.assertIn("Use Chinese.", section)

    def test_empty_memory_still_states_priority_when_enabled(self) -> None:
        section = self.store.load(self.workspace).prompt_section()

        self.assertIn("current request has highest priority", section)
        self.assertIn("No long-term memory is currently recorded", section)

    def test_rejects_a_stale_write_without_losing_new_memory(self) -> None:
        stale = self.store.load(self.workspace)
        self.store.write_updates(
            self.workspace,
            global_memory=MemoryDocument(facts=("Newer fact.",)),
        )

        with self.assertRaisesRegex(RuntimeError, "changed during reconciliation"):
            self.store.write_updates(
                self.workspace,
                global_memory=MemoryDocument(facts=("Stale fact.",)),
                expected=stale,
            )

        self.assertEqual(
            self.store.load(self.workspace).global_memory.facts,
            ("Newer fact.",),
        )


if __name__ == "__main__":
    unittest.main()
