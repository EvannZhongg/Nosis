"""Runtime session state and append-only journal semantics."""
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Literal, get_args
from threading import RLock
from uuid import uuid4

from .content import AttachmentPart, Content, FilePart, ImagePart, TextPart, content_parts
from .errors import (
    RuntimeErrorInfo,
    runtime_error_from_dict,
)
from .permissions import PermissionPreset
from .plan import PlanSnapshot, plan_snapshot_from_dict, plan_snapshot_to_dict
from .tools import ToolCall
from .usage import CacheUsage, InputTokenAnchor, usage_to_dict
from .tools.base import JSONValue
from .time_utils import format_utc as _format_utc, parse_utc as _parse_utc

if TYPE_CHECKING:
    from .llm import AuxiliaryModelCall, LLMResponse

MessageRole = Literal["system", "user", "assistant", "tool"]
MessageOrigin = Literal[
    "conversation",
    "automation",
    "tool_media",
    "tool_delivery",
    "job_result",
    "user_interaction",
    "hook_feedback",
]
UserAnchorSource = Literal[
    "user_input",
    "steering",
    "question_response",
    "approval_response",
]
TurnSource = Literal["user", "automation", "job_result", "delegation"]
TurnStatus = Literal[
    "running", "completed", "cancelled", "interrupted", "unknown", "failed"
]
ToolExecutionStatus = Literal[
    "started", "completed", "failed", "cancelled", "unknown"
]
JobExecutionStatus = Literal[
    "submitted", "running", "completed", "failed", "cancelled", "interrupted"
]

# Missing edges are illegal. None denotes an identity not yet in this Session.
TURN_TRANSITIONS: dict[TurnStatus | None, dict[str, TurnStatus]] = {
    None: {"turn_started": "running"},
    "running": {
        "turn_completed": "completed",
        "turn_failed": "failed",
        "turn_cancelled": "cancelled",
        "turn_interrupted": "interrupted",
        "turn_recovered": "unknown",
    },
}
JOB_TRANSITIONS: dict[JobExecutionStatus | None, dict[str, JobExecutionStatus]] = {
    None: {"job_submitted": "submitted"},
    "submitted": {
        "job_started": "running",
        "job_failed": "failed",
        "job_cancelled": "cancelled",
        "job_interrupted": "interrupted",
    },
    "running": {
        "job_result_available": "running",
        "job_completed": "completed",
        "job_failed": "failed",
        "job_cancelled": "cancelled",
        "job_interrupted": "interrupted",
    },
}


@dataclass(frozen=True)
class Message:
    role: MessageRole
    content: Content
    timestamp_utc: datetime | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    reasoning: str | None = None
    origin: MessageOrigin = "conversation"
    provider_data: dict[str, object] = field(default_factory=dict)

    @property
    def parts(self):
        return content_parts(self.content)

    @property
    def is_tool_media(self) -> bool:
        return self.origin == "tool_media"

    @property
    def is_user_authored(self) -> bool:
        return self.role == "user" and self.origin in {
            "conversation",
            "user_interaction",
        }


@dataclass(frozen=True)
class JournalEvent:
    seq: int
    event_id: str
    event_type: str
    turn_id: str | None
    timestamp_utc: datetime
    tool_call_id: str | None = None
    payload: dict[str, object] = field(default_factory=dict)
    # Derived from message order, never serialized into the Journal.
    item_index: int | None = None


@dataclass
class Turn:
    turn_id: str
    status: TurnStatus
    source: TurnSource = "user"
    interactive: bool = True
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: RuntimeErrorInfo | None = None


@dataclass
class ToolExecution:
    tool_call_id: str
    turn_id: str | None
    name: str
    arguments: dict[str, object] | str
    status: ToolExecutionStatus
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None


@dataclass
class JobExecution:
    job_id: str
    origin_turn_id: str
    kind: str
    status: JobExecutionStatus
    submitted_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    details: dict[str, str] = field(default_factory=dict)
    elapsed_seconds: float | None = 0.0
    progress: dict[str, JSONValue] | None = None
    result_summary: dict[str, JSONValue] | None = None
    result_content: str | None = None
    delivered_turn_id: str | None = None
    pending_results: dict[str, JSONValue] = field(default_factory=dict)
    delivered_result_ids: set[str] = field(default_factory=set)

    @property
    def active(self) -> bool:
        return self.status in JOB_TRANSITIONS

    def has_result(self, result_id: str) -> bool:
        return result_id in self.pending_results or result_id in self.delivered_result_ids

    @property
    def delivered(self) -> bool:
        return (
            self.delivered_turn_id is not None
            and not self.active
            and not self.pending_results
            and self.result_content is None
        )


def _job_result_message(job: JobExecution, result_id: str | None = None) -> str:
    if result_id is None:
        result = job.result_content
    elif job.kind == "ask_user":
        output = job.pending_results[result_id]
        (question,) = output["questions"]
        (answer,) = output["answers"]
        parts = [f"Question [{answer['question_id']}]: {question['question']}"]
        if answer.get("cancelled"):
            parts.append("User cancelled this question.")
        if "options" in answer:
            selected = ", ".join(
                f"{option['id']} ({option['label']})" for option in answer["options"]
            )
            parts.append(f"User selected: {selected}")
        if "text" in answer:
            parts.append(f"User answer: {answer['text']}")
        result = "\n".join(parts)
    else:
        result = json.dumps(job.pending_results[result_id], ensure_ascii=False)
    return (
        "[Background job result]\n"
        f"job_id: {job.job_id}\n"
        f"origin_turn_id: {job.origin_turn_id}\n"
        f"kind: {job.kind}\n"
        f"status: {job.status}\n"
        f"result: {result}"
    )


@dataclass(frozen=True)
class UserAnchor:
    turn_id: str
    content: Content
    timestamp_utc: datetime
    source: UserAnchorSource
    item_index: int


JournalSink = Callable[[tuple[JournalEvent, ...]], None]


@dataclass
class Session:
    session_id: str = field(default_factory=lambda: str(uuid4()))
    items: list[Message] = field(default_factory=list)
    workspace: str | None = None
    archived_summary: str | None = None
    archived_item_cursor: int = 0
    compression_count: int = 0
    permission_preset: PermissionPreset = PermissionPreset.ASK_FOR_APPROVAL
    plan: PlanSnapshot | None = None
    cache_usage: CacheUsage | None = field(default=None, init=False)
    input_token_anchor: InputTokenAnchor | None = field(default=None, init=False)
    journal: list[JournalEvent] = field(default_factory=list, repr=False)
    turns: dict[str, Turn] = field(default_factory=dict, repr=False)
    tool_executions: dict[str, ToolExecution] = field(default_factory=dict, repr=False)
    jobs: dict[str, JobExecution] = field(default_factory=dict, repr=False)
    user_anchors: list[UserAnchor] = field(
        default_factory=list,
        repr=False,
        compare=False,
    )
    _sink: JournalSink | None = field(default=None, repr=False, compare=False)
    _current_turn_id: str | None = field(default=None, repr=False, compare=False)
    _journal_lock: RLock = field(default_factory=RLock, repr=False, compare=False)

    def attach_journal_sink(self, sink: JournalSink | None) -> None:
        self._sink = sink

    def apply_event(self, event: JournalEvent) -> None:
        """Replay one durable event through the same checks as a live append."""
        self._validate_event(event)
        self._project(event)

    def _validate_event(self, event: JournalEvent) -> None:
        name, payload, turn_id = event.event_type, event.payload, event.turn_id
        if name.startswith("turn_"):
            if not turn_id:
                raise ValueError(f"missing Turn ID for {name}")
            turn = self.turns.get(turn_id)
            state = turn.status if turn else None
            target = TURN_TRANSITIONS.get(state, {}).get(name)
            if target is None or payload.get("status") != target:
                raise ValueError(
                    f"illegal Turn transition {turn_id}: {state} -> {name} ({payload.get('status')})"
                )
            if name == "turn_started":
                if self._current_turn_id is not None:
                    raise ValueError(f"Turn {self._current_turn_id} is still running")
                if payload["source"] not in get_args(TurnSource) or not isinstance(payload["interactive"], bool):
                    raise ValueError(f"invalid Turn source or interactivity: {turn_id}")
        elif name.startswith("job_"):
            job_id = payload.get("job_id")
            if not isinstance(job_id, str) or not job_id or turn_id not in self.turns:
                raise ValueError(f"invalid Job identity or origin: {job_id}, {turn_id}")
            job = self.jobs.get(job_id)
            state = job.status if job else None
            target = JOB_TRANSITIONS.get(state, {}).get(name)
            incremental = name == "job_result_available"
            status = state if incremental else payload.get("status")
            if target is None or status != target:
                raise ValueError(f"illegal Job transition {job_id}: {state} -> {name} ({status})")
            if job is not None:
                if job.origin_turn_id != turn_id or (not incremental and payload.get("kind") != job.kind):
                    raise ValueError(f"Job identity changed: {job_id}")
                if incremental and job.has_result(payload["result_id"]):
                    raise ValueError(f"duplicate Job result: {job_id}/{payload['result_id']}")
                if name == "job_completed" and job.kind == "ask_user" and "result_content" in payload:
                    raise ValueError("ask_user results must be published per question")
        elif name == "message_appended" and ("job_ids" in payload or "job_result_ids" in payload):
            if not turn_id or turn_id != self._current_turn_id:
                raise ValueError("Job delivery requires a running Turn")
            ids = payload.get("job_ids", ())
            updates = [(r["job_id"], r["result_id"]) for r in payload.get("job_result_ids", ())]
            if len(ids) != len(set(ids)) or len(updates) != len(set(updates)):
                raise ValueError("duplicate Job delivery")
            for job_id in ids:
                if job_id not in self.jobs or self.jobs[job_id].result_content is None:
                    raise ValueError(f"no pending Job result: {job_id}")
            for job_id, result_id in updates:
                if job_id not in self.jobs or result_id not in self.jobs[job_id].pending_results:
                    raise ValueError(f"no pending Job result: {job_id}/{result_id}")

    def _project(self, event: JournalEvent) -> None:
        payload = event.payload
        if event.event_type == "message_appended" and isinstance(
            payload.get("message"), dict
        ):
            message = message_from_dict(payload["message"])
            item_index = len(self.items)
            self.items.append(message)
            for job_id in payload.get("job_ids", ()):
                self.jobs[job_id].delivered_turn_id = event.turn_id
                self.jobs[job_id].result_content = None
            for result in payload.get("job_result_ids", ()):
                job = self.jobs[result["job_id"]]
                job.pending_results.pop(result["result_id"])
                job.delivered_result_ids.add(result["result_id"])
                job.delivered_turn_id = event.turn_id
            if event.turn_id is not None and message.is_user_authored:
                source = payload.get("user_source", "user_input")
                if source not in get_args(UserAnchorSource):
                    raise ValueError(f"invalid user anchor source: {source}")
                self.user_anchors.append(
                    UserAnchor(
                        turn_id=event.turn_id,
                        content=message.content,
                        timestamp_utc=message.timestamp_utc or event.timestamp_utc,
                        source=source,
                        item_index=item_index,
                    )
                )
        elif event.event_type in {"model_completed", "compression_completed"}:
            if event.event_type == "model_completed":
                anchor = payload.get("input_token_anchor")
                self.input_token_anchor = InputTokenAnchor(**anchor) if anchor is not None else None
            usage = payload["usage"]
            if usage is not None:
                input_tokens = usage["input_tokens"]
                cache_read_tokens = usage["cache_read_tokens"]
                if input_tokens is not None and cache_read_tokens is not None:
                    previous = self.cache_usage or CacheUsage(0, 0)
                    self.cache_usage = CacheUsage(
                        previous.input_tokens + input_tokens,
                        previous.cache_read_tokens + cache_read_tokens,
                    )
        elif event.event_type == "turn_started":
            self._current_turn_id = event.turn_id
            self.turns[event.turn_id] = Turn(
                event.turn_id,
                payload["status"],
                source=payload["source"],
                interactive=payload["interactive"],
                started_at=event.timestamp_utc,
            )
        elif event.event_type.startswith("turn_"):
            self._current_turn_id = None
            turn = self.turns[event.turn_id]
            turn.status = payload["status"]
            turn.finished_at = event.timestamp_utc
            turn.error = (
                runtime_error_from_dict(payload["error"])
                if "error" in payload
                else None
            )
        elif event.event_type == "tool_started" and event.tool_call_id:
            arguments = payload["arguments"]
            self.tool_executions[event.tool_call_id] = ToolExecution(
                tool_call_id=event.tool_call_id,
                turn_id=event.turn_id,
                name=str(payload.get("name", "")),
                arguments=dict(arguments) if isinstance(arguments, dict) else arguments,
                status="started",
                started_at=event.timestamp_utc,
            )
        elif event.event_type in (
            "tool_completed",
            "tool_failed",
            "tool_cancelled",
            "tool_unknown",
        ) and event.tool_call_id:
            execution = self.tool_executions.get(event.tool_call_id)
            if execution is None:
                execution = ToolExecution(
                    event.tool_call_id,
                    event.turn_id,
                    str(payload.get("name", "")),
                    {},
                    "unknown",
                )
                self.tool_executions[event.tool_call_id] = execution
            execution.status = payload.get("status", "unknown")
            execution.completed_at = event.timestamp_utc
            execution.error = (
                payload.get("error")
                if isinstance(payload.get("error"), str)
                else None
            )
        elif event.event_type == "tool_recovered" and event.tool_call_id:
            execution = self.tool_executions.get(event.tool_call_id)
            if execution is not None:
                execution.status = "unknown"
                execution.completed_at = event.timestamp_utc
        elif event.event_type == "job_submitted":
            job_id = payload["job_id"]
            self.jobs[job_id] = JobExecution(
                job_id=job_id,
                origin_turn_id=event.turn_id,
                kind=payload["kind"],
                status=payload["status"],
                submitted_at=event.timestamp_utc,
                details=dict(payload["details"]),
            )
        elif event.event_type == "job_result_available":
            self.jobs[payload["job_id"]].pending_results[payload["result_id"]] = payload["output"]
        elif event.event_type == "job_started":
            job = self.jobs[payload["job_id"]]
            job.status = payload["status"]
            job.started_at = event.timestamp_utc
        elif event.event_type.startswith("job_"):
            job = self.jobs[payload["job_id"]]
            job.status = payload["status"]
            job.completed_at = event.timestamp_utc
            job.elapsed_seconds = payload["elapsed_seconds"]
            job.result_summary = payload["result_summary"]
            job.result_content = payload.get("result_content")
            job.progress = payload["progress"]
            job.error = payload.get("error")
        elif event.event_type == "context_archived":
            self.input_token_anchor = None
            self.archived_summary = (
                payload.get("summary")
                if isinstance(payload.get("summary"), str)
                else None
            )
            self.archived_item_cursor = int(payload["item_cursor"])
            self.compression_count += 1
        elif event.event_type == "permission_preset_changed":
            self.permission_preset = PermissionPreset(str(payload["preset"]))
        elif event.event_type == "plan_updated" and isinstance(
            payload.get("plan"), dict
        ):
            self.plan = plan_snapshot_from_dict(payload["plan"])

    def recover(self) -> tuple[JournalEvent, ...]:
        with self._journal_lock:
            recovered: list[JournalEvent] = []
            next_seq = self.journal[-1].seq + 1 if self.journal else 1
            if self._current_turn_id is not None:
                recovered.append(JournalEvent(
                    seq=next_seq,
                    event_id=str(uuid4()),
                    event_type="turn_recovered",
                    turn_id=self._current_turn_id,
                    timestamp_utc=datetime.now(timezone.utc),
                    payload={"status": "unknown", "item_cursor": len(self.items)},
                ))
            for execution in self.tool_executions.values():
                if execution.status == "started":
                    recovered.append(
                        JournalEvent(
                            seq=next_seq + len(recovered),
                            event_id=str(uuid4()),
                            event_type="tool_recovered",
                            turn_id=execution.turn_id,
                            timestamp_utc=datetime.now(timezone.utc),
                            tool_call_id=execution.tool_call_id,
                            payload={"status": "unknown"},
                        )
                    )
            for job in self.jobs.values():
                if job.active:
                    recovered.append(
                        JournalEvent(
                            seq=next_seq + len(recovered),
                            event_id=str(uuid4()),
                            event_type="job_interrupted",
                            turn_id=job.origin_turn_id,
                            timestamp_utc=datetime.now(timezone.utc),
                            payload={
                                "job_id": job.job_id,
                                "kind": job.kind,
                                "status": "interrupted",
                                # A crash has no reliable finish time. Do not count
                                # process downtime as execution time.
                                "elapsed_seconds": None if job.started_at is not None else 0.0,
                                "result_summary": None,
                                "progress": None,
                                "result_content": '{"ok": false, "error": {"type": "interrupted"}}',
                            },
                        )
                    )
            if recovered:
                self._commit(tuple(recovered))
            return tuple(recovered)

    def begin_turn(
        self, turn_id: str | None = None, *, source: TurnSource = "user", interactive: bool = True,
    ) -> str:
        # Client turn ids are correlation hints, not durable identities.  A
        # restarted frontend may reuse an old id, so never overwrite the
        # existing turn state during recovery.
        if turn_id is None or turn_id in self.turns:
            turn_id = str(uuid4())
        self._event("turn_started", turn_id, {
            "status": "running", "source": source, "interactive": interactive,
        })
        return turn_id

    @property
    def current_turn_id(self) -> str | None:
        return self._current_turn_id

    def record_user_interaction(
        self,
        content: str,
        source: UserAnchorSource,
    ) -> None:
        if self._current_turn_id is None:
            return
        self.add_item(
            "user",
            content,
            origin="user_interaction",
            user_source=source,
        )

    def finish_turn(
        self,
        status: TurnStatus,
        turn_id: str | None = None,
        *,
        error: RuntimeErrorInfo | None = None,
    ) -> None:
        turn_id = turn_id or self._current_turn_id
        if turn_id is None:
            raise ValueError("no running Turn to finish")
        payload: dict[str, object] = {"status": status, "item_cursor": len(self.items)}
        if error is not None:
            payload["error"] = {
                "type": error.type,
                "message": error.message,
                "details": dict(error.details),
            }
        self._event(f"turn_{status}", turn_id, payload)

    def tool_started(self, call: ToolCall, turn_id: str | None = None) -> None:
        turn_id = turn_id or self._current_turn_id
        arguments = call.arguments
        self._event(
            "tool_started",
            turn_id,
            {"name": call.name,
             "arguments": dict(arguments) if isinstance(arguments, dict) else arguments},
            call.id,
        )

    def model_completed(
        self,
        model_call_index: int,
        *,
        response: "LLMResponse",
        attempt: int = 1,
        response_error: str | None = None,
        input_token_anchor: InputTokenAnchor | None = None,
    ) -> None:
        self._event(
            "model_completed",
            self._current_turn_id,
            {
                "model_call_index": model_call_index,
                "has_tool_calls": bool(response.tool_calls),
                "usage": usage_to_dict(response.usage),
                "finish_reason": response.finish_reason,
                "attempt": attempt,
                "response_error": response_error,
                "content_length": response.content_length,
                "reasoning_length": response.reasoning_length,
                "input_token_anchor": asdict(input_token_anchor) if input_token_anchor is not None else None,
            },
        )

    def auxiliary_model_completed(
        self, call: "AuxiliaryModelCall", *, model: str | None,
        turn_id: str | None = None,
    ) -> None:
        self._event(
            f"{call.task}_completed",
            turn_id if turn_id is not None else self._current_turn_id,
            {
                "model": model,
                "scope": call.scope,
                "attempt": call.attempt,
                "status": call.status,
                "started_at_utc": _format_utc(call.started_at_utc),
                "duration_ms": call.duration_ms,
                "usage": usage_to_dict(call.usage),
                "error": call.error,
            },
        )

    def tool_finished(
        self,
        call: ToolCall,
        status: ToolExecutionStatus,
        *,
        error: str | None = None,
        turn_id: str | None = None,
    ) -> None:
        turn_id = turn_id or self._current_turn_id
        payload: dict[str, object] = {"status": status, "name": call.name}
        if error is not None:
            payload["error"] = error
        self._event(f"tool_{status}", turn_id, payload, call.id)

    def job_submitted(
        self, job_id: str, kind: str, turn_id: str, *, details: dict[str, str],
    ) -> None:
        self._event(
            "job_submitted",
            turn_id,
            {"job_id": job_id, "kind": kind, "status": "submitted", "details": dict(details)},
        )

    def job_started(self, job_id: str, kind: str, turn_id: str) -> None:
        self._event(
            "job_started",
            turn_id,
            {"job_id": job_id, "kind": kind, "status": "running"},
        )

    def job_result_available(
        self, job_id: str, result_id: str, output: JSONValue, turn_id: str
    ) -> bool:
        with self._journal_lock:
            job = self.jobs.get(job_id)
            if job and job.has_result(result_id):
                return False
            self._event(
                "job_result_available",
                turn_id,
                {"job_id": job_id, "result_id": result_id, "output": output},
            )
            return True

    def job_finished(
        self,
        job_id: str,
        kind: str,
        status: Literal["completed", "failed", "cancelled"],
        *,
        turn_id: str,
        elapsed_seconds: float,
        result_summary: dict[str, JSONValue] | None,
        progress: dict[str, JSONValue] | None,
        result_content: str | None,
        error: str | None = None,
    ) -> None:
        payload: dict[str, object] = {
            "job_id": job_id,
            "kind": kind,
            "status": status,
            "elapsed_seconds": elapsed_seconds,
            "result_summary": result_summary,
            "progress": progress,
        }
        if result_content is not None:
            payload["result_content"] = result_content
        if error is not None:
            payload["error"] = error
        self._event(f"job_{status}", turn_id, payload)

    def pending_job_results(self) -> tuple[JobExecution, ...]:
        with self._journal_lock:
            return tuple(
                job for job in self.jobs.values()
                if job.result_content is not None or job.pending_results
            )

    def deliver_job_results(self, timestamp_utc: datetime) -> bool:
        """Commit delivery and its provider-visible message in one journal event."""
        with self._journal_lock:
            if self._current_turn_id is None:
                return False
            pending = self.pending_job_results()
            ready = [job for job in pending if job.result_content is not None]
            updates = [
                (job, result_id)
                for job in pending
                for result_id in job.pending_results
            ]
            if ready:
                self.add_item(
                    "user", "\n\n".join(_job_result_message(job) for job in ready),
                    timestamp_utc=timestamp_utc, origin="job_result",
                    job_ids=tuple(job.job_id for job in ready),
                )
            for job, result_id in updates:
                self.add_item(
                    "user",
                    _job_result_message(job, result_id),
                    timestamp_utc=timestamp_utc,
                    origin=(
                        "user_interaction" if job.kind == "ask_user" else "job_result"
                    ),
                    user_source=(
                        "question_response" if job.kind == "ask_user" else "user_input"
                    ),
                    job_result_ids=((job.job_id, result_id),),
                )
            return bool(ready or updates)

    def set_archived_summary(
        self, summary: str, item_cursor: int
    ) -> None:
        item_cursor = max(0, min(item_cursor, len(self.items)))
        self._event(
            "context_archived",
            self._current_turn_id,
            {"summary": summary, "item_cursor": item_cursor},
        )

    def set_permission_preset(self, preset: PermissionPreset) -> None:
        if preset is self.permission_preset:
            return
        self._event(
            "permission_preset_changed",
            self._current_turn_id,
            {"preset": preset.value},
        )

    def set_plan(self, snapshot: PlanSnapshot) -> None:
        self._event(
            "plan_updated",
            None,
            {"plan": plan_snapshot_to_dict(snapshot)},
        )

    def add_item(
        self,
        role: MessageRole,
        content: Content,
        timestamp_utc: datetime | None = None,
        tool_calls: tuple[ToolCall, ...] = (),
        tool_call_id: str | None = None,
        reasoning: str | None = None,
        attachments: tuple[AttachmentPart, ...] = (),
        origin: MessageOrigin = "conversation",
        user_source: UserAnchorSource = "user_input",
        provider_data: dict[str, object] | None = None,
        job_ids: tuple[str, ...] = (),
        job_result_ids: tuple[tuple[str, str], ...] = (),
    ) -> None:
        if attachments:
            parts = list(content_parts(content))
            parts.extend(attachments)
            content = tuple(parts)
        message = Message(
            role,
            content,
            timestamp_utc,
            tool_calls,
            tool_call_id,
            reasoning,
            origin,
            provider_data or {},
        )
        self._event(
            "message_appended",
            self._current_turn_id,
            {
                "message": message_to_dict(message),
                **({"job_ids": list(job_ids)} if job_ids else {}),
                **(
                    {
                        "job_result_ids": [
                            {"job_id": job_id, "result_id": result_id}
                            for job_id, result_id in job_result_ids
                        ]
                    }
                    if job_result_ids
                    else {}
                ),
                **({"user_source": user_source} if user_source != "user_input" else {}),
            },
            tool_call_id,
        )

    def record_hook(
        self, status: str, payload: dict[str, object], tool_call_id: str | None = None,
    ) -> None:
        self._event(f"hook_{status}", self._current_turn_id, payload, tool_call_id)

    def _event(
        self,
        event_type: str,
        turn_id: str | None,
        payload: dict[str, object],
        tool_call_id: str | None = None,
    ) -> JournalEvent:
        with self._journal_lock:
            event = JournalEvent(
                seq=(self.journal[-1].seq + 1 if self.journal else 1),
                event_id=str(uuid4()),
                event_type=event_type,
                turn_id=turn_id,
                timestamp_utc=datetime.now(timezone.utc),
                tool_call_id=tool_call_id,
                payload=payload,
                item_index=len(self.items) if event_type == "message_appended" else None,
            )
            self._commit((event,))
        return event

    def _commit(self, events: tuple[JournalEvent, ...]) -> None:
        # Recovery batches contain one independent transition per identity.
        for event in events:
            self._validate_event(event)
        if self._sink is not None:
            self._sink(events)
        self.journal.extend(events)
        for event in events:
            self._project(event)


def message_to_dict(
    message: Message, *, include_provider_data: bool = True,
) -> dict[str, object]:
    data: dict[str, object] = {
        "role": message.role,
        "content": _content_to_dict(message),
    }
    if message.timestamp_utc is not None:
        data["timestamp_utc"] = _format_utc(message.timestamp_utc)
    if message.tool_calls:
        data["tool_calls"] = [
            call.to_dict()
            for call in message.tool_calls
        ]
    if message.tool_call_id is not None:
        data["tool_call_id"] = message.tool_call_id
    if message.reasoning is not None:
        data["reasoning"] = message.reasoning
    if include_provider_data and message.provider_data:
        data["provider_data"] = message.provider_data
    if message.origin != "conversation":
        data["origin"] = message.origin
    return data


def message_from_dict(data: dict[str, object]) -> Message:
    content = data.get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict):
                raise ValueError("message content part must be an object")
            if part.get("type") == "text":
                parts.append(TextPart(str(part.get("text", ""))))
            elif part.get("type") in {"image", "file"}:
                path = part.get("path")
                filename = part.get("filename")
                mime_type = part.get("mime_type")
                size_bytes = part.get("size_bytes")
                if not isinstance(path, str) or not path:
                    raise ValueError(
                        "attachment path must be a non-empty string"
                    )
                if not isinstance(filename, str) or not filename:
                    raise ValueError(
                        "attachment filename must be a non-empty string"
                    )
                if not isinstance(mime_type, str) or not mime_type:
                    raise ValueError(
                        "attachment mime_type must be a non-empty string"
                    )
                if (
                    isinstance(size_bytes, bool)
                    or not isinstance(size_bytes, int)
                    or size_bytes < 0
                ):
                    raise ValueError(
                        "attachment size_bytes must be a non-negative integer"
                    )
                if part["type"] == "image":
                    parts.append(
                        ImagePart(
                            path=path,
                            mime_type=mime_type,
                            filename=filename,
                            size_bytes=size_bytes,
                        )
                    )
                else:
                    parts.append(
                        FilePart(
                            path=path,
                            filename=filename,
                            mime_type=mime_type,
                            size_bytes=size_bytes,
                        )
                    )
            else:
                raise ValueError("unknown message content part type")
        content = tuple(parts)
    calls = tuple(
        ToolCall.from_dict(call)
        for call in data.get("tool_calls", [])
    )
    timestamp = data.get("timestamp_utc")
    return Message(
        role=data["role"],
        content=content,
        timestamp_utc=(
            _parse_utc(timestamp) if isinstance(timestamp, str) else None
        ),
        tool_calls=calls,
        tool_call_id=data.get("tool_call_id"),
        reasoning=(
            data.get("reasoning")
            if isinstance(data.get("reasoning"), str)
            else None
        ),
        origin=(
            data["origin"]
            if data.get("origin") in {
                "automation",
                "tool_media",
                "tool_delivery",
                "job_result",
                "user_interaction",
                "hook_feedback",
            }
            else "conversation"
        ),
        provider_data=dict(data.get("provider_data", {})),
    )


def _content_to_dict(message: Message) -> object:
    parts = message.parts
    if not parts:
        return None
    if all(isinstance(part, TextPart) for part in parts):
        return "".join(part.text for part in parts)
    result: list[dict[str, object]] = []
    for part in parts:
        if isinstance(part, TextPart):
            result.append({"type": "text", "text": part.text})
        else:
            result.append(
                {
                    "type": part.type,
                    "path": part.path,
                    "filename": part.filename,
                    "mime_type": part.mime_type,
                    "size_bytes": part.size_bytes,
                }
            )
    return result
