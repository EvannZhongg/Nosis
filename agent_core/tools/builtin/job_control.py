"""Inspect, wait for and cancel background work belonging to the Session."""

from ..base import JSONValue, Tool, ToolDefinition
from ..context import ToolExecutionContext


class JobControlTool(Tool):
    name = "job_control"

    def available(self, context: ToolExecutionContext) -> bool:
        return context.jobs is not None

    def definition(self, context: ToolExecutionContext) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "Inspect, wait for, or cancel background shell, subagent and ask_user jobs. "
                "Use a job_id from a background call or [Active Jobs]. "
                "get returns status, progress, errors and a result summary, not full output. "
                "wait blocks until a result update is available or the job ends; use it when the result is needed "
                "before continuing, rather than polling get. cancel requests cancellation; "
                "running work may still be stopping. For ask_user, wait returns after one question is answered or cancelled, "
                "and cancel withdraws every remaining question in that group. Ending or cancelling a turn leaves "
                "background jobs running; finished results are delivered automatically. "
                "For shell jobs, completed does not imply success: "
                "check result_summary.exit_code and timed_out."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["get", "wait", "cancel"]},
                    "job_id": {
                        "type": "string",
                        "description": "The job to inspect, wait for or cancel.",
                    },
                },
                "required": ["action", "job_id"],
                "additionalProperties": False,
            },
        )

    def execute(
        self, arguments: dict[str, JSONValue], context: ToolExecutionContext,
    ) -> JSONValue:
        jobs = context.jobs
        if jobs is None:
            raise RuntimeError("job manager is unavailable")
        if not set(arguments) <= {"action", "job_id"}:
            raise ValueError("job_control accepts only 'action' and 'job_id'")
        action = arguments.get("action")
        if action not in ("get", "wait", "cancel"):
            raise ValueError("job_control action must be get, wait or cancel")
        job_id = arguments.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("job_control requires a non-empty 'job_id'")
        if action == "wait":
            snapshot = jobs.wait(job_id, context.cancellation)
        else:
            snapshot = jobs.get(job_id) if action == "get" else jobs.cancel(job_id)
        return {"job": snapshot.to_dict()}
