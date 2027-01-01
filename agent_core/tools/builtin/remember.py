"""Submit a candidate to the Runtime's long-term memory manager."""

from ...memory import MemoryCandidate
from ..base import JSONValue, Tool, ToolDefinition
from ..context import ToolCapabilityFacts, ToolExecutionContext


class RememberTool(Tool):
    name = "remember"

    def available(self, facts: ToolCapabilityFacts) -> bool:
        return facts.memory

    def definition(self, facts: ToolCapabilityFacts) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "Submit one durable preference, fact, or decision for future sessions. "
                "When a user correction or verified evidence supersedes stored "
                "memory, proactively submit the correction this turn. "
                "Skip one-off exceptions, guesses, secrets, and temporary task "
                "state. Candidates are reconciled after a successful turn."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["preference", "fact", "decision"],
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["global", "workspace"],
                        "description": (
                            "Use global for information that applies across workspaces "
                            "and workspace for this project only. Submit corrections "
                            "in the original entry's scope."
                        ),
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "One concise, self-contained statement. For a correction, "
                            "name the subject and state what now applies. If the "
                            "old claim is obsolete with no replacement, say so explicitly."
                        ),
                    },
                },
                "required": ["kind", "scope", "content"],
                "additionalProperties": False,
            },
        )

    def execute(
        self,
        arguments: dict[str, JSONValue],
        context: ToolExecutionContext,
    ) -> JSONValue:
        if context.services.memory is None:
            raise RuntimeError("memory manager is unavailable")
        unknown = set(arguments) - {"kind", "scope", "content"}
        if unknown:
            raise ValueError(
                f"unknown remember argument(s): {', '.join(sorted(unknown))}"
            )
        kind = arguments.get("kind")
        scope = arguments.get("scope")
        content = arguments.get("content")
        if kind not in {"preference", "fact", "decision"}:
            raise ValueError("kind must be preference, fact, or decision")
        if scope not in {"global", "workspace"}:
            raise ValueError("scope must be global or workspace")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-empty string")
        context.services.memory.remember(
            MemoryCandidate(kind=kind, scope=scope, content=content.strip())
        )
        return {"accepted": True, "scope": scope, "kind": kind}
