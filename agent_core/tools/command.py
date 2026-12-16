"""Stateless tools backed by fixed argv commands with JSON on stdin."""

import json
from collections.abc import Mapping
from pathlib import Path

from ..execution.router import DeclaredCommand
from .base import JSONValue, InvocationTool, ToolDefinition, ToolError, ToolExecutionError, ToolOutput
from .builtin.shell import _command_output
from .context import ToolCapabilityFacts, ToolInvocation


def execute_json_command(
    invocation: ToolInvocation, argv: tuple[str, ...], payload: Mapping[str, object],
    timeout_seconds: int, root: Path,
) -> JSONValue | ToolOutput:
    route = invocation.execution
    if route is None or route.executor is None:
        raise RuntimeError("command execution was not resolved")
    return _command_output(route.executor.execute(
        argv, timeout_seconds, cancellation=invocation.cancellation,
        stdin=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        read_only_paths=(root,),
    ))


class CommandTool(InvocationTool):
    def __init__(
        self, definition: ToolDefinition, command: DeclaredCommand, *,
        root: Path, timeout_seconds: int,
    ) -> None:
        from jsonschema import Draft202012Validator, SchemaError
        from referencing import Registry

        try:
            Draft202012Validator.check_schema(definition.parameters)
        except SchemaError as error:
            raise ValueError(f"invalid parameters for '{definition.name}': {error.message}") from error
        # A schema must never trigger network or filesystem access during validation.
        self._validator = Draft202012Validator(definition.parameters, registry=Registry())
        self.name = definition.name
        self._definition = definition
        self.declared_command = command
        self._root = root
        self._timeout_seconds = timeout_seconds

    def available(self, facts: ToolCapabilityFacts) -> bool:
        return facts.execution

    def definition(self, facts: ToolCapabilityFacts) -> ToolDefinition:
        return self._definition

    def execute(
        self, arguments: dict[str, JSONValue], invocation: ToolInvocation,
    ) -> JSONValue | ToolOutput:
        error = next(self._validator.iter_errors(arguments), None)
        if error is not None:
            raise ToolExecutionError(ToolError(
                "invalid_tool_arguments", f"{error.json_path}: {error.message}",
            ))
        return execute_json_command(
            invocation, self.declared_command.argv, arguments, self._timeout_seconds, self._root,
        )
