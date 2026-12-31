"""Translation between agent runtime events and protocol messages.

The bridge speaks newline-delimited JSON over stdio. Keeping the
translation pure makes it testable without a running agent.
"""

import json
from datetime import datetime, timezone

from agent_core import (
    AgentEvent,
    AssistantMessageDeltaEvent,
    ReasoningDeltaEvent,
    AssistantMessageEvent,
    ModelCompletedEvent,
    CompressionCompletedEvent,
    ContextWindow,
    ContextWindowEvent,
    ToolBatchStartedEvent,
    ToolCallEvent,
    ToolMediaEvent,
    ToolResultEvent,
    UserSteerAppliedEvent,
    JobStatusEvent,
    HookCompletedEvent,
    PlanSnapshot,
    RuntimeErrorInfo,
    plan_snapshot_to_dict,
)
from agent_core.usage import cache_usage_to_dict, usage_to_dict


PROTOCOL_VERSION = 13


class ProtocolError(ValueError):
    pass


class SessionAlreadyOpenError(ProtocolError):
    def __init__(self) -> None:
        super().__init__("channel is already open. Use 'session_snapshot' to refresh it.")


COMMAND_TYPES = frozenset({
    "open_session", "user_turn", "user_steer", "cancel", "approval_response",
    "user_question_response", "user_question_cancel", "permission_set", "model_set", "workspace_set",
    "list_sessions", "list_workspaces", "load_session", "session_snapshot", "settings_get",
    "settings_provider_save", "settings_agent_save", "settings_routing_save",
    "runtime_refresh",
})


def encode(message: dict[str, object]) -> str:
    return json.dumps(message, ensure_ascii=False)


def decode(line: str) -> dict[str, object]:
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ValueError("protocol message must be a JSON object")
    if not isinstance(message.get("type"), str):
        raise ValueError("protocol message must have a string 'type'")
    if message["type"] not in COMMAND_TYPES:
        raise ValueError(f"unknown command type: {message['type']!r}")
    return message


def decode_bridge_command(line: str) -> dict[str, object]:
    try:
        message = json.loads(line)
    except ValueError as error:
        raise ProtocolError(str(error)) from error
    if not isinstance(message, dict):
        raise ProtocolError("bridge command must be a JSON object")
    if message.get("type") == "shutdown":
        return message
    if message.get("type") not in {"channel_command", "close_channel"}:
        raise ProtocolError("expected 'channel_command', 'close_channel' or 'shutdown'")
    channel_id = message.get("channel_id")
    if not isinstance(channel_id, str) or not channel_id:
        raise ProtocolError("'channel_id' must be a non-empty string")
    if message["type"] == "channel_command":
        try:
            message["command"] = decode(encode(message.get("command")))
        except ValueError as error:
            raise ProtocolError(str(error)) from error
    elif "idle_only" in message and not isinstance(message["idle_only"], bool):
        raise ProtocolError("'idle_only' must be a boolean")
    return message


def check_open_session_id(channel_id: str, command: dict[str, object]) -> None:
    session_id = command.get("session_id")
    if session_id is not None and session_id != channel_id:
        raise ValueError("open_session session_id must match channel_id")


def format_timestamp(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def runtime_failure_to_dict(error: RuntimeErrorInfo) -> dict[str, object]:
    return {
        "type": error.type,
        "message": error.message,
        "details": dict(error.details),
    }


def context_window_to_dict(window: ContextWindow) -> dict[str, object]:
    return {
        "input_tokens": window.input_tokens,
        "system_prompt_tokens": window.system_prompt_tokens,
        "max_input_tokens": window.max_input_tokens,
        "max_context_tokens": window.max_context_tokens,
        "output_reserve_tokens": window.output_reserve_tokens,
        "compression_threshold": window.compression_threshold,
        "compression_count": window.compression_count,
        "compression_summary": window.compression_summary,
    }


def _plan_payload(
    plan: PlanSnapshot | dict[str, object] | None,
) -> dict[str, object] | None:
    if plan is None:
        return None
    if isinstance(plan, PlanSnapshot):
        return plan_snapshot_to_dict(plan)
    return plan


def session_ready_message(
    *,
    session_id: str,
    workspace: str,
    model_ref: str,
    model: str,
    resumed: bool,
    message_count: int,
    permission_preset: str,
) -> dict[str, object]:
    return {
        "type": "session_ready",
        "protocol_version": PROTOCOL_VERSION,
        "session_id": session_id,
        "workspace": workspace,
        "model_ref": model_ref,
        "model": model,
        "resumed": resumed,
        "message_count": message_count,
        "permission_preset": permission_preset,
    }


def session_open_failed_message(session_id: str | None, error: Exception) -> dict[str, object]:
    return {
        "type": "session_open_failed",
        "session_id": session_id,
        "error": {"type": type(error).__name__, "message": str(error)},
    }


def runtime_state_message(
    *,
    phase: str,
    turn_id: str | None = None,
    approval: dict[str, object] | None = None,
    question: dict[str, object] | None = None,
    model_ref: str | None = None,
    permission_preset: str = "ask_for_approval",
    context_window: dict[str, object] | None = None,
    cache_usage: dict[str, int] | None = None,
    jobs: list[dict[str, object]] | None = None,
    event_sequence: int | None = None,
    runtime_warnings: tuple[str, ...] = (),
    plan: PlanSnapshot | dict[str, object] | None = None,
    workspace: str | None = None,
) -> dict[str, object]:
    """Describe the execution plane independently from Session readiness.

    The first runtime_state after opening is also the frontend synchronization
    barrier: commands must not be dispatched until that snapshot is applied.
    """
    message: dict[str, object] = {
        "type": "runtime_state",
        "phase": phase,
        "turn_id": turn_id,
        "approval": approval,
        "question": question,
        "model_ref": model_ref,
        "permission_preset": permission_preset,
        "context_window": context_window,
        "cache_usage": cache_usage,
        "jobs": jobs if jobs is not None else [],
        "runtime_warnings": list(runtime_warnings),
        "plan": _plan_payload(plan),
    }
    if event_sequence is not None:
        message["event_sequence"] = event_sequence
    if workspace is not None:
        message["workspace"] = workspace
    return message


def inactive_runtime_state(
    *,
    model_ref: str | None = None,
    workspace: str | None = None,
    cache_usage: dict[str, int] | None = None,
    event_sequence: int | None = None,
) -> dict[str, object]:
    """Build a placeholder snapshot before an execution plane is available."""
    return runtime_state_message(
        phase="inactive",
        model_ref=model_ref,
        workspace=workspace,
        cache_usage=cache_usage,
        event_sequence=event_sequence,
    )


def plan_updated_message(plan: PlanSnapshot) -> dict[str, object]:
    return {
        "type": "plan_updated",
        "plan": plan_snapshot_to_dict(plan),
    }


def attachment_replaced_message(*, phase: str) -> dict[str, object]:
    """Tell a GUI page that another attachment owns the session."""
    return {
        "type": "attachment_replaced",
        "phase": phase,
    }


def user_turn_received_message(turn_id: str) -> dict[str, object]:
    return {
        "type": "user_turn_received",
        "turn_id": turn_id,
    }


def automation_turn_started_message(turn_id: str, text: str) -> dict[str, object]:
    return {"type": "automation_turn_started", "turn_id": turn_id, "text": text}


def job_result_turn_started_message(turn_id: str) -> dict[str, object]:
    return {"type": "job_result_turn_started", "turn_id": turn_id}


def sessions_listed_message(
    sessions: list[dict[str, object]],
) -> dict[str, object]:
    """Answer ``list_sessions`` with the Workspace's stored Sessions."""
    return {
        "type": "sessions_listed",
        "sessions": sessions,
    }


def workspaces_listed_message(workspaces: list[str]) -> dict[str, object]:
    return {"type": "workspaces_listed", "workspaces": workspaces}


def session_title_updated_message(
    session_id: str, title: str, title_source: str,
) -> dict[str, object]:
    return {
        "type": "session_title_updated", "session_id": session_id,
        "title": title, "title_source": title_source,
    }


def session_items_message(
    items: list[dict[str, object]],
) -> dict[str, object]:
    """Answer ``load_session`` with the stored conversation to render."""
    return {
        "type": "session_items",
        "items": items,
    }


def settings_snapshot_message(
    snapshot: dict[str, object],
    request_id: str | None = None,
) -> dict[str, object]:
    message: dict[str, object] = {
        "type": "settings_snapshot",
        "settings": snapshot,
    }
    if request_id is not None:
        message["request_id"] = request_id
    return message


def settings_update_failed_message(
    error: Exception,
    request_id: str | None = None,
) -> dict[str, object]:
    message: dict[str, object] = {
        "type": "settings_update_failed",
        "error": {
            "type": type(error).__name__,
            "message": str(error),
        },
    }
    if request_id is not None:
        message["request_id"] = request_id
    return message


def event_to_message(
    event: AgentEvent,
    turn_id: str,
) -> dict[str, object]:
    if isinstance(event, HookCompletedEvent):
        return {
            "type": "hook_completed", "turn_id": turn_id,
            "session_id": event.session_id, "invocation_id": event.invocation_id,
            "hook_id": event.hook_id, "event": event.event,
            "status": event.status, "decision": event.decision,
            "reason": event.reason, "duration_ms": event.duration_ms,
            "tool_call_id": event.tool_call_id,
            "job_id": event.job_id,
        }
    if isinstance(event, AssistantMessageDeltaEvent):
        return {
            "type": "assistant_delta",
            "turn_id": turn_id,
            "text": event.text,
            "model_call_index": event.model_call_index,
        }
    if isinstance(event, ReasoningDeltaEvent):
        return {"type": "reasoning_delta", "turn_id": turn_id, "text": event.text, "model_call_index": event.model_call_index}

    if isinstance(event, CompressionCompletedEvent):
        return {
            "type": "compression_completed",
            "turn_id": turn_id,
            "cache_usage": cache_usage_to_dict(event.cache_usage),
        }
    if isinstance(event, ModelCompletedEvent):
        return {
            "type": "model_completed",
            "turn_id": turn_id,
            "model_call_index": event.model_call_index,
            "usage": usage_to_dict(event.usage),
            "cache_usage": cache_usage_to_dict(event.cache_usage),
            "response_error": event.response_error,
        }

    if isinstance(event, ContextWindowEvent):
        return {
            "type": "context_window",
            "turn_id": turn_id,
            **context_window_to_dict(event.window),
        }

    if isinstance(event, AssistantMessageEvent):
        return {
            "type": "assistant_message",
            "turn_id": turn_id,
            "content": event.content,
            "timestamp_utc": format_timestamp(event.timestamp_utc),
            "model_call_index": event.model_call_index,
        }

    if isinstance(event, ToolBatchStartedEvent):
        return {
            "type": "tool_batch_started",
            "turn_id": turn_id,
            "model_call_index": event.model_call_index,
            "tool_calls": [
                tool_call.to_dict()
                for tool_call in event.tool_calls
            ],
        }

    if isinstance(event, ToolCallEvent):
        return {
            "type": "tool_call",
            "turn_id": turn_id,
            "tool_call": event.tool_call.to_dict(),
            "tool_index": event.tool_index,
            "tool_count": event.tool_count,
        }

    if isinstance(event, ToolResultEvent):
        result = event.tool_result
        # Tool output is deliberately omitted: results can be large and
        # are already offloaded to session artifacts by the normalizer.
        return {
            "type": "tool_result",
            "turn_id": turn_id,
            "tool_call_id": result.tool_call_id,
            "name": result.name,
            "ok": result.error is None,
            "error": None
            if result.error is None
            else result.error.to_dict(),
            "tool_index": event.tool_index,
            "tool_count": event.tool_count,
        }

    if isinstance(event, ToolMediaEvent):
        return {
            "type": "tool_media",
            "turn_id": turn_id,
            "present_to_user": event.present_to_user,
            "attachments": [
                {
                    "type": part.type,
                    "path": part.path,
                    "mime_type": part.mime_type,
                    "filename": part.filename,
                    "size_bytes": part.size_bytes,
                }
                for part in event.attachments
            ],
        }

    if isinstance(event, UserSteerAppliedEvent):
        return {
            "type": "user_steer_applied",
            "turn_id": turn_id,
            "steer_id": event.steer_id,
            "text": event.text,
            "timestamp_utc": format_timestamp(event.timestamp_utc),
        }

    if isinstance(event, JobStatusEvent):
        return {
            "type": "job_status",
            "turn_id": turn_id,
            "job_id": event.job_id,
            "kind": event.kind,
            "status": event.status,
            "details": event.details,
        }

    raise TypeError(f"unsupported agent event: {type(event).__name__}")
