from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from .authority import (
    WORKSPACE_ACCESS_AUTHORITY,
    ExecutionAuthority,
    ExecutionScope,
)
from .executor import CommandExecutor
from .sandbox.base import FilesystemAccess, NetworkAccess

if TYPE_CHECKING:
    from ..tools.base import ToolCall


WORKSPACE_WRITE_TOOLS = frozenset({"apply_patch", "edit_file", "write_file"})


@dataclass(frozen=True)
class DeclaredCommand:
    argv: tuple[str, ...]
    scope: ExecutionScope


@dataclass(frozen=True)
class ResolvedExecution:
    scope: ExecutionScope | None
    authority: ExecutionAuthority
    executor: CommandExecutor | None = None
    command: DeclaredCommand | None = None


AuthoritySource = ExecutionAuthority | Callable[[], ExecutionAuthority]


class ExecutionRouter:
    """Resolve an invocation's authority, scope, and executor once."""

    def __init__(
        self,
        workspace_executor: CommandExecutor,
        host_executor: CommandExecutor,
        *,
        authority: AuthoritySource = WORKSPACE_ACCESS_AUTHORITY,
        host_tool: Callable[[str], bool] | None = None,
    ) -> None:
        self._workspace_executor = workspace_executor
        self._host_executor = host_executor
        self._authority = authority
        self._host_tool = host_tool or (lambda name: False)

    @property
    def authority(self) -> ExecutionAuthority:
        source = self._authority
        return source() if callable(source) else source

    @property
    def workspace_write_restricted(self) -> bool:
        policy = getattr(self._workspace_executor, "policy", None)
        return getattr(policy, "host_filesystem", None) is FilesystemAccess.WRITE_RESTRICTED

    @property
    def workspace_network_allowed(self) -> bool:
        policy = getattr(self._workspace_executor, "policy", None)
        return getattr(policy, "network", None) is NetworkAccess.ALLOW

    def resolve(
        self, call: "ToolCall", command: DeclaredCommand | None = None,
    ) -> ResolvedExecution:
        authority = self.authority
        runs_command = command is not None or call.name in {"shell", "_hook_command"}
        if runs_command:
            scope = command.scope if command is not None else self._shell_scope(call.arguments, authority)
        elif call.name in WORKSPACE_WRITE_TOOLS:
            scope = ExecutionScope.WORKSPACE
        elif call.name in {"computer_action", "computer_screenshot"} or self._host_tool(call.name):
            scope = ExecutionScope.HOST
        else:
            scope = None
        if scope is not None and not authority.allows(scope):
            raise PermissionError(
                f"execution scope '{scope.value}' exceeds authority"
            )
        executor = None
        if runs_command:
            executor = (
                self._workspace_executor
                if scope is ExecutionScope.WORKSPACE
                else self._host_executor
            )
        return ResolvedExecution(scope, authority, executor, command)

    def close(self) -> None:
        try:
            self._workspace_executor.close()
        finally:
            self._host_executor.close()

    @staticmethod
    def _shell_scope(
        arguments: dict[str, object],
        authority: ExecutionAuthority,
    ) -> ExecutionScope:
        value = arguments.get("scope", authority.default_scope.value)
        if not isinstance(value, str):
            raise ValueError("execution scope must be 'workspace' or 'host'")
        try:
            scope = ExecutionScope(value)
        except ValueError as error:
            raise ValueError(
                "execution scope must be 'workspace' or 'host'"
            ) from error
        return scope
