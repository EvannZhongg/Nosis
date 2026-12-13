from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, TypeAlias

from .config import AgentConfig
from .cancellation import CancellationIncompleteError
from .context_manager import ContextManager, ContextWindow, ContextWindowExceededError
from .llm import (
    AuxiliaryModelCall,
    LLMProvider,
    LLMRequest,
    with_generation_limit,
)
from .session import Session, TurnSource
from .content import AttachmentPart
from .errors import ProviderError, ProviderProtocolError, runtime_error_info
from .tool_result import ToolResultNormalizer
from .tool_batch import ToolBatchExecutor
from .tools import ToolCall, ToolExecutionContext, ToolResult, ToolSet
from .turn_control import AgentCancelled, TurnControl, UserSteer
from .loop_policy import ToolCallRepetitionGuard, TurnContinuationPolicy
from .memory import MemoryContext
from .usage import CacheUsage, TokenUsage
from .hooks import (
    HookCompletedEvent, HookRejectedError, append_hook_feedback, turn_execution_summary,
)


@dataclass(frozen=True)
class AgentRunResult:
    """Final answer from a completed Agent turn.

    ``usage`` is from the last ordinary model call that produced ``content``,
    not the total across the turn's tool loop. Per-call usage is journaled
    and emitted via ``ModelCompletedEvent``. Cumulative session cache
    statistics are available in ``Session.cache_usage``.
    """

    content: str
    usage: TokenUsage | None = None


@dataclass(frozen=True)
class AssistantMessageDeltaEvent:
    text: str
    model_call_index: int

@dataclass(frozen=True)
class ReasoningDeltaEvent:
    text: str
    model_call_index: int


@dataclass(frozen=True)
class AssistantMessageEvent:
    content: str
    timestamp_utc: datetime
    model_call_index: int


@dataclass(frozen=True)
class ModelCompletedEvent:
    model_call_index: int
    usage: TokenUsage | None
    cache_usage: CacheUsage | None
    response_error: str | None


@dataclass(frozen=True)
class CompressionCompletedEvent:
    cache_usage: CacheUsage | None


@dataclass(frozen=True)
class UnitCompletedEvent:
    """An assistant response and its optional Tool batch are durable."""

    start: int
    end: int


@dataclass(frozen=True)
class ToolBatchStartedEvent:
    model_call_index: int
    tool_calls: tuple[ToolCall, ...]


@dataclass(frozen=True)
class ToolCallEvent:
    tool_call: ToolCall
    tool_index: int
    tool_count: int


@dataclass(frozen=True)
class ToolResultEvent:
    tool_result: ToolResult
    tool_index: int
    tool_count: int


@dataclass(frozen=True)
class ToolMediaEvent:
    """Tool attachments for model observation or explicit user delivery."""

    attachments: tuple[AttachmentPart, ...]
    present_to_user: bool = False


@dataclass(frozen=True)
class ContextWindowEvent:
    window: ContextWindow


@dataclass(frozen=True)
class UserSteerAppliedEvent:
    steer_id: str
    text: str
    timestamp_utc: datetime


@dataclass(frozen=True)
class JobStatusEvent:
    job_id: str
    kind: str
    status: str
    details: dict[str, str]


AgentEvent: TypeAlias = (
    AssistantMessageDeltaEvent
    | ReasoningDeltaEvent
    | AssistantMessageEvent
    | ModelCompletedEvent
    | CompressionCompletedEvent
    | UnitCompletedEvent
    | ToolBatchStartedEvent
    | ToolCallEvent
    | ToolResultEvent
    | ToolMediaEvent
    | ContextWindowEvent
    | UserSteerAppliedEvent
    | JobStatusEvent
    | HookCompletedEvent
)


class Agent:
    """One conversation loop over one Session and one ToolSet.

    An Agent owns nothing shared: its ToolSet is a view of the Runtime's
    catalog, and its context carries the Runtime dependencies that the
    tools need.
    """

    def __init__(
        self,
        provider: LLMProvider,
        session: Session,
        system_prompt: str,
        consolidator_prompt: str,
        config: AgentConfig,
        tools: ToolSet,
        context: ToolExecutionContext,
        now: Callable[[], datetime] | None = None,
        memory_context: MemoryContext | None = None,
    ) -> None:
        self._provider = provider
        self._session = session
        self._config = config
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._tools = tools
        self._execution_context = context
        tool_result_normalizer = ToolResultNormalizer(
            context.workspace,
            session.session_id,
            sessions_directory=context.sessions_directory,
            artifact_directory=context.artifact_directory,
        )
        if context.jobs is not None:
            context.jobs.set_result_normalizer(tool_result_normalizer)
        self._tool_batch_executor = ToolBatchExecutor(
            tools=tools,
            session=session,
            result_normalizer=tool_result_normalizer,
            now=self._now,
        )
        self._context = ContextManager(
            provider=provider,
            session=session,
            system_prompt=system_prompt,
            consolidator_prompt=consolidator_prompt,
            memory_context=memory_context,
            jobs=context.jobs,
            config=config,
            media_root=context.workspace.path,
        )

    def build_request(self, turn_control: TurnControl | None = None) -> LLMRequest:
        return self._context.build_request(self._tools.definitions_for(turn_control))

    def context_window(self, turn_control: TurnControl | None = None) -> ContextWindow:
        request = self.build_request(turn_control)
        return self._context.window(self._context.measure_input_tokens(request).tokens)

    def run(
        self,
        user_input: str | None,
        on_event: Callable[[AgentEvent], None] | None = None,
        attachments: tuple[AttachmentPart, ...] = (),
        turn_id: str | None = None,
        turn_control: TurnControl | None = None,
        input_source: TurnSource = "user",
    ) -> AgentRunResult:
        jobs = self._execution_context.jobs
        if jobs is not None:
            jobs.ensure_available()
        if input_source == "job_result":
            if user_input is not None or attachments:
                raise ValueError("a result turn cannot include user input")
            if jobs is None or not self._session.pending_job_results():
                raise ValueError("a result turn requires pending job results")
        elif user_input is None:
            raise ValueError("a text turn requires input")
        try:
            result = self._run(
                user_input,
                on_event,
                attachments,
                turn_id,
                turn_control,
                input_source,
            )
        except (KeyboardInterrupt, AgentCancelled):
            self._session.finish_turn("cancelled")
            raise
        except Exception as error:
            if isinstance(error, CancellationIncompleteError) and self._execution_context.jobs is not None:
                self._execution_context.jobs.invalidate(error)
            self._session.finish_turn(
                "failed",
                error=runtime_error_info(error),
            )
            raise
        except BaseException as error:
            self._session.finish_turn(
                "interrupted",
                error=runtime_error_info(error),
            )
            raise
        self._session.finish_turn("completed")
        return result

    def _run(
        self,
        user_input: str | None,
        on_event: Callable[[AgentEvent], None] | None = None,
        attachments: tuple[AttachmentPart, ...] = (),
        turn_id: str | None = None,
        turn_control: TurnControl | None = None,
        input_source: TurnSource = "user",
    ) -> AgentRunResult:
        turn_id = self._session.begin_turn(
            turn_id, source=input_source,
            interactive=turn_control is None or turn_control.interactive,
        )
        model_call_index = 0
        stop_continuations = 0
        empty_response_retries = 0

        def check_input(text: str, source: str) -> tuple[str, ...]:
            hook = self._tools.run_hooks("InputSubmitted", {
                "input": {"text": text, "source": source},
            }, turn_control)
            if hook.decision == "deny":
                self._session.record_hook("input_rejected", {
                    "input": {"text": text, "source": source}, "reason": hook.reason,
                })
                raise HookRejectedError(hook.reason)
            return hook.feedback

        jobs = self._execution_context.jobs
        repetition = ToolCallRepetitionGuard(self._config.max_same_tool_calls)
        continuation = TurnContinuationPolicy(
            turn_control, repetition,
            apply_jobs=lambda: (
                jobs.drain_terminal_state(self._now().astimezone(timezone.utc))
                if jobs is not None else False
            ),
            append_steers=lambda steers: _append_steering(
                self._session, steers, self._now, on_event, check_input,
            ),
        )

        def check_execution() -> None:
            continuation.raise_if_cancelled()
            if self._execution_context.jobs is not None:
                self._execution_context.jobs.ensure_available()

        def on_compression_call(_call: AuxiliaryModelCall) -> None:
            if on_event is not None:
                on_event(CompressionCompletedEvent(self._session.cache_usage))

        if user_input is not None:
            request_timestamp_utc = self._now().astimezone(timezone.utc)
            input_feedback = check_input(user_input, input_source)
            self._session.add_item(
                "user",
                user_input,
                timestamp_utc=request_timestamp_utc,
                attachments=attachments,
            )
            append_hook_feedback(self._session, input_feedback)
        while True:
            check_execution()
            continuation.apply_jobs()
            request = self.build_request(turn_control)
            token_estimate = self._context.measure_input_tokens(request)
            input_tokens = token_estimate.tokens
            if on_event is not None:
                on_event(ContextWindowEvent(self._context.window(input_tokens)))
            if self._context.should_archive(input_tokens):
                self._context.archive(request, check_execution, on_compression_call)
                continuation.apply_steering()
                continue
            if input_tokens > self._context.hard_limit:
                raise ContextWindowExceededError(
                    input_tokens=input_tokens,
                    max_context_tokens=self._provider.max_context_tokens,
                    output_reserve_tokens=(
                        self._config.output_reserve_tokens
                    ),
                )
            request = with_generation_limit(
                request,
                self._provider,
                self._config.max_generation_tokens,
            )
            model_call_index += 1

            def on_text_delta(
                text: str,
                model_call_index: int = model_call_index,
            ) -> None:
                if on_event is not None:
                    on_event(
                        AssistantMessageDeltaEvent(
                            text=text,
                            model_call_index=model_call_index,
                        )
                    )

            def on_reasoning_delta(text: str, model_call_index: int = model_call_index) -> None:
                if on_event is not None:
                    on_event(ReasoningDeltaEvent(text=text, model_call_index=model_call_index))

            try:
                response = self._provider.stream_cancellable(
                    request,
                    on_text_delta,
                    on_reasoning_delta,
                    check_execution,
                )
            except ProviderError as error:
                raise type(error)(
                    str(error),
                    details={
                        **error.details,
                        "model_call_index": model_call_index,
                    },
                ) from error
            response_error = None
            if response.finish_reason == "tool_calls" and not response.tool_calls:
                response_error = "missing_tool_calls"
            elif not response.tool_calls and not (response.content and response.content.strip()):
                response_error = "empty_response"
            attempt = empty_response_retries + 1
            self._session.model_completed(
                model_call_index,
                response=response,
                attempt=attempt,
                response_error=response_error,
                input_token_anchor=token_estimate.anchor(response.usage),
            )
            if on_event is not None:
                on_event(ModelCompletedEvent(
                    model_call_index, response.usage, self._session.cache_usage, response_error,
                ))
            check_execution()

            if response_error is not None:
                if (
                    response_error == "empty_response"
                    and response.finish_reason == "stop"
                    and empty_response_retries == 0
                ):
                    empty_response_retries += 1
                    continuation.apply_steering()
                    continue
                raise ProviderProtocolError(
                    f"LLM response is invalid: {response_error} (attempt {attempt})",
                    details={
                        "phase": "response_validation", "reason": response_error,
                        "model": self._provider.model_name,
                        "model_call_index": model_call_index,
                        "finish_reason": response.finish_reason,
                        "attempt": attempt,
                        "content_length": response.content_length,
                        "reasoning_length": response.reasoning_length,
                    },
                )
            empty_response_retries = 0

            if response.tool_calls:
                repetition.check(response.tool_calls)

                unit_start = len(self._session.items)
                assistant_timestamp_utc = self._now().astimezone(timezone.utc)
                self._session.add_item(
                    role="assistant",
                    content=response.content,
                    timestamp_utc=assistant_timestamp_utc,
                    tool_calls=response.tool_calls,
                    reasoning=response.reasoning,
                    provider_data=response.provider_data,
                )
                if response.content and on_event is not None:
                    on_event(
                        AssistantMessageEvent(
                            content=response.content,
                            timestamp_utc=assistant_timestamp_utc,
                            model_call_index=model_call_index,
                        )
                    )
                if on_event is not None:
                    on_event(
                        ToolBatchStartedEvent(
                            model_call_index=model_call_index,
                            tool_calls=response.tool_calls,
                        )
                    )

                def emit_call(
                    call: ToolCall,
                    index: int,
                    tool_count: int,
                ) -> None:
                    if on_event is not None:
                        on_event(
                            ToolCallEvent(
                                tool_call=call,
                                tool_index=index,
                                tool_count=tool_count,
                            )
                        )

                def emit_result(
                    result: ToolResult,
                    index: int,
                    tool_count: int,
                ) -> None:
                    if on_event is not None:
                        on_event(
                            ToolResultEvent(
                                tool_result=result,
                                tool_index=index,
                                tool_count=tool_count,
                            )
                        )

                def emit_media(media: tuple[AttachmentPart, ...], present_to_user: bool) -> None:
                    if on_event is not None:
                        on_event(ToolMediaEvent(attachments=media, present_to_user=present_to_user))

                self._tool_batch_executor.execute(
                    response.tool_calls,
                    turn_id=turn_id,
                    turn_control=turn_control,
                    on_call=emit_call,
                    on_result=emit_result,
                    on_media=emit_media,
                )
                if on_event is not None:
                    on_event(UnitCompletedEvent(unit_start, len(self._session.items)))
                check_execution()
                continuation.apply_jobs()
                continuation.apply_steering()
                continue

            response_timestamp_utc = self._now().astimezone(timezone.utc)
            unit_start = len(self._session.items)
            self._session.add_item(
                "assistant",
                response.content,
                timestamp_utc=response_timestamp_utc,
                reasoning=response.reasoning,
                provider_data=response.provider_data,
            )
            if on_event is not None:
                on_event(
                    AssistantMessageEvent(
                        content=response.content,
                        timestamp_utc=response_timestamp_utc,
                        model_call_index=model_call_index,
                    )
                )
                on_event(ContextWindowEvent(self.context_window(turn_control)))
                on_event(UnitCompletedEvent(unit_start, len(self._session.items)))
            def before_finish() -> bool:
                nonlocal stop_continuations
                hooks = self._execution_context.hooks
                if not hooks or not any(hook.event == "Stop" for hook in hooks.definitions):
                    return False
                hook = self._tools.run_hooks("Stop", {
                    "response": response.content,
                    "correction_attempt": stop_continuations,
                    "executions": turn_execution_summary(self._session),
                }, turn_control)
                if hook.decision == "continue":
                    if stop_continuations >= 1:
                        raise HookRejectedError("Completion still rejected after hook correction: " + "\n".join(hook.feedback))
                    stop_continuations += 1
                    append_hook_feedback(self._session, hook.feedback)
                    return True
                append_hook_feedback(self._session, hook.feedback)
                return False

            if continuation.after_response(
                before_finish=before_finish,
            ):
                continue
            return AgentRunResult(content=response.content, usage=response.usage)


def _append_steering(
    session: Session,
    steers: tuple[UserSteer, ...],
    now: Callable[[], datetime],
    on_event: Callable[[AgentEvent], None] | None,
    check_input: Callable[[str, str], tuple[str, ...]],
) -> None:
    for steer in steers:
        feedback = check_input(steer.text, "steering")
        timestamp_utc = now().astimezone(timezone.utc)
        session.add_item(
            "user",
            steer.text,
            timestamp_utc=timestamp_utc,
            user_source="steering",
        )
        append_hook_feedback(session, feedback)
        if on_event is not None:
            on_event(
                UserSteerAppliedEvent(
                    steer_id=steer.steer_id,
                    text=steer.text,
                    timestamp_utc=timestamp_utc,
                )
            )
