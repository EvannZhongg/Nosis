"""Tool for delegating a task to a sub-agent role."""

from ..base import JSONValue, Tool, ToolDefinition
from ..context import ToolCapabilityFacts, ToolExecutionContext


class SubagentTool(Tool):
    """Delegate a task to one of the Runtime's sub-agent roles.

    A single entry point for every role: the role list is part of the
    schema, so new roles arrive as configuration instead of as new tools.
    """

    name = "subagent"
    # Independent child sessions share no state, so a batch of
    # delegations runs in parallel.
    concurrent = True

    def available(self, facts: ToolCapabilityFacts) -> bool:
        return bool(facts.roles)

    def definition(self, facts: ToolCapabilityFacts) -> ToolDefinition:
        described = "; ".join(
            f"{name}: {description}" for name, description in facts.roles
        )
        properties: dict[str, JSONValue] = {
            "role": {
                "type": "string",
                "enum": [name for name, _ in facts.roles],
                "description": "Which sub-agent role to run.",
            },
            "task": {
                "type": "string",
                "description": (
                    "Self-contained description of the task; the "
                    "sub-agent does not see this conversation."
                ),
            },
        }
        if facts.jobs:
            properties["background"] = {
                "type": "boolean",
                "description": (
                    "Run in the background and return a job handle immediately. "
                    "Results arrive automatically. Use job_control to inspect or cancel."
                ),
                "default": False,
            }
        return ToolDefinition(
            name=self.name,
            description=(
                "Delegate a task to an independent sub-agent role. Returns "
                f"only the sub-agent's final report. Roles — {described}"
            ),
            parameters={
                "type": "object",
                "properties": properties,
                "required": ["role", "task"],
                "additionalProperties": False,
            },
        )

    def execute(
        self,
        arguments: dict[str, JSONValue],
        context: ToolExecutionContext,
    ) -> JSONValue:
        role = arguments.get("role")
        task = arguments.get("task")
        background = arguments.get("background", False)
        if not isinstance(role, str) or not role.strip():
            raise ValueError("subagent requires a non-empty string 'role'")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("subagent requires a non-empty string 'task'")
        if not isinstance(background, bool):
            raise ValueError("subagent requires 'background' to be a boolean")
        if not set(arguments) <= {"role", "task", "background"}:
            raise ValueError("subagent accepts only 'role', 'task' and 'background'")
        subagents = context.services.subagents
        if subagents is None:
            raise ValueError("this runtime has no sub-agent roles")
        from ...subagent import _latest_attachments

        attachments = _latest_attachments(context.services.session)
        if background:
            jobs = context.services.jobs
            turn_id = context.services.session.current_turn_id
            if jobs is None or turn_id is None:
                raise ValueError("background subagent requires an active JobManager turn")
            handle = jobs.submit(
                "subagent",
                turn_id,
                lambda job: subagents.run(
                    role.strip(), task.strip(),
                    context.for_job(job),
                    on_progress=job.report_progress, attachments=attachments,
                ),
                details={"role": role.strip(), "task": task.strip()},
            )
            return handle.to_dict()
        return subagents.run(
            role.strip(), task.strip(), context, attachments=attachments,
        )
