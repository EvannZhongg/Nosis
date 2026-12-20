"""A routing description of a Session, independent of context compression."""

from dataclasses import replace
from typing import Callable

from .auxiliary import AuxiliaryCallTracker
from .llm import AuxiliaryModelCall, LLMProvider, LLMRequest
from .session import Message


SUMMARY_MAX_CHARS = 600


def generate_session_summary(
    provider: LLMProvider,
    prompt: str,
    context: LLMRequest,
    check_cancelled: Callable[[], None],
    on_auxiliary_call: Callable[[AuxiliaryModelCall], None],
) -> str:
    request = replace(
        context,
        messages=(*context.messages, Message("user", prompt)),
        max_generation_tokens=None,
    )
    with AuxiliaryCallTracker(on_auxiliary_call, task="session_summary") as call:
        check_cancelled()
        if provider.count_input_tokens(request) >= provider.max_context_tokens:
            raise ValueError("Session summary input exceeds the model context budget")
        call.response = provider.stream_cancellable(
            request, lambda text: None, None, check_cancelled,
        )
        check_cancelled()
        summary = " ".join((call.response.content or "").split())
        if call.response.tool_calls or not summary:
            raise ValueError("Session summary must contain non-empty text only")
        return summary[:SUMMARY_MAX_CHARS].rstrip()
