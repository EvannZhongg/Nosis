"""Stored sessions and live bridge WebSocket endpoints."""

import asyncio
import json
from pathlib import Path
from threading import Event
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse

from agent_core import JsonlSessionStore, message_to_dict, plan_snapshot_to_dict
from agent_core.usage import cache_usage_to_dict
from agent_runtime.settings import SettingsStore
from interfaces.bridge.managed_workspaces import (
    delete_scratch_workspace,
    is_scratch_workspace,
)
from interfaces.bridge.protocol import (
    attachment_replaced_message,
    inactive_runtime_state,
    session_open_failed_message,
)

from interfaces.session_host import (
    SessionAttachment,
    ActiveSessionRegistry,
    SessionRunningError,
)
from .workspace import WorkspaceResolver


# Messages the browser may forward to the bridge verbatim. ``open_session``
# is excluded because the server owns the Workspace and model selection.
RELAYED_MESSAGE_TYPES = frozenset(
    {
        "user_turn",
        "user_steer",
        "approval_response",
        "permission_set",
        "model_set",
        "workspace_set",
        "runtime_refresh",
        "user_question_response",
        "user_question_cancel",
    }
)


def create_sessions_router(
    resolver: WorkspaceResolver,
    store: JsonlSessionStore,
    settings: SettingsStore,
    active_sessions: ActiveSessionRegistry,
    *,
    host: str,
) -> APIRouter:
    router = APIRouter()
    search_slots = asyncio.Semaphore(2)

    @router.get("/api/active-sessions")
    async def list_active_sessions() -> list[dict[str, object]]:
        result = []
        for runtime in await active_sessions.list_attachable():
            result.append(
                {
                    "session_id": runtime.session_id,
                    **runtime.state,
                    **runtime.transcript,
                    "editable_user_messages": await asyncio.to_thread(
                        store.editable_user_messages, runtime.session_id
                    ),
                }
            )
        return result

    @router.get("/api/sessions")
    def list_sessions() -> list[dict[str, object]]:
        return [
            {
                **group,
                **(
                    {"scratch": True}
                    if is_scratch_workspace(str(group["workspace"]))
                    else {}
                ),
            }
            for group in store.list_sessions()
        ]

    @router.get("/api/session-list/stream")
    async def stream_sessions(request: Request) -> StreamingResponse:
        async def snapshots():
            previous = None
            while not request.app.state.stopping:
                changed = active_sessions.session_list_changed
                groups = await asyncio.to_thread(list_sessions)
                running = [
                    session.session_id for session in await active_sessions.list_attachable()
                    if session.running and session.turn_id is not None
                ]
                if changed.is_set():
                    continue
                snapshot = {"groups": groups, "running": running}
                if snapshot != previous:
                    yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                    previous = snapshot
                await changed.wait()

        return StreamingResponse(
            snapshots(), media_type="text/event-stream", headers={"Cache-Control": "no-store"},
        )

    @router.get("/api/sessions/search")
    async def search_sessions(
        request: Request,
        q: str = Query(min_length=1, max_length=200),
        limit: int = Query(ge=1, le=100),
        per_session_limit: int = Query(ge=1, le=100),
    ) -> dict[str, object]:
        stopped = Event()

        async def scan() -> list[dict[str, object]]:
            async with search_slots:
                if stopped.is_set():
                    return []
                worker = asyncio.create_task(asyncio.to_thread(
                    store.search_messages, q, limit=limit + 1,
                    per_session_limit=per_session_limit, should_cancel=stopped.is_set,
                ))
                try:
                    return await asyncio.shield(worker)
                except asyncio.CancelledError:
                    stopped.set()
                    # Keep the slot until the thread has actually stopped.
                    await worker
                    raise

        async def wait_for_disconnect() -> None:
            while (await request.receive())["type"] != "http.disconnect":
                pass
            stopped.set()

        search_task = asyncio.create_task(scan())
        disconnect_task = asyncio.create_task(wait_for_disconnect())
        try:
            done, _ = await asyncio.wait(
                (search_task, disconnect_task), return_when=asyncio.FIRST_COMPLETED,
            )
            if disconnect_task in done:
                raise HTTPException(status_code=499, detail="Client disconnected")
            matches = search_task.result()
        finally:
            stopped.set()
            search_task.cancel()
            disconnect_task.cancel()
            await asyncio.shield(asyncio.gather(search_task, disconnect_task, return_exceptions=True))
        results = []
        for match in matches[:limit]:
            text = match["text"]
            start = max(0, match["match_start"] - 60)
            end = min(len(text), max(start + 180, match["match_end"]))
            results.append({
                **{key: value for key, value in match.items() if key != "text"},
                "snippet": text[start:end],
                # Browser string offsets count UTF-16 code units.
                "match_start": len(text[start:match["match_start"]].encode("utf-16-le")) // 2,
                "match_end": len(text[start:match["match_end"]].encode("utf-16-le")) // 2,
                "prefix_omitted": start > 0,
                "suffix_omitted": end < len(text),
                "scratch": is_scratch_workspace(str(match["workspace"])),
            })
        return {"matches": results, "has_more": len(matches) > limit}

    @router.get("/api/sessions/{session_id}")
    async def get_session(session_id: str) -> object:
        try:
            runtime = await active_sessions.get(session_id)
            if runtime is not None and runtime.attachable:
                return {
                    "session_id": runtime.session_id,
                    **runtime.state,
                    **runtime.transcript,
                    "editable_user_messages": await asyncio.to_thread(
                        store.editable_user_messages, runtime.session_id
                    ),
                }
            session = await asyncio.to_thread(store.load, session_id, recover=True)
            return jsonable_encoder(
                {
                    "session_id": session.session_id,
                    "items": [
                        message_to_dict(item, include_provider_data=False)
                        for item in session.items
                    ],
                    "workspace": session.workspace,
                    "model_ref": store.model_ref_for(session.session_id),
                    "permission_preset": session.permission_preset.value,
                    "context_window": None,
                    "cache_usage": cache_usage_to_dict(session.cache_usage),
                    "event_sequence": 0,
                    "plan": (
                        plan_snapshot_to_dict(session.plan)
                        if session.plan is not None
                        else None
                    ),
                    "editable_user_messages": store.editable_user_messages(
                        session
                    ),
                }
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @router.post("/api/sessions/{session_id}/fork", status_code=201)
    async def fork_session(
        session_id: str,
        payload: dict[str, object],
    ) -> object:
        anchor_id = payload.get("anchor_id")
        if not isinstance(anchor_id, str) or not anchor_id:
            raise HTTPException(status_code=400, detail="编辑锚点无效。")
        runtime = await active_sessions.get(session_id)
        if runtime is not None and runtime.running:
            raise HTTPException(status_code=409, detail="会话正在运行。")

        def fork_response() -> JSONResponse:
            forked = store.fork_session(
                session_id,
                str(uuid4()),
                anchor_id,
            )
            return JSONResponse(status_code=201, content=jsonable_encoder(
                {
                    "session_id": forked.session_id,
                    "items": [
                        message_to_dict(item, include_provider_data=False)
                        for item in forked.items
                    ],
                    "workspace": forked.workspace,
                    "model_ref": store.model_ref_for(forked.session_id),
                    "permission_preset": forked.permission_preset.value,
                    "context_window": None,
                    "event_sequence": 0,
                    "plan": (
                        plan_snapshot_to_dict(forked.plan)
                        if forked.plan is not None
                        else None
                    ),
                    "editable_user_messages": store.editable_user_messages(
                        forked
                    ),
                }
            ))

        try:
            response = await asyncio.to_thread(fork_response)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        active_sessions.notify_session_list_changed()
        return response

    @router.delete("/api/active-sessions/{session_id}")
    async def release_active_session(
        session_id: str,
        model_ref: str | None = None,
        attachment_id: str | None = None,
    ) -> dict[str, bool]:
        try:
            released = await active_sessions.release_idle(
                session_id,
                model_ref=model_ref,
                attachment_id=attachment_id,
            )
        except SessionRunningError as error:
            raise HTTPException(
                status_code=409,
                detail="会话正在运行。",
            ) from error
        return {"released": released}

    @router.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, bool]:
        try:
            try:
                await active_sessions.release_idle(session_id)
            except SessionRunningError as error:
                raise HTTPException(
                    status_code=409,
                    detail="会话正在运行。",
                ) from error
            workspace_path = store.workspace_for(session_id)
            # A scratch workspace can hold several Sessions; it is removed
            # before its last Session so cleanup failures keep the association.
            if (
                workspace_path is not None
                and not any(
                    summary["session_id"] != session_id
                    for summary in store.list_workspace_sessions(workspace_path)
                )
            ):
                delete_scratch_workspace(workspace_path)
            deleted = store.delete_session(session_id)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except OSError as error:
            raise HTTPException(
                status_code=500, detail=f"删除会话或工作区失败：{error}",
            ) from error
        if not deleted:
            raise HTTPException(status_code=404, detail="会话不存在。")
        active_sessions.notify_session_list_changed()
        return {"deleted": True}

    @router.websocket("/api/session")
    async def run_session(websocket: WebSocket) -> None:
        # A page served from elsewhere must not be able to drive the agent.
        origin = websocket.headers.get("origin")
        allowed_origins = {
            f"http://{websocket.headers.get('host')}",
            f"http://{host}:5173",
            "http://localhost:5173",
        }
        if origin is not None and origin not in allowed_origins:
            await websocket.close(code=1008)
            return

        await websocket.accept()
        try:
            opening = await websocket.receive_json()
            opening_session_id = (
                opening.get("session_id") if isinstance(opening, dict) else None
            )
            if opening_session_id is not None and not isinstance(
                opening_session_id,
                str,
            ):
                opening_session_id = None
            requested_workspace = (
                opening.get("workspace") if isinstance(opening, dict) else None
            )
            bound_workspace = (
                await asyncio.to_thread(store.workspace_for, opening_session_id)
                if opening_session_id
                else None
            )
            workspace_path = (
                Path(requested_workspace)
                if bound_workspace is None
                and isinstance(requested_workspace, str)
                and requested_workspace
                else await asyncio.to_thread(resolver.path_for_session, opening_session_id)
            )
            _, models = settings.model_options()
            opening_message = _open_session_message(opening, models)
        except WebSocketDisconnect:
            return
        except (TypeError, ValueError) as error:
            await _send_protocol_error(websocket, str(error))
            return

        attach_only = opening.get("attach_only") is True
        attachment_id = opening.get("attachment_id")
        if not isinstance(attachment_id, str) or not attachment_id:
            await _send_protocol_error(
                websocket,
                "'attachment_id' must be a non-empty string",
            )
            return
        takeover = opening.get("takeover") is True
        after_event = opening.get("after_event", 0)
        if (
            not isinstance(after_event, int)
            or isinstance(after_event, bool)
            or after_event < 0
        ):
            await _send_protocol_error(
                websocket,
                "'after_event' must be a non-negative integer",
            )
            return
        try:
            runtime, created = await active_sessions.open_or_attach(
                opening_message["session_id"],
                opening_message,
                workspace_path,
                attach_only=attach_only,
            )
        except (OSError, ValueError) as error:
            await websocket.send_json(session_open_failed_message(opening_session_id, error))
            await websocket.close()
            return
        if runtime is None:
            stored_session = (
                await asyncio.to_thread(store.load, opening_session_id, recover=False)
                if opening_session_id and await asyncio.to_thread(store.has_journal, opening_session_id)
                else None
            )
            await websocket.send_json(
                inactive_runtime_state(
                    cache_usage=cache_usage_to_dict(stored_session.cache_usage)
                    if stored_session is not None else None,
                    event_sequence=0,
                )
            )
            await websocket.close()
            return
        attachment = await active_sessions.subscribe(
            runtime, attachment_id, created=created, after_event=after_event, takeover=takeover,
        )
        if attachment is None:
            await websocket.send_json(attachment_replaced_message(phase=runtime.state["phase"]))
            await websocket.close()
            return
        try:
            if await attachment.replay(websocket.send_json):
                await _relay(websocket, attachment)
            else:
                await websocket.close()
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            await asyncio.shield(attachment.close())

    return router


async def _send_protocol_error(websocket: WebSocket, message: str) -> None:
    await websocket.send_json(
        {
            "type": "fatal",
            "error": {
                "type": "ProtocolError",
                "message": message,
                "details": {},
            },
        }
    )
    await websocket.close()


def _open_session_message(
    opening: object,
    models: dict[str, str],
) -> dict[str, object]:
    """Build the bridge's session-open command from the browser's choice."""
    if not isinstance(opening, dict) or opening.get("type") != "open_session":
        raise ValueError("first message must be 'open_session'")

    session_id = opening.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("'session_id' must be a non-empty string")

    model_ref = opening.get("model_ref")
    if model_ref is not None and (not isinstance(model_ref, str) or model_ref not in models):
        raise ValueError("请选择已配置的模型。")

    return {
        "type": "open_session",
        "session_id": session_id,
        "model_ref": model_ref,
    }


async def _relay(websocket: WebSocket, attachment: SessionAttachment) -> None:
    """Pump the WebSocket side of a Session subscription."""

    async def browser_to_bridge() -> None:
        while True:
            message = await websocket.receive_json()
            if isinstance(message, dict) and (
                message.get("type") == "cancel" or message.get("type") in RELAYED_MESSAGE_TYPES
            ):
                attachment.send(message)

    tasks = [
        asyncio.create_task(browser_to_bridge()),
        asyncio.create_task(attachment.relay(websocket.send_json)),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled():
                error = task.exception()
                if error is not None and not isinstance(error, (WebSocketDisconnect, json.JSONDecodeError)):
                    raise error
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
