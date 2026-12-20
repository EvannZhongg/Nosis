import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, ClassVar, Protocol, TypeAlias

from ..content import AttachmentPart

if TYPE_CHECKING:
    from ..execution.router import DeclaredCommand
    from .context import ToolCapabilityFacts, ToolExecutionContext, ToolInvocation


JSONValue: TypeAlias = (
    str
    | int
    | float
    | bool
    | None
    | list["JSONValue"]
    | dict[str, "JSONValue"]
)


@dataclass(frozen=True)
class ToolError:
    type: str
    message: str
    details: dict[str, JSONValue] | None = None

    def to_dict(self) -> dict[str, JSONValue]:
        data: dict[str, JSONValue] = {"type": self.type, "message": self.message}
        if self.details is not None:
            data["details"] = self.details
        return data


class ToolExecutionError(Exception):
    """Carry structured execution failure details through the ToolSet."""

    def __init__(self, error: ToolError) -> None:
        super().__init__(error.message)
        self.error = error


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    # Invalid arguments retain the provider's exact text for history and repair.
    arguments: dict[str, JSONValue] | str
    argument_error: ToolError | None = None

    @classmethod
    def from_raw_arguments(cls, id: str, name: str, raw: str) -> "ToolCall":
        try:
            arguments = json.loads(raw)
        except json.JSONDecodeError as error:
            message = str(error)
        else:
            if isinstance(arguments, dict):
                return cls(id, name, arguments)
            message = "arguments must be a JSON object"
        return cls(
            id, name, raw,
            ToolError(
                type="invalid_tool_arguments",
                message=(
                    f"Invalid arguments for tool '{name}': {message}. "
                    "Send a valid JSON object and call the tool again."
                ),
            ),
        )

    @property
    def arguments_json(self) -> str:
        if isinstance(self.arguments, str):
            return self.arguments
        return json.dumps(self.arguments, ensure_ascii=False)

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "id": self.id, "name": self.name, "arguments": self.arguments,
        }
        if self.argument_error is not None:
            data["argument_error"] = self.argument_error.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "ToolCall":
        error = data.get("argument_error")
        return cls(
            data["id"], data["name"], data["arguments"],
            ToolError(**error) if error is not None else None,
        )


def namespaced_tool_name(namespace: str, source: str, name: str) -> str:
    if not source or not name:
        raise ValueError("tool source and name must be non-empty")
    return re.sub(r"[^A-Za-z0-9_-]", "_", f"{namespace}__{source}__{name}")


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, JSONValue]


@dataclass(frozen=True)
class ToolResult:
    tool_call_id: str
    name: str
    output: JSONValue = None
    error: ToolError | None = None
    #: Observation attachments enter model context after the tool results.
    #: With present_to_user=True they are persisted as delivery records only.
    attachments: tuple[AttachmentPart, ...] = ()
    #: Route attachments exclusively to user delivery instead of model input.
    present_to_user: bool = field(default=False, kw_only=True)
    executed: bool = field(default=False, compare=False, repr=False)
    hook_feedback: tuple[str, ...] = field(default=(), compare=False, repr=False)
    # Internal hooks used by tools that spool large results.  They are not
    # part of the serialized tool result; the Runtime consumes them when it
    # normalizes the source text into a bounded Session artifact reading view.
    artifact_writer: Callable[[Path], None] | None = field(
        default=None, compare=False, repr=False
    )
    artifact_cleanup: Callable[[], None] | None = field(
        default=None, compare=False, repr=False
    )
    # Called with json_budget for the returned JSONValue alone. Must satisfy
    # len(json.dumps(value, ensure_ascii=False)) <= json_budget, including
    # JSON syntax, string quotes, and escapes; not the raw string length.
    artifact_preview: Callable[[int], JSONValue] | None = field(
        default=None, compare=False, repr=False
    )

    def __del__(self) -> None:
        # Last-resort cleanup when a tool result is abandoned before the
        # normalizer (for example, cancellation or a failed batch commit).
        cleanup = self.artifact_cleanup
        if cleanup is not None:
            try:
                cleanup()
            except BaseException:
                pass

    def to_content(self) -> str:
        if self.error is not None:
            data: dict[str, JSONValue] = {
                "ok": False,
                "error": self.error.to_dict(),
            }
        else:
            data = {
                "ok": True,
                "output": self.output,
            }
        return json.dumps(data, ensure_ascii=False)


@dataclass(frozen=True)
class ToolOutput:
    """A tool's result when it carries attachments or a spooled artifact.

    A tool returns this instead of a bare :data:`JSONValue` when the
    model needs to see pixels or when a complete result is retained on
    disk: ``output`` is serialized into the tool result as usual, while
    ``attachments`` and artifact hooks are consumed by the Runtime.
    ``present_to_user`` explicitly requests external delivery of attachments;
    ordinary observation media leaves it false.
    """

    output: JSONValue = None
    attachments: tuple[AttachmentPart, ...] = ()
    present_to_user: bool = field(default=False, kw_only=True)
    artifact_writer: Callable[[Path], None] | None = field(
        default=None, compare=False, repr=False
    )
    artifact_cleanup: Callable[[], None] | None = field(
        default=None, compare=False, repr=False
    )
    # Called with json_budget for the returned JSONValue alone. Must satisfy
    # len(json.dumps(value, ensure_ascii=False)) <= json_budget, including
    # JSON syntax, string quotes, and escapes; not the raw string length.
    artifact_preview: Callable[[int], JSONValue] | None = field(
        default=None, compare=False, repr=False
    )


class _ToolSpec(ABC):
    """A stateless capability shared by every Agent of a Runtime.

    Tools may run on several threads at once. Availability and schema
    depend only on immutable capability facts.
    """

    #: Catalog key. Instances may override it when the name is discovered
    #: at runtime, as MCP tools do.
    name: ClassVar[str]

    #: Whether a batch of calls to this tool may run on separate threads.
    concurrent: ClassVar[bool] = False

    #: Fixed process metadata for routing and approval, independent of model input.
    declared_command: "DeclaredCommand | None" = None

    @abstractmethod
    def definition(self, facts: "ToolCapabilityFacts") -> ToolDefinition:
        raise NotImplementedError

    def available(self, facts: "ToolCapabilityFacts") -> bool:
        """Whether this Runtime supplies the dependencies the tool needs."""
        return True


class Tool(_ToolSpec):
    """A tool with access to its Agent's services and the current invocation."""

    @abstractmethod
    def execute(
        self,
        arguments: dict[str, JSONValue],
        context: "ToolExecutionContext",
    ) -> "JSONValue | ToolOutput":
        raise NotImplementedError


class InvocationTool(_ToolSpec):
    """Commands receive only the resolved invocation, without Agent services."""

    @abstractmethod
    def execute(
        self, arguments: dict[str, JSONValue], invocation: "ToolInvocation",
    ) -> JSONValue | ToolOutput:
        raise NotImplementedError


class ToolPolicy(Protocol):
    def authorize(
        self,
        call: ToolCall,
        context: "ToolExecutionContext",
    ) -> bool | None:
        """Authorize a call and report whether the user was consulted."""
        raise NotImplementedError
