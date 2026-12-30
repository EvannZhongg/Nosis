"""Workspace-only condition scripts. No shell command or interpreter comes from the task."""

import json
import sys
from pathlib import Path

from ..execution.authority import ExecutionScope
from ..execution.router import DeclaredCommand, ExecutionRouter
from ..workspace import Workspace
from .models import ProbeTrigger


def probe_path(workspace: Workspace, trigger: ProbeTrigger) -> Path:
    path = workspace.resolve_path(trigger.script)
    if path.suffix != ".py" or not path.is_file():
        raise ValueError("probe script must be an existing workspace Python file")
    return path


def run_probe(workspace: Workspace, trigger: ProbeTrigger, router: ExecutionRouter) -> tuple[bool, object]:
    from ..tools.base import ToolCall

    script = probe_path(workspace, trigger)
    command = DeclaredCommand(
        (str(Path(sys.executable).resolve()), "-I", "-S", "-B", "-X", "utf8", "-"),
        ExecutionScope.WORKSPACE,
    )
    route = router.resolve(ToolCall("probe", "shell", {}), command)
    if not route.authority.allows_unattended(ExecutionScope.WORKSPACE):
        raise PermissionError("probe requires unattended workspace access")
    assert route.executor is not None
    # Pass a bounded snapshot through the helper. The child never reopens a mutable path.
    with script.open("rb") as file:
        source = file.read(65537)
    if len(source) > 65536:
        raise ValueError("probe script exceeds 64 KiB")
    result = route.executor.execute(command.argv, timeout_seconds=5, stdin=source)
    try:
        if result.timed_out:
            raise TimeoutError("probe exceeded 5 seconds")
        if result.exit_code:
            raise ValueError(f"probe exited with code {result.exit_code}")
        if result.stdout_spool or result.stderr_spool or len(result.stdout.encode()) > 16384:
            raise ValueError("probe output too large")
        payload = json.loads(result.stdout)
        if (not isinstance(payload, dict) or type(payload.get("matched")) is not bool
                or set(payload) - {"matched", "data"}):
            raise ValueError("probe must print a JSON object with boolean matched and optional data")
        json.dumps(payload, allow_nan=False)
        return payload["matched"], payload.get("data")
    finally:
        for spool in (result.stdout_spool, result.stderr_spool):
            if spool is not None:
                spool.cleanup()
