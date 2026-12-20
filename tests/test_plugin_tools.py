import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_core import (
    AgentCancelled, CommandExecutionResult, ExecutionRouter, PermissionController, PermissionPreset,
    Session, ShellApprovalPolicy, ToolCall, ToolExecutionContext, ToolRuntimeServices, ToolInvocation, TurnControl,
    ToolResultNormalizer, WORKSPACE_ONLY_AUTHORITY, Workspace, builtin_catalog,
)
from agent_core.hooks import HookResult
from agent_core.tools.command import CommandTool
from agent_core.mcp.tool import McpTool
from agent_runtime.plugins import PluginManager
from tests.plugin_fixtures import write_manifest


class PluginToolTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.entry = {
            "name": "shell", "description": "Echo a message",
            "parameters": {
                "type": "object", "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            "command": "python", "args": ["${PLUGIN_ROOT}/run.py", "", "fixed"],
        }
        self.workspace = Mock()
        self.host = Mock()
        self.workspace.execute.return_value = CommandExecutionResult("python", 0, "ok", "")
        self.session = Session()
        self.session.permission_preset = PermissionPreset.WORKSPACE_ACCESS
        self.approve = Mock(return_value=False)
        self.policy = PermissionController(self.session, ShellApprovalPolicy(self.approve))

    def select(self, scope="workspace", *, authority=None, interactive=True, hooks=None):
        manifest = write_manifest(self.root, "demo", tools=[{**self.entry, "scope": scope}])
        tools, warnings = PluginManager.discover(self.root).load_tools()
        self.assertEqual(warnings, ())
        tool, = tools
        self.plugin = manifest.parent.resolve()
        self.name = tool.name
        context = ToolExecutionContext(ToolRuntimeServices(
            Workspace(self.root), self.session, hooks=hooks,
            execution_router=ExecutionRouter(
                self.workspace, self.host, authority=authority or (lambda: self.policy.authority),
            ),
        ), ToolInvocation(allow_interaction=interactive))
        catalog = builtin_catalog().extend(tools)
        return catalog.select([tool.name], context, policy=self.policy)

    def test_fixed_argv_and_scope_with_utf8_json_stdin(self):
        tools = self.select()
        args = {"text": "中文 & echo", "command": "other", "scope": "host", "timeout_seconds": 1}
        control = TurnControl()
        with patch.object(CommandTool, "execute", autospec=True, side_effect=CommandTool.execute) as execute:
            result = tools.execute(ToolCall("id", self.name, args), turn_control=control)
        invocation = execute.call_args.args[-1]
        self.assertIsInstance(invocation, ToolInvocation)
        self.assertIs(invocation.execution.executor, self.workspace)
        self.assertIs(invocation.cancellation, control)
        self.assertIsNone(result.error)
        self.assertEqual(result.output["stdout"], "ok")
        self.workspace.execute.assert_called_once_with(
            ("python", f"{self.plugin}/run.py", "", "fixed"), 60,
            cancellation=control, stdin=json.dumps(args, ensure_ascii=False).encode("utf-8"),
            read_only_paths=(self.plugin,),
        )
        self.host.execute.assert_not_called()
        self.approve.assert_not_called()

    def test_invalid_input_never_runs_command(self):
        tools = self.select()
        for arguments in ({}, {"text": 1}):
            result = tools.execute(ToolCall("id", self.name, arguments))
            self.assertEqual(result.error.type, "invalid_tool_arguments")
        self.workspace.execute.assert_not_called()

    def test_hook_denial_precedes_approval_and_execution(self):
        hooks = Mock()
        hooks.run.return_value = HookResult("deny", "blocked")
        tools = self.select("host", hooks=hooks)
        call = ToolCall("id", self.name, {"text": "example"})
        self.assertEqual(tools.execute(call).error.type, "HookDenied")
        self.assertEqual(hooks.run.call_args.args[:2], ("PreToolUse", {"tool_call": call.to_dict()}))
        self.approve.assert_not_called()
        self.host.execute.assert_not_called()

    def test_cancelling_during_approval_prevents_process_launch(self):
        control = TurnControl()
        self.approve.side_effect = lambda *args, **kwargs: control.cancel() or True
        tools = self.select("host")
        with self.assertRaises(AgentCancelled):
            tools.execute(ToolCall("id", self.name, {"text": "example"}), turn_control=control)
        self.host.execute.assert_not_called()

    def test_timeout_and_large_output_use_shell_artifact_handling(self):
        self.entry["timeout_seconds"] = 4
        tools = self.select()
        self.workspace.execute.return_value = CommandExecutionResult(
            "python", -1, "a" * 50000, "diagnostic", timed_out=True, timeout_seconds=4,
        )
        result = tools.execute(ToolCall("id", self.name, {"text": "example"}))
        self.assertEqual(self.workspace.execute.call_args.args[1], 4)
        self.assertTrue(result.output["timed_out"])
        sessions = self.root / "sessions"
        content = ToolResultNormalizer(
            Workspace(self.root), self.session.session_id, sessions_directory=sessions,
        ).normalize(result)
        self.assertIn("artifact_path", content)
        self.assertIn("diagnostic", content)
        self.assertTrue(list(sessions.rglob("*.txt")))

    def test_host_approval_describes_actual_command_and_arguments(self):
        tools = self.select("host")
        call = ToolCall("id", self.name, {"scope": "workspace", "text": "example"})
        result = tools.execute(call)
        self.assertEqual(result.error.type, "PermissionError")
        self.host.execute.assert_not_called()
        self.workspace.execute.assert_not_called()
        prompt = self.approve.call_args.args[0]
        for text in ("[host]", "run.py", self.name, "example"):
            self.assertIn(text, prompt)
        self.approve.return_value = True
        self.host.execute.return_value = CommandExecutionResult("python", 3, "", "failed")
        result = tools.execute(call)
        self.host.execute.assert_called_once()
        self.assertEqual(result.output["exit_code"], 3)
        self.assertEqual(result.output["stderr"], "failed")

    def test_unattended_host_call_cannot_request_approval(self):
        tools = self.select("host", interactive=False)
        result = tools.execute(ToolCall("id", self.name, {"text": "example"}))
        self.assertEqual(result.error.type, "PermissionError")
        self.approve.assert_not_called()
        self.host.execute.assert_not_called()

    def test_workspace_only_authority_rejects_host_before_approval(self):
        tools = self.select("host", authority=WORKSPACE_ONLY_AUTHORITY)
        result = tools.execute(ToolCall("id", self.name, {"text": "example"}))
        self.assertIn("exceeds authority", result.error.message)
        self.approve.assert_not_called()
        self.host.execute.assert_not_called()

    def test_ambiguous_names_are_excluded_and_other_tools_are_sorted(self):
        write_manifest(self.root, "one.two", tools=[self.entry, {**self.entry, "name": "z"}])
        write_manifest(self.root, "one_two", tools=[self.entry, {**self.entry, "name": "a"}])
        write_manifest(self.root, "off", tools=[self.entry], enabled=False)
        write_manifest(self.root, "demo", tools=[self.entry])
        tools, warnings = PluginManager.discover(self.root).load_tools()
        self.assertEqual([t.name for t in tools], [
            "plugin__demo__shell", "plugin__one_two__a", "plugin__one_two__z",
        ])
        warning, = warnings
        for text in ("plugin__one_two__shell", "one.two", "one_two"):
            self.assertIn(text, warning)
        catalog = builtin_catalog().extend((*tools, McpTool("demo", "shell", "Echo", {})))
        self.assertTrue({"shell", "plugin__demo__shell", "mcp__demo__shell"} <= set(catalog.names))
