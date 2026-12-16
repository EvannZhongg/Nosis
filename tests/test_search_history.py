import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_core import (
    JsonlSessionStore, Session, TextPart, ImagePart, ToolCall, ToolExecutionContext,
    ToolRuntimeServices, Workspace, builtin_catalog,
)
from agent_core.directory import MetadataDirectory
from agent_core.session_paths import session_directory


class SearchHistoryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.store = JsonlSessionStore(self.root / "sessions")
        context = ToolExecutionContext(ToolRuntimeServices(
            Workspace(self.workspace), Session("main"), sessions_directory=self.store.directory,
        ))
        self.tools = builtin_catalog().select(("search_history",), context)

    def call(self, action, **args):
        return self.tools.execute(ToolCall("call", "search_history", {"action": action, **args}))

    def output(self, action, **args):
        result = self.call(action, **args)
        self.assertIsNone(result.error)
        return result.output

    def test_search_sources_and_context_omit_non_conversation_data(self):
        session = Session("main")
        with self.store.open_journal("main", self.workspace) as sink:
            session.attach_journal_sink(sink)
            session.begin_turn()
            session.add_item("user", (ImagePart("private.png", filename="private.png"), TextPart("原文 100%_É")))
            session.add_item("user", "原文 2", user_source="steering")
            session.record_user_interaction("原文 3", "question_response")
            session.record_user_interaction("原文 4", "approval_response")
            session.add_item("assistant", None, reasoning="private reasoning",
                             tool_calls=(ToolCall("a", "read_file", {"path": "argument.txt"}),))
            session.add_item("tool", "private result", tool_call_id="a")
            session.add_item("user", "private hook", origin="hook_feedback")
            session.add_item("user", "private job", origin="job_result")
            session.add_item("assistant", "原文 5", provider_data={"private": "provider"})
            session.set_archived_summary("原文 6", 9)
            self.store.set_title("main", "原文 title", "manual")
            self.store.set_routing_summary("main", "private routing", 9)
            with patch.object(Path, "open", side_effect=AssertionError):
                matches = self.output("search", query="原文")["matches"]
                self.assertEqual([m["source"] for m in matches], [
                    "context_archived", "assistant", "approval_response", "question_response",
                    "steering", "user_input", "title",
                ])
                self.assertEqual(matches[1]["item_index"], 8)
                self.assertEqual(self.output("search", query="private")["matches"], [])
                self.assertEqual(self.output("search", query="argument.txt")["matches"], [])
                self.assertEqual(len(self.output("search", query="100%_é")["matches"]), 1)
                self.assertEqual(self.output("search", query="100%_x")["matches"], [])
                limited = self.output("search", query="原文", limit=1)
                self.assertTrue(limited["has_more"])
                self.assertEqual(len(limited["matches"]), 1)
                view = self.output("read", session_id="main", seq=matches[1]["seq"], context=1)
                self.assertEqual([e["text"] for e in view["entries"]], ["原文 4", "原文 5", "原文 6"])
                self.assertNotIn("private", json.dumps(view))
                self.assertNotIn("argument.txt", json.dumps(view))
            view = self.output("read", session_id="main", seq=matches[1]["seq"], context=1,
                               include_tool_calls=True)
            self.assertEqual(view["entries"][0]["tool_calls"][0]["arguments"], {"path": "argument.txt"})
            self.assertNotIn("private", json.dumps(view))
            self.assertEqual(self.output("read", session_id="main", context=1)["entries"][0]["text"], "原文 6")
            self.assertIsNotNone(self.call("read", session_id="main", seq=1).error)
        self.store.set_title("main", "renamed", "manual")
        self.assertEqual(self.output("search", query="title")["matches"], [])
        self.assertEqual(self.output("search", query="renamed")["matches"][0]["source"], "title")

    def test_session_scope_pins_both_actions_to_current_session_and_workspace(self):
        scope = self.tools.definitions[0].parameters["properties"]["scope"]
        self.assertIn("session", scope["enum"])
        self.assertEqual(scope["default"], "workspace")
        for name in ("main", "sibling"):
            session = Session(name)
            session.add_item("assistant", f"shared {name}")
            self.store.append_events(name, session.journal, self.workspace)
        parent = session_directory(self.store.directory, self.workspace, "main")
        child = Session("child")
        child.add_item("assistant", "shared child")
        JsonlSessionStore(parent / "subagents", group_by_workspace=False).append_events("child", child.journal)

        self.assertEqual(len(self.output("search", query="shared")["matches"]), 2)
        for options in ({}, {"session_id": "sibling"}, {"session_id": "child", "include_subagents": True}):
            with self.subTest(options=options):
                match, = self.output("search", scope="session", query="shared", **options)["matches"]
                self.assertEqual(match["session_id"], "main")
                view = self.output("read", scope="session", seq=match["seq"], **options)
                self.assertEqual(view["entries"][0]["text"], "shared main")

        self.store.bind_workspace("main", self.root)
        self.assertEqual(self.output("search", scope="session", query="shared")["matches"], [])
        self.assertIsNotNone(self.call("read", scope="session").error)

    def test_session_filter_does_not_override_scope_or_child_visibility(self):
        for name, workspace in (("local", self.workspace), ("other", self.root)):
            session = Session(name)
            session.add_item("assistant", "shared " + name)
            self.store.append_events(name, session.journal, workspace)
        parent = session_directory(self.store.directory, self.workspace, "local")
        for name in ("child", "grandchild"):
            child = JsonlSessionStore(parent / "subagents", group_by_workspace=False)
            session = Session(name)
            session.add_item("assistant", "shared " + name)
            child.append_events(name, session.journal)
            parent = child.directory / name

        def ids(**filters):
            return {m["session_id"] for m in self.output("search", query="shared", **filters)["matches"]}

        for _ in range(2):
            self.assertEqual(ids(), {"local"})
            self.assertEqual(ids(scope="global"), {"local", "other"})
            self.assertEqual(ids(include_subagents=True), {"local", "child", "grandchild"})
            self.assertEqual(ids(session_id="other"), set())
            self.assertEqual(ids(session_id="child", scope="global"), set())
            self.assertEqual(ids(session_id="child", include_subagents=True), {"child"})
            for name in ("other", "child", "absent"):
                self.assertEqual(self.call("read", session_id=name, include_tool_calls=True).error.message,
                                 "Session not found in the requested history scope")
            self.assertEqual(self.output("read", session_id="other", scope="global")["entries"][0]["text"],
                             "shared other")
            view = self.output("read", session_id="grandchild", include_subagents=True, include_tool_calls=True)
            self.assertEqual(view["parent_session_id"], "child")
            self.assertEqual(view["entries"][0]["text"], "shared grandchild")
            MetadataDirectory(self.store.directory).rebuild()
        self.store.bind_workspace("local", self.root)
        self.assertEqual(ids(include_subagents=True), set())
        self.assertTrue(self.store.delete_session("local"))
        self.assertEqual(ids(include_subagents=True, scope="global"), {"other"})
        with MetadataDirectory(self.store.directory).connect() as db:
            self.assertEqual(db.execute("SELECT session_id FROM documents").fetchall(), [("other",)])

    def test_fork_indexes_only_retained_prefix_and_rebuild_does_not_duplicate(self):
        session = Session("source")
        for text in ("kept", "removed"):
            session.begin_turn()
            session.add_item("user", text)
            session.finish_turn("completed")
        self.store.append_events("source", session.journal, self.workspace)
        anchor = self.store.editable_user_messages("source")[0]["anchor_id"]
        self.store.fork_session("source", "fork", anchor)
        self.assertEqual(self.output("search", query="removed", session_id="fork")["matches"], [])
        index = MetadataDirectory(self.store.directory)
        index.path.unlink()
        session.add_item("assistant", "unique")
        self.store.append_events("source", session.journal[-1:], self.workspace)
        self.assertEqual(len(self.output("search", query="unique")["matches"]), 1)
        self.assertEqual(self.output("read", session_id="fork")["entries"][0]["text"], "kept")

    def test_child_cannot_select_tool_and_invalid_arguments_are_rejected(self):
        context = ToolExecutionContext(ToolRuntimeServices(
            Workspace(self.workspace), Session("child"), is_main=False,
            parent_session_id="main", sessions_directory=self.store.directory,
        ))
        self.assertEqual(builtin_catalog().select(("search_history",), context).definitions, ())
        for args in (
            {"action": "search"}, {"action": "read"}, {"action": "invalid"},
            {"action": "search", "query": "x", "scope": "other"},
            {"action": "search", "query": "x", "include_subagents": "true"},
            {"action": "search", "query": "x", "limit": True},
            {"action": "read", "session_id": "main", "seq": 0},
            {"action": "read", "session_id": "main", "context": 21},
            {"action": "read", "session_id": "main", "query": "x"},
        ):
            with self.subTest(args=args):
                self.assertEqual(self.call(**args).error.type, "ValueError")
