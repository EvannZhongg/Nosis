import os
import tempfile
from pathlib import Path
from typing import Collection
from uuid import uuid4

from .. import process as command_process
from ...cancellation import CancellationSignal
from ..process import CommandExecutionResult
from .base import (
    FilesystemAccess,
    NetworkAccess,
    SandboxBackend,
    SandboxPolicy,
    _require_supported_policy,
    _windows_sandbox_environment,
)


class WindowsSandboxBackend(SandboxBackend):
    """Launch a write-restricted process through the Rust sandbox helper."""

    def __init__(self) -> None:
        self._lease = {"id": uuid4().hex, "pid": os.getpid()}
        self._workspaces: set[Path] = set()

    def execute(
        self,
        command: str | tuple[str, ...],
        *,
        working_directory: Path,
        policy: SandboxPolicy,
        timeout_seconds: int,
        cancellation: CancellationSignal | None = None,
        excluded_environment_names: Collection[str] = (),
        stdin: bytes | None = None,
        read_only_paths: tuple[Path, ...] = (),
    ) -> CommandExecutionResult:
        _require_supported_policy(policy, self.default_policy)
        if os.name != "nt":
            raise RuntimeError("the Windows sandbox backend requires Windows")
        workspace = working_directory.resolve()
        self._workspaces.add(workspace)
        return command_process._execute_process(
            command_process.command_argv(command, workspace),
            command=command_process.command_display(command),
            working_directory=workspace,
            timeout_seconds=timeout_seconds,
            cancellation=cancellation,
            environment=_windows_sandbox_environment(excluded_environment_names),
            spool_directory=Path(tempfile.gettempdir()),
            stdin=stdin,
            policy={"platform": "windows", "workspace": str(workspace), "lease": self._lease},
        )

    def close(self) -> None:
        failures = []
        for workspace in tuple(self._workspaces):
            try:
                command_process._run_helper({
                    "protocol_version": command_process.HELPER_PROTOCOL_VERSION,
                    "release_windows_lease": {"workspace": str(workspace), "lease": self._lease},
                }, None)
                self._workspaces.remove(workspace)
            except (OSError, RuntimeError) as error:
                failures.append(error)
        if failures:
            raise ExceptionGroup("Windows workspace cleanup failed", failures)

    @property
    def default_policy(self) -> SandboxPolicy:
        return SandboxPolicy(
            host_filesystem=FilesystemAccess.WRITE_RESTRICTED,
            network=NetworkAccess.ALLOW,
        )
