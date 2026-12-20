"""Inspect and cancel background work belonging to the Session."""

from ..base import JSONValue, Tool, ToolDefinition
from ..context import ToolCapabilityFacts, ToolExecutionContext


class JobControlTool(Tool):
    name = "job_control"

    def available(self, facts: ToolCapabilityFacts) -> bool:
        return facts.jobs

    def definition(self, facts: ToolCapabilityFacts) -> ToolDefinition:
        from ...jobs import MAX_GET_TIMEOUT_MS

        return ToolDefinition(
            name=self.name,
            description=(
                "Inspect or cancel background shell, subagent and ask_user jobs. "
                "Use a job_id from a background call or the list of active jobs. "
                "get returns status, progress, errors and a result summary, not full output. "
                "Results arrive automatically; no polling needed. "
                "cancel requests cancellation; running work may still be stopping. "
                "For ask_user, cancel withdraws every remaining question in the group. "
                "For shell jobs, completed does not imply success: "
                "check result_summary.exit_code and timed_out."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["get", "cancel"]},
                    "job_id": {
                        "type": "string",
                        "description": "The job to inspect or cancel.",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": MAX_GET_TIMEOUT_MS,
                        "default": 0,
                        "description": "get only. Max wait for a result or user input. Does not cancel the job.",
                    },
                },
                "required": ["action", "job_id"],
                "additionalProperties": False,
            },
        )

    def execute(
        self, arguments: dict[str, JSONValue], context: ToolExecutionContext,
    ) -> JSONValue:
        jobs = context.services.jobs
        if jobs is None:
            raise RuntimeError("job manager is unavailable")
        if not set(arguments) <= {"action", "job_id", "timeout_ms"}:
            raise ValueError("job_control accepts only 'action', 'job_id' and 'timeout_ms'")
        action = arguments.get("action")
        if action not in ("get", "cancel"):
            raise ValueError("job_control action must be get or cancel")
        job_id = arguments.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("job_control requires a non-empty 'job_id'")
        if action == "get":
            snapshot = jobs.get(
                job_id, timeout_ms=arguments.get("timeout_ms", 0), cancellation=context.invocation.cancellation,
            )
        else:
            if "timeout_ms" in arguments:
                raise ValueError("'timeout_ms' is only valid for get")
            snapshot = jobs.cancel(job_id)
        return {"job": snapshot.to_dict()}
