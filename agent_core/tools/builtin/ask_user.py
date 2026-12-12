from dataclasses import replace
from typing import Callable

from ...user_questions import validate_questions

from ..base import JSONValue, Tool, ToolDefinition
from ..context import ToolExecutionContext


class AskUserTool(Tool):
    name = "ask_user"

    def available(self, context: ToolExecutionContext) -> bool:
        return (
            context.interactive
            and context.ask_user is not None
            and context.jobs is not None
        )

    def definition(self, context: ToolExecutionContext) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "Ask the user one or more questions, each with single or multiple choice, when their input is "
                "needed to continue. Use this instead of guessing a preference. "
                "Returns a job handle immediately while the user answers. "
                "Continue independent work, or use job_control with action=wait when further "
                "work depends on the answer."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "questions": {
                        "type": "array",
                        "minItems": 1,
                        "description": "Related questions to answer together. Give every question a unique id.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "question": {"type": "string"},
                                "multiple": {
                                    "type": "boolean",
                                    "default": False,
                                    "description": "Allow selecting multiple options for this question.",
                                },
                                "allow_free_text": {
                                    "type": "boolean",
                                    "default": False,
                                    "description": "Allow a text answer or additional text alongside selected options.",
                                },
                                "options": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string"},
                                            "label": {"type": "string"},
                                            "description": {"type": "string"},
                                            "recommended": {"type": "boolean"},
                                        },
                                        "required": ["id", "label"],
                                        "additionalProperties": False,
                                    },
                                },
                            },
                            "required": ["id", "question", "options"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["questions"],
                "additionalProperties": False,
            },
        )

    def execute(
        self,
        arguments: dict[str, JSONValue],
        context: ToolExecutionContext,
    ) -> JSONValue:
        from ...jobs import JobContext, JobResult

        unknown_arguments = set(arguments) - {"questions"}
        if unknown_arguments:
            raise ValueError(
                f"unknown argument(s): {', '.join(sorted(unknown_arguments))}"
            )
        questions = validate_questions(arguments.get("questions"))
        if not self.available(context):
            raise RuntimeError("user interaction is unavailable")
        jobs = context.jobs
        turn_id = context.session.current_turn_id
        if turn_id is None:
            raise ValueError("ask_user requires an active JobManager turn")

        def start(job: JobContext, complete: Callable[[JobResult], None]) -> None:
            context.ask_user(
                questions,
                context=replace(
                    context,
                    job_id=job.job_id,
                    origin_turn_id=job.origin_turn_id,
                    cancellation=job.cancellation,
                    allow_interaction=context.interactive,
                ),
                on_answer=lambda answer: complete(
                    JobResult(
                        output={"questions": questions, "answers": answer},
                        result_summary={"answered": True},
                    )
                ),
            )

        return jobs.submit_external(
            "ask_user",
            turn_id,
            start,
            details={
                "question": "\n".join(question["question"] for question in questions)
            },
        ).to_dict()
