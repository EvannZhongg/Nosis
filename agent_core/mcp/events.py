"""Process-owned MCP Events subscriptions over stdio or Streamable HTTP."""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
import threading
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from ..automation.models import Automation, McpEventTrigger
from .config import McpConfig, McpServerConfig
from .errors import exception_message, unwrap_exception_group


EventDeliveryMode = Literal["poll", "push", "webhook"]


@dataclass(frozen=True)
class WebhookInbox:
    """A deployed HTTPS receiver forwards only verified, durably accepted bodies for the given subscription ID."""

    url: str
    receive: Callable[[str], Awaitable[dict]]


# Reserve a per-automation callback and install its signing secret before the server's challenge.
WebhookReceiver = Callable[[str, str], AbstractAsyncContextManager[WebhookInbox]]


@dataclass(frozen=True)
class McpEventCapabilities:
    streaming: bool = True
    # The host supplies a receiver only for authenticated servers it can accept callbacks from.
    webhooks: Mapping[str, WebhookReceiver] = field(default_factory=dict)

    def select(self, server: McpServerConfig, offered: list[str]) -> EventDeliveryMode | None:
        if not isinstance(offered, list):
            raise ValueError("invalid MCP event descriptor")
        if (
            "webhook" in offered and server.identifier in self.webhooks
            and (server.transport == "stdio" or urlsplit(server.url or "").scheme == "https")
        ):
            return "webhook"
        if self.streaming and "push" in offered:
            return "push"
        if "poll" in offered:
            return "poll"
        return None


async def _request(session, method: str, params: dict, timeout: int | None = None) -> dict:
    from .connection import EventRequest, NamedEventRequest, EVENT_RESULT

    request = NamedEventRequest if "name" in params else EventRequest
    return await session.send_request(
        request(method=method, params=params), EVENT_RESULT,
        request_read_timeout_seconds=timeout,
    )


async def _list(session, config: McpServerConfig, capabilities: McpEventCapabilities) -> list[dict]:
    types = []
    params = {}
    while True:
        page = await _request(session, "events/list", params, config.call_timeout_seconds)
        for item in page["events"]:
            mode = capabilities.select(config, item["delivery"])
            if mode is not None:
                types.append({**item, "server": config.identifier, "delivery": mode})
        if not page.get("nextCursor"):
            return types
        params = {"cursor": page["nextCursor"]}


def _select(types: list[dict], trigger: McpEventTrigger) -> dict:
    from jsonschema import Draft202012Validator
    from referencing import Registry

    for item in types:
        if item["name"] == trigger.name:
            validator = Draft202012Validator(item["inputSchema"], registry=Registry())
            error = next(validator.iter_errors(trigger.arguments), None)
            if error:
                raise ValueError(f"invalid event arguments: {error.message}")
            return item
    raise ValueError(f"unknown or unavailable MCP event {trigger.server}/{trigger.name}")


async def _discover(config: McpServerConfig, workspace: Path, capabilities: McpEventCapabilities) -> list[dict]:
    from .connection import McpConnection

    connection = McpConnection(config, workspace, events=asyncio.Queue())
    try:
        async with connection.startup() as session:
            items = await _list(session, config, capabilities)
        # Only the event contract belongs in the model's tools. Delivery and MCP metadata stay local.
        fields = ("server", "name", "title", "description", "inputSchema", "payloadSchema")
        return [
            {key: item[key] for key in fields if key in item}
            for item in items
        ]
    finally:
        await connection.close()


async def _stream(session, queue: asyncio.Queue, params: dict, timeout: int):
    request = asyncio.create_task(_request(session, "events/stream", params))
    request.add_done_callback(lambda _: queue.put_nowait(("closed", {})))
    active = False
    try:
        while True:
            kind, data = await asyncio.wait_for(queue.get(), timeout)
            if kind == "closed":
                request.result()
                raise ConnectionError("MCP event stream closed")
            if kind == "terminated":
                raise ConnectionError(str(data["error"]))
            if kind == "active":
                active = True
                timeout = 2 * data["heartbeatMs"] / 1000
            elif kind == "error":
                yield {"error": str(data["error"])}
                continue
            elif not active or kind not in {"event", "heartbeat"}:
                continue
            yield {
                "events": [data] if kind == "event" else [],
                "cursor": data["cursor"], "truncated": data.get("truncated", False),
            }
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


async def _poll(session, params: dict, timeout: int):
    while True:
        page = await _request(session, "events/poll", {**params, "maxEvents": 16}, timeout)
        yield page
        params["cursor"] = page["cursor"]
        await asyncio.sleep(0 if page["hasMore"] else max(0.1, page["nextPollMs"] / 1000))


async def _webhook(session, params: dict, timeout: int, receiver: WebhookReceiver, key: str):
    secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    async with receiver(key, secret) as inbox:
        url = urlsplit(inbox.url)
        if url.scheme != "https" or not url.hostname or url.username is not None or url.fragment:
            raise ValueError("invalid MCP callback endpoint")
        delivery = {"mode": "webhook", "url": inbox.url, "secret": secret}
        subscribed = False
        try:
            while True:
                result = await _request(session, "events/subscribe", {**params, "delivery": delivery}, timeout)
                subscribed = True
                expires = result["refreshBefore"]
                deadline = None
                if expires is not None:
                    lifetime = (datetime.fromisoformat(expires) - datetime.now(timezone.utc)).total_seconds()
                    if lifetime <= 0:
                        raise ValueError("MCP subscription already expired")
                    deadline = asyncio.get_running_loop().time() + lifetime * 0.8
                yield {"events": [], "cursor": result["cursor"], "truncated": result["truncated"]}
                params["cursor"] = result["cursor"]
                while deadline is None or asyncio.get_running_loop().time() < deadline:
                    wait = asyncio.timeout_at(deadline)
                    try:
                        async with wait:
                            body = await inbox.receive(result["id"])
                    except TimeoutError:
                        if wait.expired():
                            break
                        raise
                    if body.get("type") == "terminated":
                        subscribed = False
                        raise ConnectionError("MCP event subscription terminated")
                    gap = body.get("type") == "gap"
                    yield {"events": [] if gap else [body], "cursor": body["cursor"], "truncated": gap}
                    params["cursor"] = body["cursor"]
        finally:
            if subscribed:
                await _request(session, "events/unsubscribe", {
                    "name": params["name"], "arguments": params["arguments"], "delivery": {"url": inbox.url},
                }, timeout)


def _disconnected(error: Exception) -> bool:
    from httpx2 import TransportError
    from mcp import MCPError, types

    cause = unwrap_exception_group(error)
    return isinstance(cause, (ConnectionError, TimeoutError, EOFError, TransportError)) or (
        isinstance(cause, MCPError) and cause.code in {types.CONNECTION_CLOSED, types.REQUEST_TIMEOUT}
    )


async def _subscribe(config: McpServerConfig, task: Automation, commit: Callable,
                     capabilities: McpEventCapabilities) -> None:
    from jsonschema import Draft202012Validator
    from referencing import Registry
    from .connection import McpConnection

    trigger = task.trigger
    assert isinstance(trigger, McpEventTrigger)
    queue = asyncio.Queue()
    connection = McpConnection(config, Path(task.workspace), events=queue)
    mode: EventDeliveryMode | None = None
    try:
        async with connection.startup() as session:
            items = await _list(session, config, capabilities)
        item = _select(items, trigger)
        validator = Draft202012Validator(item["payloadSchema"], registry=Registry())
        params = {"name": trigger.name, "arguments": trigger.arguments, "cursor": task.cursor}
        timeout = config.call_timeout_seconds
        mode = item["delivery"]
        if mode == "webhook":
            source = _webhook(session, params, timeout, capabilities.webhooks[config.identifier], task.automation_id)
        elif mode == "push":
            source = _stream(session, queue, params, timeout)
        else:
            source = _poll(session, params, timeout)
        try:
            async for page in source:
                if "error" in page:
                    if not commit([], task.cursor, error=page["error"]):
                        return
                    continue
                batch = []
                for raw in page["events"]:
                    if (raw["name"] != trigger.name or not isinstance(raw["eventId"], str)
                            or not raw["eventId"] or not isinstance(raw["timestamp"], str)
                            or not isinstance(raw["data"], dict)):
                        raise ValueError("invalid MCP event occurrence")
                    event = {k: raw[k] for k in ("eventId", "name", "timestamp", "data")}
                    if len(json.dumps(event, ensure_ascii=False).encode()) > 32768:
                        raise ValueError("MCP event exceeds 32 KiB")
                    validator.validate(event["data"])
                    batch.append(event)
                position = page["cursor"]
                if position is not None and not isinstance(position, str):
                    raise ValueError("invalid MCP event cursor")
                if not commit(batch, position, page["truncated"]):
                    return
        finally:
            await source.aclose()
    except Exception as error:
        if mode != "webhook":
            raise
        # A gateway or an RPC error can echo the callback URL and signing secret.
        failure = ConnectionError if _disconnected(error) else RuntimeError
        raise failure("MCP event subscription failed") from None
    finally:
        await connection.close()


class McpEvents:
    def __init__(self, configured: Callable[[], McpConfig], *,
                 capabilities: McpEventCapabilities | None = None) -> None:
        self._configured = configured
        self._capabilities = capabilities or McpEventCapabilities()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._watchers: set[asyncio.Task] = set()
        self._subscriptions: dict[str, tuple[McpEventTrigger, McpServerConfig, asyncio.Task]] = {}

    def _servers(self) -> dict[str, McpServerConfig]:
        config = self._configured()
        return {s.identifier: s for s in config.servers if config.enabled and s.enabled}

    def discover(self, workspace: Path, server: str | None = None) -> dict:
        servers = self._servers()
        if server is not None:
            if server not in servers:
                raise ValueError(f"MCP server is disabled or unknown: {server}")
            servers = {server: servers[server]}

        async def collect():
            return await asyncio.gather(
                *(_discover(s, workspace, self._capabilities) for s in servers.values()), return_exceptions=True,
            )

        items, errors = [], {}
        for name, result in zip(servers, asyncio.run(collect())):
            if isinstance(result, BaseException):
                errors[name] = exception_message(result)
            else:
                items.extend(result)
        return {"items": items, "errors": errors}

    def validate(self, workspace: Path, trigger: McpEventTrigger) -> None:
        result = self.discover(workspace, trigger.server)
        if result["errors"]:
            raise ValueError(result["errors"][trigger.server])
        _select(result["items"], trigger)

    def sync(self, tasks: list[Automation], receive: Callable) -> None:
        if self._loop is None:
            if not tasks:
                return
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._loop.run_forever, name="nosis-mcp-events", daemon=True)
            self._thread.start()
        self._loop.call_soon_threadsafe(self._reconcile, tasks, receive)

    def _reconcile(self, tasks: list[Automation], receive: Callable) -> None:
        config_error = None
        try:
            servers = self._servers() if tasks else {}
        except Exception as error:
            servers = {}
            config_error = exception_message(error)[:512]
        desired = {task.automation_id: task for task in tasks}
        for key, (trigger, config, subscription) in list(self._subscriptions.items()):
            # Pause and resume can both be committed between two polls.
            target = desired.get(key)
            if (target is None or target.trigger != trigger or servers.get(trigger.server) != config
                    or (subscription.done() and target.trigger_error is None)):
                subscription.cancel()
                del self._subscriptions[key]
        for key, task in desired.items():
            if key in self._subscriptions:
                continue
            config = servers.get(task.trigger.server)
            if config is None:
                detail = config_error or f"MCP server is disabled or unknown: {task.trigger.server}"
                if task.trigger_error != detail:
                    receive(task, [], task.cursor, error=detail)
                continue
            config = replace(config, headers=config.headers.copy(), env=config.env.copy())
            watcher = asyncio.create_task(self._watch(config, replace(task), receive))
            self._subscriptions[key] = task.trigger, config, watcher
            self._watchers.add(watcher)
            watcher.add_done_callback(self._watchers.discard)

    async def _watch(self, config: McpServerConfig, task: Automation, receive: Callable) -> None:
        watcher = asyncio.current_task()
        assert watcher is not None
        delay = 1

        def commit(events: list[dict], cursor: str | None, truncated=False, error=None) -> bool:
            nonlocal delay
            # A cancelled transport may still deliver a final page or an unsubscribe error.
            if watcher.cancelling() or not receive(task, events, cursor, truncated, error=error):
                return False
            if error is None:
                task.cursor = cursor
                delay = 1
            return True

        while True:
            try:
                await _subscribe(config, task, commit, self._capabilities)
                return
            except Exception as error:
                detail = exception_message(error)[:512]
                if not commit([], task.cursor, error=detail) or not _disconnected(error):
                    return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    def close(self) -> None:
        if self._loop is None:
            return

        async def stop():
            tasks = tuple(self._watchers)
            for task in tasks:
                # A second cancellation can interrupt the stream's cancellation frame and transport cleanup.
                if not task.cancelling():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._subscriptions.clear()

        asyncio.run_coroutine_threadsafe(stop(), self._loop).result()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()
        self._loop = None
