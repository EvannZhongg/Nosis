from dataclasses import replace
from typing import Callable
from threading import Lock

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
                "Returns one job handle for the group immediately. Questions are shown one at a time; each answer is delivered independently. "
                "Continue independent work, or use job_control with action=wait when further "
                "work depends on the answer."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "questions": {
                        "type": "array",
                        "minItems": 1,
                        "description": "Questions to present in order, each answered or cancelled independently. Give every question a unique id.",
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
            outcomes: dict[str, dict[str, JSONValue]] = {}
            question_by_id = {question["id"]: question for question in questions}
            outcome_lock = Lock()

            def record(answer: dict[str, JSONValue]) -> None:
                question_id = answer["question_id"]
                with outcome_lock:
                    if question_id in outcomes:
                        return
                    output = {
                        "questions": [question_by_id[question_id]],
                        "answers": [answer],
                    }
                    if not job.publish_result(question_id, output):
                        return
                    outcomes[question_id] = answer
                    summary = {
                        "answered": sum(
                            not outcome.get("cancelled", False)
                            for outcome in outcomes.values()
                        ),
                        "cancelled": sum(
                            bool(outcome.get("cancelled"))
                            for outcome in outcomes.values()
                        ),
                        "total": len(questions),
                    }
                    job.report_progress(summary)
                    if len(outcomes) == len(questions):
                        complete(
                            JobResult(
                                output={
                                    "questions": questions,
                                    "answers": [outcomes[q["id"]] for q in questions],
                                },
                                result_summary=summary,
                            )
                        )

            context.ask_user(
                questions,
                context=replace(
                    context,
                    job_id=job.job_id,
                    origin_turn_id=job.origin_turn_id,
                    cancellation=job.cancellation,
                    allow_interaction=context.interactive,
                ),
                on_answer=lambda answers: record(answers[0]),
                on_cancel=lambda question_id: record(
                    {"question_id": question_id, "cancelled": True}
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
