"""A routing description of a Session, independent of context compression."""

from dataclasses import replace
from typing import Callable

from .auxiliary import AuxiliaryCallTracker
from .content import historical_content
from .llm import AuxiliaryModelCall, LLMProvider, LLMRequest, with_generation_limit
from .session import Message


def generate_session_summary(
    provider: LLMProvider,
    prompt: str,
    context: LLMRequest,
    check_cancelled: Callable[[], None],
    on_auxiliary_call: Callable[[AuxiliaryModelCall], None],
) -> str:
    request = with_generation_limit(
        replace(context, messages=(*context.messages, Message("user", prompt))),
        provider, 512,
    )
    with AuxiliaryCallTracker(on_auxiliary_call, task="session_summary") as call:
        check_cancelled()
        assert request.max_generation_tokens is not None
        if provider.count_input_tokens(request) > provider.max_context_tokens - request.max_generation_tokens:
            raise ValueError("Session summary input exceeds the model context budget")
        call.response = provider.stream_cancellable(
            request, lambda text: None, None, check_cancelled,
        )
        check_cancelled()
        summary = (call.response.content or "").strip()
        if call.response.tool_calls or not summary:
            raise ValueError("Session summary must contain non-empty text only")
        return summary


def summary_text_context(items: list[Message]) -> LLMRequest:
    """Keep a separate fast provider independent of tools and native media."""
    messages = []
    for item in items:
        if item.is_user_authored or item.role == "assistant":
            text = historical_content(item.content)
            if text:
                messages.append(Message(item.role, text))
    return LLMRequest(system_prompt="", messages=tuple(messages))
