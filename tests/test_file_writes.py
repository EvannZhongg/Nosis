import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from agent_core import (
    ApplyPatchTool,
    EditFileTool,
    ExecutionRouter,
    ExecutionScope,
    FileWriteApprovalPolicy,
    JsonlSessionStore,
    PermissionController,
    PermissionPreset,
    ReadFileTool,
    Session,
    ToolCall,
    ToolCatalog,
    ToolExecutionContext,
    ToolInvocation,
    ToolRuntimeServices,
    Workspace,
    WriteFileTool,
)
from agent_core.tools.builtin.apply_patch import _prepare_changes
from agent_core.files import BoundFile, bind_file, filesystem
from agent_core.turn_control import AgentCancelled, TurnControl
from tests.file_write_fixtures import patch_text, write_call


class FileToolBoundaryTest(unittest.TestCase):
    def test_tools_reject_a_stale_canonical_path_through_a_link(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            outside = root / "outside"
            workspace.mkdir()
            outside.mkdir()
            original = outside / "file.txt"
            original.write_bytes(b"old\n")
            link = workspace / "linked"
            if os.name == "nt":
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                    check=True, capture_output=True,
                    timeout=30,
                )
            else:
                link.symlink_to(outside, target_is_directory=True)

            try:
                context = ToolExecutionContext(ToolRuntimeServices(Workspace(workspace), Session()))
                for tool in (ReadFileTool(), WriteFileTool(), EditFileTool(), ApplyPatchTool()):
                    with self.subTest(tool=tool.name):
                        call = (
                            ToolCall("read", "read_file", {"path": "file.txt"})
                            if tool.name == "read_file"
                            else write_call(tool.name)
                        )
                        catalog = ToolCatalog([tool]).select([tool.name], context)
                        with patch.object(Workspace, "resolve_path", return_value=link / original.name):
                            self.assertIsNotNone(catalog.execute(call).error)
                        self.assertEqual(original.read_bytes(), b"old\n")
                        self.assertEqual(list(outside.iterdir()), [original])
            finally:
                if os.name == "nt":
                    link.rmdir()

    def test_create_never_replaces_a_file_present_at_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "file.txt"
            target.write_bytes(b"old")
            with bind_file(root, Path(target.name)) as file:
                with self.assertRaises(FileExistsError):
                    file.write(b"new", replace=False, mode=None)
            self.assertEqual(target.read_bytes(), b"old")
            self.assertEqual(list(root.iterdir()), [target])


class FileWritePermissionTest(unittest.TestCase):
    def test_presets_cover_all_file_writers_and_record_approval(self) -> None:
        for name in ("apply_patch", "edit_file", "write_file"):
            for preset in PermissionPreset:
                for approved in (False, True):
                    with self.subTest(tool=name, preset=preset, approved=approved):
                        with tempfile.TemporaryDirectory() as directory:
                            root = Path(directory)
                            target = root / "file.txt"
                            target.write_bytes(b"old\n")
                            session = Session()
                            session.set_permission_preset(preset)
                            session.begin_turn("turn")
                            request = Mock(return_value=approved)
                            controller = PermissionController(session, FileWriteApprovalPolicy(request))
                            router = ExecutionRouter(Mock(), Mock(), authority=lambda: controller.authority)
                            context = ToolExecutionContext(ToolRuntimeServices(
                                Workspace(root), session, execution_router=router,
                            ))
                            tools = ToolCatalog([ApplyPatchTool(), EditFileTool(), WriteFileTool()]).select(
                                [name], context, policy=controller,
                            )
                            call = write_call(name)
                            self.assertIs(router.resolve(call).scope, ExecutionScope.WORKSPACE)

                            result = tools.execute(call)

                            if preset is PermissionPreset.ASK_FOR_APPROVAL:
                                request.assert_called_once()
                                self.assertEqual(request.call_args.kwargs, {"kind": "file", "tool_name": name, "context": ANY})
                                approval = request.call_args.kwargs["context"]
                                self.assertIs(approval.services.session, session)
                                self.assertEqual(approval.invocation.origin_turn_id, "turn")
                                self.assertIn(name, request.call_args.args[0])
                                self.assertIn("file.txt", request.call_args.args[0])
                                self.assertEqual(session.user_anchors[-1].source, "approval_response")
                                self.assertIn(
                                    "approved" if approved else "denied",
                                    session.user_anchors[-1].content,
                                )
                            else:
                                request.assert_not_called()
                                self.assertFalse(session.user_anchors)
                            allowed = approved or preset is not PermissionPreset.ASK_FOR_APPROVAL
                            self.assertEqual(result.error is None, allowed)
                            self.assertEqual(result.executed, allowed)
                            self.assertEqual(target.read_bytes(), b"new\n" if allowed else b"old\n")

    def test_approval_denial_prevents_patch_creation_and_deletion(self) -> None:
        for body in (
            "*** Add File: new/deep/file.txt\n+new",
            "*** Delete File: file.txt",
        ):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                target = root / "file.txt"
                target.write_bytes(b"old\n")
                session = Session()
                session.set_permission_preset(PermissionPreset.ASK_FOR_APPROVAL)
                controller = PermissionController(session, FileWriteApprovalPolicy(lambda *args, **kwargs: False))
                context = ToolExecutionContext(ToolRuntimeServices(
                    Workspace(root), session,
                    execution_router=ExecutionRouter(Mock(), Mock(), authority=controller.authority),
                ))
                tools = ToolCatalog([ApplyPatchTool()]).select(["apply_patch"], context, policy=controller)

                result = tools.execute(ToolCall("patch", "apply_patch", {"patch": patch_text(body)}))

                self.assertEqual(result.error.type, "PermissionError")
                self.assertEqual(target.read_bytes(), b"old\n")
                self.assertFalse((root / "new").exists())

    def test_file_approval_policy_ignores_other_tools(self) -> None:
        request = Mock(return_value=False)
        self.assertFalse(FileWriteApprovalPolicy(request).authorize(
            ToolCall("read", "read_file", {"path": "file.txt"}), None,
        ))
        request.assert_not_called()

    def test_large_payload_is_only_stored_in_the_original_tool_call(self) -> None:
        marker = "FULL_PAYLOAD_END_MARKER"
        payload = "预览" * 3000 + "\n" + "line\n" * 10 + marker
        for name in ("apply_patch", "edit_file", "write_file"):
            for approved in (True, False):
                with self.subTest(tool=name, approved=approved), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    target = root / "file.txt"
                    target.write_bytes(b"old\n")
                    arguments = {
                        "apply_patch": {"patch": patch_text(
                            "*** Update File: file.txt\n@@\n-old\n"
                            + "\n".join("+" + line for line in payload.split("\n"))
                        )},
                        "edit_file": {"path": "file.txt", "old_text": "old\n", "new_text": payload},
                        "write_file": {"path": "file.txt", "content": payload, "overwrite": True},
                    }[name]
                    call = ToolCall("write", name, arguments)
                    session = Session()
                    session.set_permission_preset(PermissionPreset.ASK_FOR_APPROVAL)
                    session.begin_turn("turn")
                    session.add_item("assistant", None, tool_calls=(call,))
                    request = Mock(return_value=approved)
                    controller = PermissionController(session, FileWriteApprovalPolicy(request))
                    context = ToolExecutionContext(ToolRuntimeServices(
                        Workspace(root), session,
                        execution_router=ExecutionRouter(Mock(), Mock(), authority=controller.authority),
                    ))
                    tools = ToolCatalog([ApplyPatchTool(), EditFileTool(), WriteFileTool()]).select(
                        [name], context, policy=controller,
                    )

                    result = tools.execute(call)

                    description = request.call_args.args[0]
                    text = arguments["patch"] if name == "apply_patch" else payload
                    self.assertIn(f"{len(text.encode('utf-8'))} bytes", description)
                    self.assertIn(f"{text.count(chr(10)) + 1} lines", description)
                    self.assertIn("file.txt", description)
                    self.assertIn("预览", description)
                    self.assertNotIn(marker, description)
                    self.assertLessEqual(len(description), 2048)
                    self.assertLessEqual(max(map(len, description.splitlines())), 160)
                    interaction = session.user_anchors[-1].content
                    self.assertIn(description, interaction)
                    self.assertNotIn(marker, interaction)
                    self.assertLess(len(interaction), 2200)
                    self.assertEqual(result.error is None, approved)
                    expected = payload + "\n" if name == "apply_patch" else payload
                    self.assertEqual(target.read_bytes(), expected.encode("utf-8") if approved else b"old\n")

                    store = JsonlSessionStore(root / "sessions")
                    store.bind_workspace(session.session_id, root)
                    store.append_events(session.session_id, session.journal, workspace=root)
                    restored = store.load(session.session_id)
                    self.assertEqual(restored.user_anchors[-1].content, interaction)
                    self.assertEqual(restored.items[-2].tool_calls[0].arguments, arguments)
                    self.assertEqual(sum(
                        json.dumps(event.payload, ensure_ascii=False).count(marker)
                        for event in restored.journal
                    ), 1)

    def test_patch_summary_bounds_the_file_list_and_reports_omitted_files(self) -> None:
        request = Mock(return_value=True)
        body = "\n".join(f"*** Add File: path/{index}.txt\n+new" for index in range(20))
        call = ToolCall("patch", "apply_patch", {"patch": patch_text(body)})

        context = ToolExecutionContext(ToolRuntimeServices(Workspace(Path.cwd()), Session()))
        FileWriteApprovalPolicy(request).authorize(call, context)

        description = request.call_args.args[0]
        self.assertIn("20 files", description)
        self.assertIn("path/0.txt", description)
        self.assertIn("path/7.txt", description)
        self.assertNotIn("path/8.txt", description)
        self.assertIn("12 more files", description)
        self.assertLessEqual(len(description), 2048)

    def test_edit_summary_bounds_both_text_fields_and_long_paths(self) -> None:
        request = Mock(return_value=True)
        call = ToolCall("edit", "edit_file", {
            "path": "src/" + "p" * 5000,
            "old_text": "old" * 10000,
            "new_text": "新" * 10000,
        })

        context = ToolExecutionContext(ToolRuntimeServices(Workspace(Path.cwd()), Session()))
        FileWriteApprovalPolicy(request).authorize(call, context)

        description = request.call_args.args[0]
        self.assertIn("Old text: 30000 bytes, 1 lines", description)
        self.assertIn("New text: 30000 bytes, 1 lines", description)
        self.assertNotIn(call.arguments["old_text"], description)
        self.assertNotIn(call.arguments["new_text"], description)
        self.assertLessEqual(max(map(len, description.splitlines())), 166)
        self.assertLessEqual(len(description), 2048)


class ApplyPatchRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.context = ToolExecutionContext(ToolRuntimeServices(Workspace(self.root), Session()))
        self.tools = ToolCatalog([ApplyPatchTool()]).select(["apply_patch"], self.context)

    def apply(self, body: str):
        return self.tools.execute(ToolCall("patch", "apply_patch", {"patch": patch_text(body)}))

    def test_append_keeps_lines_separate_without_adding_a_final_newline(self) -> None:
        for original in (b"old", b"first\r\nold"):
            with self.subTest(original=original):
                target = self.root / "file.txt"
                target.write_bytes(original)
                result = self.apply("*** Update File: file.txt\n@@\n old\n+new")
                self.assertIsNone(result.error)
                newline = b"\r\n" if b"\r\n" in original else b"\n"
                self.assertEqual(target.read_bytes(), original + newline + b"new")

    def test_preserves_mixed_line_endings_including_the_last_line(self) -> None:
        target = self.root / "file.txt"
        target.write_bytes(b"old\nkeep\r\n")
        result = self.apply("*** Update File: file.txt\n@@\n-old\n+new")
        self.assertIsNone(result.error)
        self.assertEqual(target.read_bytes(), b"new\nkeep\r\n")

    def test_numbered_insertions_support_start_middle_end_and_empty_file(self) -> None:
        cases = (
            (b"one\ntwo\n", "@@ -0,0 +1,1 @@", b"new\none\ntwo\n"),
            (b"one\ntwo\n", "@@ -1,0 +2,1 @@", b"one\nnew\ntwo\n"),
            (b"one\ntwo", "@@ -2,0 +3,1 @@", b"one\ntwo\nnew"),
            (b"", "@@ -0,0 +1,1 @@", b"new\n"),
        )
        for original, header, expected in cases:
            with self.subTest(header=header, original=original):
                target = self.root / "file.txt"
                target.write_bytes(original)
                result = self.apply(f"*** Update File: file.txt\n{header}\n+new")
                self.assertIsNone(result.error)
                self.assertEqual(target.read_bytes(), expected)

    def test_rejects_out_of_bounds_and_overlapping_ranges_before_any_write(self) -> None:
        bodies = (
            "@@ -99,0 +100,1 @@\n+new",
            "@@ -2,2 +2,1 @@\n-two\n-missing\n+new",
            "@@ -2 +2 @@\n-two\n+new\n@@ -1 +1 @@\n-one\n+new",
        )
        target = self.root / "file.txt"
        for body in bodies:
            with self.subTest(body=body):
                target.write_bytes(b"one\ntwo\n")
                result = self.apply("*** Add File: new/deep/file.txt\n+new\n*** Update File: file.txt\n" + body)
                self.assertIsNotNone(result.error)
                self.assertEqual(target.read_bytes(), b"one\ntwo\n")
                self.assertFalse((self.root / "new").exists())

    def test_multiple_numbered_hunks_account_for_insertions_and_deletions(self) -> None:
        target = self.root / "file.txt"
        target.write_bytes(b"one\ntwo\nthree\nfour\n")
        result = self.apply(
            "*** Update File: file.txt\n"
            "@@ -1,0 +2,1 @@\n+inserted\n"
            "@@ -3,1 +3,0 @@\n-three\n"
            "@@ -4,1 +4,1 @@\n-four\n+last"
        )
        self.assertIsNone(result.error)
        self.assertEqual(target.read_bytes(), b"one\ninserted\ntwo\nlast\n")

    def test_creates_shared_missing_parent_directories(self) -> None:
        result = self.apply("*** Add File: src/deep/a.txt\n+a\n*** Add File: src/deep/b.txt\n+b")
        self.assertIsNone(result.error)
        self.assertEqual((self.root / "src/deep/a.txt").read_bytes(), b"a\n")
        self.assertEqual((self.root / "src/deep/b.txt").read_bytes(), b"b\n")

    def test_rejects_parent_file_conflicts_without_creating_anything(self) -> None:
        for body in (
            "*** Add File: new\n+file\n*** Add File: new/file.txt\n+child",
            "*** Add File: new/file.txt\n+child\n*** Add File: new\n+file",
        ):
            with self.subTest(body=body):
                result = self.apply(body)
                self.assertIn("also used as a parent", result.error.message)
                self.assertFalse((self.root / "new").exists())
        (self.root / "blocker").write_bytes(b"file")
        result = self.apply("*** Add File: new/file.txt\n+new\n*** Add File: blocker/deep/file.txt\n+no")
        self.assertEqual(result.error.type, "NotADirectoryError")
        self.assertFalse((self.root / "new").exists())

    def test_deletes_binary_files_without_decoding(self) -> None:
        target = self.root / "file.bin"
        target.write_bytes(b"\xff\xfe\x00")
        result = self.apply("*** Delete File: file.bin")
        self.assertIsNone(result.error)
        self.assertFalse(target.exists())

    def test_reports_partial_failure_through_the_tool_result(self) -> None:
        for name in ("a", "b", "c"):
            (self.root / name).write_bytes(b"old\n")
        body = "\n".join(f"*** Update File: {name}\n@@\n-old\n+new" for name in ("a", "b", "c"))

        write = BoundFile.write

        def fail_second(file, data, **kwargs):
            if file.name == "b":
                raise PermissionError("locked")
            write(file, data, **kwargs)

        with patch.object(BoundFile, "write", fail_second):
            result = self.apply(body)

        self.assertTrue(result.executed)
        self.assertEqual(result.error.type, "PatchApplyError")
        details = json.loads(result.to_content())["error"]["details"]
        self.assertEqual(details["completed"], [{"path": "a", "operation": "updated"}])
        self.assertEqual(details["failed"], {"path": "b", "operation": "updated"})
        self.assertEqual(details["pending"], [{"path": "c", "operation": "updated"}])
        self.assertEqual(details["cause"]["type"], "PermissionError")
        self.assertEqual((self.root / "a").read_bytes(), b"new\n")
        self.assertEqual((self.root / "b").read_bytes(), b"old\n")
        self.assertEqual((self.root / "c").read_bytes(), b"old\n")

    def test_failed_atomic_replace_keeps_original_file_and_cleans_temporary(self) -> None:
        target = self.root / "file.txt"
        target.write_bytes(b"old\n")
        module, operation = (filesystem, "_rename") if os.name == "nt" else (os, "replace")
        with patch.object(module, operation, side_effect=PermissionError("locked")):
            result = self.apply("*** Update File: file.txt\n@@\n-old\n+new")
        self.assertEqual(result.error.details["completed"], [])
        self.assertEqual(target.read_bytes(), b"old\n")
        self.assertEqual(list(self.root.iterdir()), [target])

    def test_cancellation_after_preparation_prevents_writes(self) -> None:
        control = TurnControl()
        self.context = ToolExecutionContext(
            ToolRuntimeServices(Workspace(self.root), Session()), ToolInvocation(cancellation=control),
        )
        tools = ToolCatalog([ApplyPatchTool()]).select(["apply_patch"], self.context)

        def cancel_after_validation(*args):
            changes = _prepare_changes(*args)
            control.cancel()
            return changes

        with patch("agent_core.tools.builtin.apply_patch._prepare_changes", side_effect=cancel_after_validation):
            with self.assertRaises(AgentCancelled):
                tools.execute(ToolCall("patch", "apply_patch", {
                    "patch": patch_text("*** Add File: new/file.txt\n+new"),
                }))
        self.assertFalse((self.root / "new").exists())

    def test_matching_diagnostics_include_hunk_and_expected_context(self) -> None:
        (self.root / "file.txt").write_bytes(b"one\ntwo\n")
        result = self.apply("*** Update File: file.txt\n@@\n-one\n+new\n@@\n-missing\n+new")
        self.assertIn("hunk 2", result.error.message)
        self.assertIn("missing", result.error.message)
        self.assertEqual((self.root / "file.txt").read_bytes(), b"one\ntwo\n")

    def test_tolerates_context_trailing_whitespace_and_preserves_original_bytes(self) -> None:
        target = self.root / "file.txt"
        target.write_bytes(b"before \t\r\nold\r\ninside\t\r\nremove\r\nafter \r\n")
        result = self.apply(
            "*** Update File: file.txt\n@@\n before\n-old\n+new\n"
            " inside \n-remove\n+replacement\n after"
        )
        self.assertIsNone(result.error)
        self.assertEqual(
            target.read_bytes(),
            b"before \t\r\nnew\r\ninside\t\r\nreplacement\r\nafter \r\n",
        )

    def test_discards_at_most_two_outer_context_lines_without_overwriting_them(self) -> None:
        cases = (
            ("before\nold\nafter", " stale\n-old\n+new\n after"),
            ("before\nold\nafter", " before\n-old\n+new\n stale"),
            ("before\nold\nafter", " stale\n-old\n+new\n stale"),
            ("before\nold\nafter", " stale\n stale\n-old\n+new\n after"),
            ("before\nold\nafter", " before\n-old\n+new\n stale\n stale"),
            ("old", " stale\n-old\n+new\n stale"),
        )
        target = self.root / "file.txt"
        for original, hunk in cases:
            with self.subTest(hunk=hunk):
                target.write_bytes(original.encode())
                result = self.apply(f"*** Update File: file.txt\n@@\n{hunk}")
                self.assertIsNone(result.error)
                self.assertEqual(target.read_bytes(), original.replace("old", "new").encode())

    def test_exact_full_context_takes_priority_over_relaxed_matches(self) -> None:
        target = self.root / "file.txt"
        target.write_bytes(b"before \nold\nafter\nbefore\nold\nafter\n")
        # Even a numbered hint at a weaker match cannot beat full exact context.
        result = self.apply(
            "*** Update File: file.txt\n@@ -1,3 +1,3 @@\n before\n-old\n+new\n after"
        )
        self.assertIsNone(result.error)
        self.assertEqual(target.read_bytes(), b"before \nold\nafter\nbefore\nnew\nafter\n")

    def test_whitespace_full_context_takes_priority_over_trimmed_matches(self) -> None:
        target = self.root / "file.txt"
        target.write_bytes(b"before \nold\nafter\nother\nold\nafter\n")
        result = self.apply("*** Update File: file.txt\n@@\n before\n-old\n+new\n after")
        self.assertIsNone(result.error)
        self.assertEqual(target.read_bytes(), b"before \nnew\nafter\nother\nold\nafter\n")

    def test_numbered_hunks_relocate_uniquely_and_ignore_stale_new_positions(self) -> None:
        target = self.root / "file.txt"
        target.write_bytes(b"intro\none\ntwo\nthree\n")
        result = self.apply(
            "*** Update File: file.txt\n@@ -1 +99,2 @@\n-one\n+first\n+extra\n"
            "@@ -99 +3 @@\n-three\n+last"
        )
        self.assertIsNone(result.error)
        self.assertEqual(target.read_bytes(), b"intro\nfirst\nextra\ntwo\nlast\n")

    def test_numbered_full_matches_disambiguate_exact_and_whitespace_context(self) -> None:
        target = self.root / "file.txt"
        for ending in (b"", b" \t"):
            with self.subTest(ending=ending):
                block = b"before" + ending + b"\nold\nafter\n"
                target.write_bytes(block * 2)
                result = self.apply(
                    "*** Update File: file.txt\n@@ -4,3 +4,3 @@\n before\n-old\n+new\n after"
                )
                self.assertIsNone(result.error)
                self.assertEqual(target.read_bytes(), block + block.replace(b"old", b"new"))

    def test_relaxed_matching_rejects_ambiguity_before_any_write(self) -> None:
        cases = (
            (b"before \nold\nafter\nbefore\t\nold\nafter\n", "@@\n before\n-old\n+new\n after"),
            (b"a\nold\nb\na\nold\nb\n", "@@\n stale\n-old\n+new\n b"),
            # A range hint must not select between ambiguous trimmed matches.
            (b"a\nold\nb\na\nold\nb\n", "@@ -1,3 +1,3 @@\n stale\n-old\n+new\n b"),
            # Different ways to trim context must be checked together.
            (b"a\nold\nx\ny\nold\nb\n", "@@\n a\n-old\n+new\n b"),
        )
        target = self.root / "file.txt"
        for original, hunk in cases:
            with self.subTest(hunk=hunk, original=original):
                target.write_bytes(original)
                result = self.apply("*** Add File: new.txt\n+new\n*** Update File: file.txt\n" + hunk)
                self.assertIn("ambiguous", result.error.message)
                self.assertEqual(target.read_bytes(), original)
                self.assertFalse((self.root / "new.txt").exists())

    def test_relaxation_keeps_removals_and_internal_context_exact_and_is_bounded(self) -> None:
        cases = (
            (b"old \n", "-old\n+new"),
            (b"    old\n", "-old\n+new"),
            (b"different\n", "-old\n+new"),
            (b"old\nchanged\nremove\n", "-old\n+new\n stale\n-remove\n+new"),
            (b"old\n", " stale\n stale\n-old\n+new\n stale"),
            # Pure insertions have no exact removal to anchor trimmed context.
            (b"before\nafter\n", " stale\n+new\n after"),
            (b"\n", " stale\n-\n+new"),
        )
        target = self.root / "file.txt"
        for original, hunk in cases:
            with self.subTest(hunk=hunk):
                target.write_bytes(original)
                result = self.apply(f"*** Update File: file.txt\n@@\n{hunk}")
                self.assertIn("did not match", result.error.message)
                self.assertEqual(target.read_bytes(), original)

    def test_trimmed_matches_preserve_context_between_hunks(self) -> None:
        target = self.root / "file.txt"
        target.write_bytes(b"before\nold\nkeep\nremove\nafter\n")
        result = self.apply(
            "*** Update File: file.txt\n@@\n stale\n-old\n+new\n stale\n"
            "@@\n stale\n-remove\n+last\n stale"
        )
        self.assertIsNone(result.error)
        self.assertEqual(target.read_bytes(), b"before\nnew\nkeep\nlast\nafter\n")

    @unittest.skipIf(os.name == "nt", "POSIX file mode semantics")
    def test_all_file_writers_preserve_executable_permissions(self) -> None:
        for tool in (ApplyPatchTool(), EditFileTool(), WriteFileTool()):
            with self.subTest(tool=tool.name):
                target = self.root / "file.txt"
                target.write_bytes(b"old\n")
                target.chmod(0o751)
                tools = ToolCatalog([tool]).select([tool.name], self.context)
                result = tools.execute(write_call(tool.name))
                self.assertIsNone(result.error)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o751)
