"""Background metadata generation owned by the Session's execution plane."""

from functools import partial
import logging
from threading import Thread
from typing import Callable

from agent_core import Agent, AgentCancelled, JsonlSessionStore, Session, TurnControl
from agent_core.llm import AuxiliaryModelCall, LLMProvider
from agent_core.session_summary import generate_session_summary, summary_text_context
from agent_core.session_title import generate_session_title

logger = logging.getLogger(__name__)


class _SessionMetadataTask:
    def __init__(
        self, session: Session, store: JsonlSessionStore, provider: LLMProvider,
        prompt: str,
    ) -> None:
        self._session = session
        self._store = store
        self._provider = provider
        self._prompt = prompt
        self._control = TurnControl()
        self._thread: Thread | None = None

    def _recorder(self, turn_id: str) -> Callable[[AuxiliaryModelCall], None]:
        return partial(
            self._session.auxiliary_model_completed,
            model=self._provider.model_name, turn_id=turn_id,
        )

    def _start(self, name: str, generate: Callable[[], None]) -> None:
        def run() -> None:
            try:
                generate()
            except AgentCancelled:
                pass
            except Exception:
                logger.exception("Session %s generation failed for %s", name, self._session.session_id)

        self._thread = Thread(target=run, name=f"nosis-session-{name}", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._control.cancel()
        if self._thread is not None:
            self._thread.join()


class SessionTitleTask(_SessionMetadataTask):
    def __init__(
        self, session: Session, store: JsonlSessionStore, provider: LLMProvider,
        prompt: str, on_title: Callable[[str, str, str], None],
    ) -> None:
        super().__init__(session, store, provider, prompt)
        self._on_title = on_title

    def start(self, start: int, end: int, turn_id: str) -> None:
        if self._thread is not None or any(
            item.role == "assistant" for item in self._session.items[:start]
        ):
            return
        if self._store.title_source_for(self._session.session_id) != "initial":
            return
        messages = tuple(self._session.items[:end])

        def generate() -> None:
            title = generate_session_title(
                self._provider, self._prompt, messages,
                self._control.raise_if_cancelled, self._recorder(turn_id),
            )
            self._control.raise_if_cancelled()
            if self._store.set_title(
                self._session.session_id, title, "generated", expected_source="initial",
            ):
                self._on_title(self._session.session_id, title, "generated")

        self._start("title", generate)


class SessionSummaryTask(_SessionMetadataTask):
    def start(self, turn_id: str, agent: Agent, control: TurnControl, *, reuse_context: bool) -> None:
        if self._thread is not None or len(self._session.turns) != 1:
            return
        # Capture both before the next turn can append more items.
        cursor = len(self._session.items)
        context = (
            agent.build_request(control) if reuse_context
            else summary_text_context(self._session.items)
        )

        def generate() -> None:
            summary = generate_session_summary(
                self._provider, self._prompt, context,
                self._control.raise_if_cancelled, self._recorder(turn_id),
            )
            self._control.raise_if_cancelled()
            self._store.set_routing_summary(self._session.session_id, summary, cursor)

        self._start("summary", generate)
