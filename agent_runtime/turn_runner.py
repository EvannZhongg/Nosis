"""Turn lifecycle shared by interactive and unattended runtime hosts."""

from collections import deque
from dataclasses import dataclass, replace
from threading import Lock
from typing import Callable, Literal

from agent_core import AgentCancelled, AttachmentPart, TokenUsage, TurnControl, runtime_error_info
from agent_core.errors import RuntimeErrorInfo
from agent_core.session import TurnSource

from .callbacks import RuntimeCallbacks
from .execution_plane import ExecutionPlane


@dataclass(frozen=True)
class TurnResult:
    status: Literal["completed", "cancelled", "failed"]
    usage: TokenUsage | None = None
    error: RuntimeErrorInfo | None = None
    startup_failed: bool = False
    runtime_warnings: tuple[str, ...] = ()


class TurnRunner:
    def __init__(self, callbacks: RuntimeCallbacks) -> None:
        self.callbacks = callbacks
        self.turn_id: str | None = None
        self.control: TurnControl | None = None
        self._source: TurnSource | None = None
        self._lock = Lock()
        self._queued: set[str] = set()
        self._pending_steers: dict[str, deque[tuple[str, str]]] = {}
        self._pending_cancels: set[str] = set()
        self._shutdown = False

    def enqueue(self, turn_id: str) -> None:
        with self._lock:
            self._queued.add(turn_id)

    def steer(self, turn_id: str, steer_id: str, text: str) -> bool:
        with self._lock:
            if self.control is not None and turn_id == self.turn_id:
                return self._source != "automation" and self.control.steer(steer_id, text)
            if turn_id in self._queued and not self._shutdown:
                self._pending_steers.setdefault(turn_id, deque()).append((steer_id, text))
                return True
            return False

    def cancel(self, turn_id: str) -> bool:
        with self._lock:
            if self.control is not None and turn_id == self.turn_id:
                return self.control.cancel()
            if turn_id in self._queued:
                self._pending_cancels.add(turn_id)
            return False

    def shutdown(self) -> bool:
        with self._lock:
            self._shutdown = True
            return self.control.cancel() if self.control is not None else False

    @property
    def stopped(self) -> bool:
        with self._lock:
            return self._shutdown

    @property
    def busy(self) -> bool:
        with self._lock:
            return self.turn_id is not None or bool(self._queued)

    def run_turn(
        self,
        turn_id: str,
        text: str | None,
        ensure_plane: Callable[[], ExecutionPlane],
        attachments: Callable[[], tuple[AttachmentPart, ...]],
        input_source: TurnSource = "user",
        interactive: bool = True,
    ) -> TurnResult:
        control = TurnControl(interactive=interactive)
        with self._lock:
            if self.turn_id is not None:
                raise RuntimeError("a turn is already running")
            self.turn_id = turn_id
            self.control = control
            self._source = input_source
            self._queued.discard(turn_id)
            for steer_id, steer_text in self._pending_steers.pop(turn_id, ()):
                control.steer(steer_id, steer_text)
            if turn_id in self._pending_cancels or self._shutdown:
                control.cancel()
            self._pending_cancels.discard(turn_id)
        plane = None
        memory = None
        started = False
        warnings: list[str] = []
        try:
            # The client can cancel as soon as it receives the start event.
            self.callbacks.on_turn_start(turn_id, text, input_source)
            plane = ensure_plane()
            assert plane.agent is not None
            started = True
            self.callbacks.on_phase("running", plane.runtime_warnings)
            plane.runtime_warnings = ()
            memory = plane.memory
            if memory is not None:
                memory.begin_turn()
            result = plane.agent.run(
                text,
                turn_id=turn_id,
                turn_control=control,
                attachments=attachments(),
                on_event=lambda event: self.callbacks.on_event(event, turn_id),
                input_source=input_source,
            )
            if plane.summary_task is not None:
                try:
                    plane.summary_task.start(
                        turn_id, plane.agent, control,
                    )
                except Exception as error:
                    warnings.append(f"Session summary generation failed: {error}")
            if memory is not None:
                try:
                    memory.reconcile_pending()
                except Exception as error:
                    warnings.append(f"Long-term memory update failed: {error}")
            turn_result = TurnResult("completed", usage=result.usage)
        except (KeyboardInterrupt, AgentCancelled):
            if memory is not None:
                memory.discard_pending()
            turn_result = TurnResult("cancelled")
        except Exception as error:
            if memory is not None:
                memory.discard_pending()
            turn_result = TurnResult("failed", error=runtime_error_info(error), startup_failed=not started)
        finally:
            try:
                if plane is not None and plane.computer is not None:
                    plane.computer.release_input()
            except Exception as error:
                warnings.append(f"Desktop input cleanup failed: {error}")
            finally:
                with self._lock:
                    self._source = None
                    self.control = None
                    self.turn_id = None
        return replace(turn_result, runtime_warnings=tuple(warnings))
