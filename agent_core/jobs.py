"""Session-owned background work and durable delivery at Agent safe points."""

import json
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from threading import Condition, Event, Lock
from time import monotonic
from typing import Callable, Literal, TypeAlias
from uuid import uuid4

from .cancellation import CancellationIncompleteError, CancellationSignal, CancellationSource
from .session import JobExecutionStatus, Session
from .tools.base import JSONValue, ToolError, ToolOutput, ToolResult
from .tool_result import ToolResultNormalizer
from .turn_control import AgentCancelled, TurnControl


JobStatus: TypeAlias = JobExecutionStatus
JobOutput: TypeAlias = JSONValue | ToolOutput
_JOB_CANCEL_TIMEOUT_SECONDS = 10
MAX_GET_TIMEOUT_MS = 900_000


class JobCancellationTimeout(CancellationIncompleteError):
    """Work did not stop; its execution plane must not be reused."""


class JobCancelled(BaseException):
    """Raised by cooperative background work after cancellation."""


class CancellationToken(CancellationSource):
    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise JobCancelled


@dataclass(frozen=True)
class JobHandle:
    job_id: str
    kind: str
    status: JobStatus

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
        }


@dataclass(frozen=True)
class JobSnapshot:
    job_id: str
    kind: str
    status: JobStatus
    details: dict[str, str]
    elapsed_seconds: float | None
    progress: dict[str, JSONValue] | None
    error: str | None
    result_summary: dict[str, JSONValue] | None
    cancel_requested: bool

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "details": dict(self.details),
            "elapsed_seconds": self.elapsed_seconds,
            "progress": deepcopy(self.progress),
            "error": self.error,
            "result_summary": deepcopy(self.result_summary),
            "cancel_requested": self.cancel_requested,
        }


@dataclass(frozen=True)
class JobResult:
    """Execution-owned summary, separate from the full result delivery."""

    output: JobOutput
    result_summary: dict[str, JSONValue]


@dataclass(frozen=True)
class JobContext:
    cancellation: CancellationToken
    report_progress: Callable[[dict[str, JSONValue]], None]
    job_id: str
    origin_turn_id: str
    publish_result: Callable[[str, JSONValue], bool]


@dataclass(frozen=True)
class JobUpdate:
    job_id: str
    origin_turn_id: str
    kind: str
    status: JobStatus
    details: dict[str, str]


@dataclass
class _Job:
    job_id: str
    origin_turn_id: str
    kind: str
    token: CancellationToken
    details: dict[str, str]
    status: JobStatus = "submitted"
    future: Future[None] | None = None
    started_at: float | None = None
    progress: dict[str, JSONValue] | None = None
    progress_lock: Lock = field(default_factory=Lock)
    wake_on_result: bool = True


class JobManager:
    """Runs background work and queues facts for Agent safe points.

    Workers may update durable Job state, but only the Agent thread consumes
    outputs and appends provider-visible messages to the parent Session.
    """

    def __init__(
        self, session: Session, *, max_workers: int = 8,
        on_result_available: Callable[["JobManager"], None] | None = None,
    ) -> None:
        self._session = session
        # Called under the job lock after journal commit. Only enqueue work here.
        self._on_result_available = on_result_available
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="nosis-job",
        )
        self._jobs: dict[str, _Job] = {}
        self._condition = Condition(Lock())
        self._get_waiters: dict[Event, str] = {}
        self._closed = False
        self._execution_error: BaseException | None = None
        self._on_update: Callable[[JobUpdate], None] | None = None
        self._normalizer: ToolResultNormalizer | None = None

    def set_update_callback(
        self, callback: Callable[[JobUpdate], None] | None
    ) -> None:
        with self._condition:
            self._on_update = callback

    def ensure_available(self) -> None:
        with self._condition:
            if self._execution_error is not None:
                raise self._execution_error

    def invalidate(self, error: CancellationIncompleteError) -> None:
        with self._condition:
            self._execution_error = error
            self._notify_result_locked()

    def _notify_result_locked(self, job_id: str | None = None) -> None:
        for waiter, target in self._get_waiters.items():
            if job_id is None or target == job_id:
                waiter.set()
        self._condition.notify_all()

    def set_result_normalizer(self, normalizer: ToolResultNormalizer) -> None:
        with self._condition:
            self._normalizer = normalizer

    def _publish_locked(self, update: JobUpdate) -> None:
        callback = self._on_update
        if callback is not None:
            callback(update)

    def _register_locked(self, kind: str, origin_turn_id: str, details: dict[str, str]) -> _Job:
        if self._execution_error is not None:
            raise self._execution_error
        if self._closed:
            raise RuntimeError("job manager is closed")
        job_id = f"job_{uuid4().hex[:12]}"
        job = _Job(job_id, origin_turn_id, kind, CancellationToken(), dict(details))
        self._session.job_submitted(job_id, kind, origin_turn_id, details=job.details)
        self._jobs[job_id] = job
        self._publish_locked(JobUpdate(job_id, origin_turn_id, kind, "submitted", job.details))
        return job

    def _start_locked(self, job: _Job) -> None:
        job.status = "running"
        job.started_at = monotonic()
        self._session.job_started(job.job_id, job.kind, job.origin_turn_id)
        self._publish_locked(JobUpdate(job.job_id, job.origin_turn_id, job.kind, "running", job.details))
        self._condition.notify_all()

    def submit(
        self,
        kind: str,
        origin_turn_id: str,
        run: Callable[[JobContext], JobOutput | JobResult],
        *,
        details: dict[str, str],
    ) -> JobHandle:
        with self._condition:
            job = self._register_locked(kind, origin_turn_id, details)
            try:
                future = self._executor.submit(self._run, job, run)
            except BaseException as error:
                self._finish_locked(job, "failed", error=ToolError(type(error).__name__, str(error)))
                raise
            job.future = future
            future.add_done_callback(lambda completed: self._execution_done(job, completed))
            self._condition.notify_all()
        return JobHandle(job.job_id, kind, "submitted")

    def submit_external(
        self,
        kind: str,
        origin_turn_id: str,
        start: Callable[[JobContext, Callable[[JobResult], None]], None],
        *,
        details: dict[str, str],
    ) -> JobHandle:
        """Register work completed by an external reply, without a worker thread."""
        with self._condition:
            job = self._register_locked(kind, origin_turn_id, details)
            self._start_locked(job)
        try:
            start(
                JobContext(
                    job.token,
                    lambda progress: self._report_progress(job, progress),
                    job.job_id,
                    origin_turn_id,
                    lambda result_id, output: self._publish_result(
                        job, result_id, output
                    ),
                ),
                lambda output: self._complete(job, output),
            )
        except BaseException as error:
            with self._condition:
                if job.job_id in self._jobs:
                    self._finish_locked(job, "failed", error=ToolError(type(error).__name__, str(error)))
            raise
        return JobHandle(job.job_id, kind, job.status)

    def _execution_done(self, job: _Job, future: Future[None]) -> None:
        if future.cancelled():
            return
        error = future.exception()
        if error is not None:
            # Worker failures outside the tool body include Journal write failures.
            # Surface them before the Session can execute or consume more work.
            with self._condition:
                self._execution_error = error
                self._jobs.pop(job.job_id, None)
                self._notify_result_locked()

    def _run(
        self,
        job: _Job,
        run: Callable[[JobContext], JobOutput | JobResult],
    ) -> None:
        with self._condition:
            if job.token.cancelled:
                self._finish_locked(job, "cancelled")
                return
            self._start_locked(job)
        try:
            output = run(
                JobContext(
                    cancellation=job.token,
                    report_progress=lambda progress: self._report_progress(
                        job, progress
                    ),
                    job_id=job.job_id,
                    origin_turn_id=job.origin_turn_id,
                    publish_result=lambda result_id, output: self._publish_result(
                        job, result_id, output
                    ),
                )
            )
        except JobCancelled:
            with self._condition:
                self._finish_locked(job, "cancelled")
        except CancellationIncompleteError as error:
            self.invalidate(error)
            with self._condition:
                self._finish_locked(job, "failed", error=ToolError(type(error).__name__, str(error)))
        except BaseException as error:
            with self._condition:
                if job.token.cancelled:
                    self._finish_locked(job, "cancelled")
                else:
                    error_payload = ToolError(type(error).__name__, str(error))
                    self._finish_locked(job, "failed", error=error_payload)
        else:
            self._complete(job, output)

    def _complete(self, job: _Job, output: JobOutput | JobResult) -> None:
        summary = output.result_summary if isinstance(output, JobResult) else None
        output = output.output if isinstance(output, JobResult) else output
        try:
            # Question outcomes have already been published individually.
            content = None
            if job.kind != "ask_user":
                normalized = self._normalize_output(job, output)
                content = (
                    normalized if isinstance(normalized, str)
                    else json.dumps(normalized, ensure_ascii=False)
                )
        except BaseException as error:
            with self._condition:
                if job.job_id not in self._jobs:
                    return
                if job.token.cancelled:
                    self._finish_locked(job, "cancelled")
                else:
                    self._finish_locked(
                        job, "failed", error=ToolError(type(error).__name__, str(error)),
                        result_summary=summary,
                    )
        else:
            with self._condition:
                if job.job_id in self._jobs:
                    self._finish_locked(
                        job, "completed", content=content, result_summary=summary,
                    )

    def _publish_result(self, job: _Job, result_id: str, output: JSONValue) -> bool:
        with self._condition:
            if job.job_id not in self._jobs or job.token.cancelled:
                return False
            record = self._session.jobs[job.job_id]
            if (
                result_id in record.pending_results
                or result_id in record.delivered_result_ids
            ):
                return False
            try:
                self._session.job_result_available(
                    job.job_id, result_id, deepcopy(output), job.origin_turn_id
                )
            except BaseException as failure:
                self._execution_error = failure
                self._jobs.pop(job.job_id, None)
                self._notify_result_locked()
                raise
            if job.wake_on_result and self._on_result_available is not None:
                self._on_result_available(self)
            self._notify_result_locked(None if job.kind == "ask_user" else job.job_id)
            return True

    def _report_progress(self, job: _Job, progress: dict[str, JSONValue]) -> None:
        snapshot = deepcopy(progress)
        # Progress is transient: publishing it never acquires the manager lock
        # or writes to the Session journal. The terminal event saves it once.
        with job.progress_lock:
            if job.status == "running":
                job.progress = snapshot

    def _normalize_output(self, job: _Job, output: JobOutput) -> JSONValue:
        if job.token.cancelled:
            if isinstance(output, ToolOutput) and output.artifact_cleanup is not None:
                output.artifact_cleanup()
            raise JobCancelled
        normalizer = self._normalizer
        if normalizer is None:
            if isinstance(output, ToolOutput):
                cleanup = output.artifact_cleanup
                if cleanup is not None:
                    cleanup()
                return output.output
            return output
        if isinstance(output, ToolOutput) and output.attachments:
            cleanup = output.artifact_cleanup
            if cleanup is not None:
                cleanup()
            raise ValueError("background jobs cannot return image attachments")
        result = ToolResult(
            tool_call_id=job.job_id,
            name=job.kind,
            output=output.output if isinstance(output, ToolOutput) else output,
            attachments=output.attachments if isinstance(output, ToolOutput) else (),
            artifact_writer=(
                output.artifact_writer if isinstance(output, ToolOutput) else None
            ),
            artifact_cleanup=(
                output.artifact_cleanup if isinstance(output, ToolOutput) else None
            ),
            artifact_preview=(
                output.artifact_preview if isinstance(output, ToolOutput) else None
            ),
        )
        return normalizer.normalize(result)

    def _finish_locked(
        self,
        job: _Job,
        status: Literal["completed", "failed", "cancelled"],
        *,
        content: str | None = None,
        error: ToolError | None = None,
        result_summary: dict[str, JSONValue] | None = None,
    ) -> None:
        if job.token.cancelled and status == "completed":
            status = "cancelled"
            error = None
            result_summary = None
        with job.progress_lock:
            job.status = status
            progress = deepcopy(job.progress)
        if error is not None:
            content = ToolResult(job.job_id, job.kind, error=error).to_content()
        elif status == "cancelled":
            content = json.dumps({"ok": False, "error": {"type": "cancelled"}})
        try:
            self._session.job_finished(
                job.job_id,
                job.kind,
                status,
                turn_id=job.origin_turn_id,
                result_content=content,
                error=error.message if error is not None else None,
                elapsed_seconds=(
                    monotonic() - job.started_at if job.started_at is not None else 0.0
                ),
                result_summary=deepcopy(result_summary),
                progress=progress,
            )
        except BaseException as failure:
            self._execution_error = failure
            self._jobs.pop(job.job_id, None)
            self._notify_result_locked()
            raise
        self._publish_locked(
            JobUpdate(
                job.job_id,
                job.origin_turn_id,
                job.kind,
                status,
                job.details,
            )
        )
        if content is not None and job.wake_on_result and self._on_result_available is not None:
            self._on_result_available(self)
        self._jobs.pop(job.job_id, None)
        self._notify_result_locked(job.job_id)

    def drain_terminal_state(self, timestamp_utc: datetime) -> bool:
        self.ensure_available()
        return self._session.deliver_job_results(timestamp_utc)

    @property
    def busy(self) -> bool:
        with self._condition:
            return bool(self._jobs)

    def _snapshot_locked(self, job_id: str) -> JobSnapshot:
        record = self._session.jobs.get(job_id)
        if record is None:
            raise ValueError(f"unknown job_id: {job_id}")
        job = self._jobs.get(job_id)
        if job is not None:
            with job.progress_lock:
                progress = deepcopy(job.progress)
        else:
            progress = deepcopy(record.progress)
        elapsed = record.elapsed_seconds
        if job is not None and job.status == "running" and job.started_at is not None:
            elapsed = monotonic() - job.started_at
        return JobSnapshot(
            job_id=record.job_id,
            kind=record.kind,
            status=record.status,
            details=dict(record.details),
            elapsed_seconds=elapsed,
            progress=progress,
            error=record.error,
            result_summary=deepcopy(record.result_summary),
            cancel_requested=(
                job is not None and job.status in {"submitted", "running"}
                and job.token.cancelled
            ),
        )

    def get(
        self, job_id: str, *, timeout_ms: int = 0, cancellation: CancellationSignal | None = None,
    ) -> JobSnapshot:
        """Return a snapshot without consuming results or tying the job to the caller."""
        if (
            isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int)
            or not 0 <= timeout_ms <= MAX_GET_TIMEOUT_MS
        ):
            raise ValueError(f"'timeout_ms' must be an integer between 0 and {MAX_GET_TIMEOUT_MS}")
        if not timeout_ms:
            with self._condition:
                return self._snapshot_locked(job_id)

        waiter = Event()
        with ExitStack() as subscriptions:
            if cancellation is not None:
                subscriptions.callback(cancellation.subscribe(waiter.set))
            if isinstance(cancellation, TurnControl):
                subscriptions.callback(cancellation.subscribe_steering(waiter))
            with self._condition:
                should_wait = (
                    self._execution_error is None and job_id in self._jobs
                    and not any(
                        job.pending_results and (job.job_id == job_id or job.kind == "ask_user")
                        for job in self._session.pending_job_results()
                    )
                )
                if should_wait:
                    self._get_waiters[waiter] = job_id
            if should_wait:
                try:
                    waiter.wait(timeout_ms / 1000)
                finally:
                    with self._condition:
                        del self._get_waiters[waiter]
            if cancellation is not None and cancellation.cancelled:
                raise AgentCancelled
            with self._condition:
                if self._execution_error is not None:
                    raise self._execution_error
                return self._snapshot_locked(job_id)

    def list(self) -> tuple[JobSnapshot, ...]:
        with self._condition:
            return tuple(
                self._snapshot_locked(job.job_id)
                for job in self._jobs.values()
                if job.status in {"submitted", "running"}
            )

    def cancel(self, job_id: str) -> JobSnapshot:
        with self._condition:
            snapshot = self._snapshot_locked(job_id)
            job = self._jobs.get(job_id) if snapshot.status in {"submitted", "running"} else None
        if job is not None:
            self._cancel(job)
        with self._condition:
            return self._snapshot_locked(job_id)

    def _cancel(self, job: _Job) -> None:
        # Subscribers may inspect jobs or stop external work. Never invoke
        # them while holding the manager lock needed by finishing workers.
        job.token.cancel()
        with self._condition:
            if job.status in {"submitted", "running"}:
                if job.future is None or job.future.cancel():
                    self._finish_locked(job, "cancelled")

    def cancel_all_and_wait(self) -> None:
        with self._condition:
            jobs = tuple(self._jobs.values())
            # Tearing down an execution plane must not start a replacement Turn.
            for job in jobs:
                job.wake_on_result = False
        for job in jobs:
            self._cancel(job)
        self.wait_for_idle(timeout=_JOB_CANCEL_TIMEOUT_SECONDS)
        self.ensure_available()

    def wait_for_idle(self, *, timeout: float | None = None) -> None:
        deadline = None if timeout is None else monotonic() + timeout
        with self._condition:
            while pending := tuple(self._jobs.values()):
                remaining = None if deadline is None else deadline - monotonic()
                if remaining is not None and remaining <= 0:
                    job_ids = ", ".join(job.job_id for job in pending)
                    if all(job.token.cancelled for job in pending):
                        self._execution_error = JobCancellationTimeout(
                            f"Jobs did not stop after cancellation: {job_ids}. "
                            "Restart this session runtime before executing more work."
                        )
                        self._notify_result_locked()
                        raise self._execution_error
                    raise TimeoutError(f"Timed out waiting for jobs: {job_ids}")
                self._condition.wait(remaining)

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
        try:
            self.cancel_all_and_wait()
        finally:
            self._executor.shutdown(wait=not self.busy, cancel_futures=True)
