from typing import Callable

from ..approval import approval_description
from ..execution.process import command_display
from ..execution.router import WORKSPACE_WRITE_TOOLS
from .base import ToolCall, ToolPolicy
from .context import ToolExecutionContext


class ShellApprovalPolicy:
    def __init__(
        self,
        request_permission: Callable[..., bool],
    ) -> None:
        self._request_permission = request_permission

    def authorize(
        self, call: ToolCall, context: ToolExecutionContext
    ) -> bool:
        route = context.invocation.execution
        if route is not None and route.command is not None:
            command = (
                f"[{route.command.scope.value}] {command_display(route.command.argv)}\n"
                f"{approval_description(call)}"
            )
        elif call.name in {"shell", "_hook_command"}:
            command = call.arguments.get("command")
            if not isinstance(command, str) or not command:
                return False
            if call.name == "_hook_command":
                command = "[Hook] " + command_display((command, *call.arguments["args"]))
        else:
            return False
        if not context.invocation.interactive or not self._request_permission(command, context=context):
            raise PermissionError("shell command was not approved")
        return True


class FileWriteApprovalPolicy:
    def __init__(self, request_permission: Callable[..., bool]) -> None:
        self._request_permission = request_permission

    def authorize(self, call: ToolCall, context: ToolExecutionContext) -> bool:
        if call.name not in WORKSPACE_WRITE_TOOLS:
            return False
        if not context.invocation.interactive or not self._request_permission(
            approval_description(call), kind="file", tool_name=call.name, context=context,
        ):
            raise PermissionError("file change was not approved")
        return True


class CompositeToolPolicy:
    def __init__(self, *policies: ToolPolicy) -> None:
        self._policies = tuple(policies)

    def authorize(
        self, call: ToolCall, context: ToolExecutionContext
    ) -> bool:
        consulted = False
        for policy in self._policies:
            consulted = bool(policy.authorize(call, context)) or consulted
        return consulted


class McpApprovalPolicy:
    def __init__(
        self,
        request_permission: Callable[[ToolCall, ToolExecutionContext], bool],
        requires_approval: Callable[..., bool],
    ) -> None:
        self._request_permission = request_permission
        self._requires_approval = requires_approval

    def authorize(
        self, call: ToolCall, context: ToolExecutionContext
    ) -> bool:
        if not self._requires_approval(call.name):
            return False
        if not context.invocation.interactive or not self._request_permission(call, context):
            raise PermissionError("MCP tool call was not approved")
        return True


class ComputerApprovalPolicy:
    """Ask for approval before desktop capture, input or application launch."""

    def __init__(self, request_permission: Callable[..., bool]) -> None:
        self._request_permission = request_permission

    def authorize(self, call: ToolCall, context: ToolExecutionContext) -> bool:
        if call.name not in {"computer_action", "computer_screenshot"}:
            return False
        if not context.invocation.interactive or not self._request_permission(
            f"{call.name}({call.arguments})", kind="computer", context=context
        ):
            raise PermissionError("computer action was not approved")
        return True
