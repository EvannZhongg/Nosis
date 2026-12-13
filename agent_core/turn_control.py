"""Thread-safe control messages for one active agent turn."""

from collections import deque
from dataclasses import dataclass
from threading import Event, Lock
from typing import Callable

from .cancellation import CancellationSignal, CancellationSource


class AgentCancelled(BaseException):
    """Unwind the Runtime when the interface cancels active work."""


@dataclass(frozen=True)
class UserSteer:
    steer_id: str
    text: str


class UserSteeringMailbox:
    """Accept steering immediately and release it only at agent safe points."""

    def __init__(self) -> None:
        self._items: deque[UserSteer] = deque()
        self._waiters: set[Event] = set()
        self._received: set[str] = set()
        self._accepting = True
        self._lock = Lock()

    def submit(self, steer: UserSteer) -> bool:
        with self._lock:
            if not self._accepting:
                return False
            if steer.steer_id in self._received:
                return True
            self._received.add(steer.steer_id)
            self._items.append(steer)
            for waiter in self._waiters:
                waiter.set()
            return True

    def subscribe(self, waiter: Event) -> Callable[[], None]:
        with self._lock:
            if self._items:
                waiter.set()
            self._waiters.add(waiter)

        def unsubscribe() -> None:
            with self._lock:
                self._waiters.discard(waiter)

        return unsubscribe

    def drain(self) -> tuple[UserSteer, ...]:
        with self._lock:
            items = tuple(self._items)
            self._items.clear()
            return items

    def drain_or_close(self) -> tuple[UserSteer, ...]:
        """Drain pending steering, or atomically close an empty mailbox."""
        with self._lock:
            if self._items:
                items = tuple(self._items)
                self._items.clear()
                return items
            self._accepting = False
            return ()

    def close(self) -> None:
        with self._lock:
            self._accepting = False
            self._items.clear()

class TurnControl:
    """Runtime-owned controls that may arrive while an Agent is executing."""

    def __init__(
        self,
        external_cancellation: CancellationSignal | None = None,
        *,
        interactive: bool = True,
    ) -> None:
        self.interactive = interactive
        self._steering = UserSteeringMailbox()
        self._cancelled = False
        self._finished = False
        self._lock = Lock()
        self._cancellation = CancellationSource()
        self._external_cancellation = external_cancellation

    def steer(self, steer_id: str, text: str) -> bool:
        with self._lock:
            if self._cancelled or self._finished:
                return False
            return self._steering.submit(
                UserSteer(steer_id=steer_id, text=text)
            )

    def drain_steering(self) -> tuple[UserSteer, ...]:
        with self._lock:
            if self._cancelled or self._finished:
                return ()
            return self._steering.drain()

    def subscribe_steering(self, waiter: Event) -> Callable[[], None]:
        """Wake on pending or new steering without consuming it before a safe point."""
        return self._steering.subscribe(waiter)

    def finish(self) -> tuple[UserSteer, ...]:
        with self._lock:
            if self._cancelled or self._finished:
                return ()
            steers = self._steering.drain_or_close()
            if not steers:
                self._finished = True
            return steers

    def cancel(self) -> bool:
        with self._lock:
            if self._finished or self._cancelled:
                return False
            self._cancelled = True
            self._steering.close()
        self._cancellation.cancel()
        return True

    @property
    def cancelled(self) -> bool:
        with self._lock:
            cancelled = self._cancelled
        return cancelled or (
            self._external_cancellation is not None
            and self._external_cancellation.cancelled
        )

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        notification_lock = Lock()
        notified = False

        def notify_once() -> None:
            nonlocal notified
            with notification_lock:
                if notified:
                    return
                notified = True
            callback()

        unsubscribe_local = self._cancellation.subscribe(notify_once)
        unsubscribe_external = (
            self._external_cancellation.subscribe(notify_once)
            if self._external_cancellation is not None else None
        )

        def unsubscribe() -> None:
            unsubscribe_local()
            if unsubscribe_external is not None:
                unsubscribe_external()

        return unsubscribe

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise AgentCancelled
