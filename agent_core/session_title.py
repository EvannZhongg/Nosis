"""Session naming from persisted user input and a bounded auxiliary request."""

import json
from typing import Callable

from .auxiliary import AuxiliaryCallTracker
from .content import FilePart, ImagePart, text_content
from .llm import AuxiliaryModelCall, LLMProvider, LLMRequest
from .session import Message


TITLE_MAX_CHARS = 80
TITLE_MESSAGE_MAX_CHARS = 3000
TITLE_CONVERSATION_MAX_CHARS = 8000


def initial_session_title(message: Message, session_id: str) -> str:
    text = (text_content(message.content) or "").strip()
    if not text:
        filenames = [
            part.filename for part in message.parts
            if isinstance(part, (ImagePart, FilePart)) and part.filename
        ]
        if filenames:
            text = filenames[0]
            if len(filenames) > 1:
                text += f" 等 {len(filenames)} 个附件"
    return " ".join((text or session_id).split())[:TITLE_MAX_CHARS].rstrip()


def generate_session_title(
    provider: LLMProvider,
    template: str,
    messages: tuple[Message, ...],
    check_cancelled: Callable[[], None],
    on_auxiliary_call: Callable[[AuxiliaryModelCall], None],
) -> str:
    # Tool output, reasoning and attachment bytes do not help identify a chat.
    conversation = json.dumps([
        {
            "role": message.role,
            "text": (text_content(message.content) or "")[:TITLE_MESSAGE_MAX_CHARS],
            "tools": [call.name for call in message.tool_calls],
            "attachments": [
                part.filename for part in message.parts
                if isinstance(part, (ImagePart, FilePart)) and part.filename
            ],
        }
        for message in messages if message.role in {"user", "assistant"}
        and message.origin == "conversation"
    ], ensure_ascii=False)[:TITLE_CONVERSATION_MAX_CHARS]
    prompt = template.replace("{{conversation}}", conversation)
    request = LLMRequest(system_prompt="", messages=(Message("user", prompt),))
    with AuxiliaryCallTracker(on_auxiliary_call, task="session_title") as call:
        check_cancelled()
        if provider.count_input_tokens(request) >= provider.max_context_tokens:
            raise ValueError("Session title input exceeds the model context budget")
        call.response = provider.stream_cancellable(
            request, lambda text: None, None, check_cancelled,
        )
        check_cancelled()
        title = " ".join((call.response.content or "").split())
        if call.response.tool_calls or not title:
            raise ValueError("Session title must contain non-empty text only")
        return title[:TITLE_MAX_CHARS].rstrip()
