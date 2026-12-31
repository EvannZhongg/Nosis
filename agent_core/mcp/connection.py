"""Keep each MCP transport's lifetime inside the task that opened it."""

import asyncio
import os
import ssl
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit
from urllib.request import proxy_bypass_environment

import httpx2
from mcp import ClientSession, MCPError, StdioServerParameters, types
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import TypeAdapter

from .config import McpServerConfig
from .errors import unwrap_exception_group


EVENTS_EXTENSION = "io.modelcontextprotocol/events"
EventRequest = types.Request[dict, str]
EVENT_RESULT = TypeAdapter(dict)


class NamedEventRequest(EventRequest):
    # The SDK uses this field to set the Mcp-Name transport header.
    name_param = "name"


class _EventsDispatcher(JSONRPCDispatcher):
    """Keep cursor-bearing notifications in wire order, including the last before EOF."""

    def __init__(self, read, write, notifications: asyncio.Queue) -> None:
        super().__init__(read, write)
        self.notifications = notifications
        self.stream_id = str(uuid4())

    async def send_raw_request(self, method, params, opts=None, **kwargs):
        if method == "events/stream":
            opts = {**(opts or {}), "request_id": self.stream_id}
        return await super().send_raw_request(method, params, opts, **kwargs)

    async def run(self, on_request, on_notify, on_notify_intercept=None, **kwargs):
        def intercept(method, params):
            if method.startswith("notifications/events/") and params:
                meta = params.get("_meta")
                if isinstance(meta, dict) and meta.get("io.modelcontextprotocol/subscriptionId") == self.stream_id:
                    self.notifications.put_nowait((method.rsplit("/", 1)[1], params))
                return True
            return on_notify_intercept is not None and on_notify_intercept(method, params)

        await super().run(on_request, on_notify, intercept, **kwargs)


class McpConnection:
    def __init__(self, config: McpServerConfig, workspace: Path, *,
                 events: asyncio.Queue | None = None) -> None:
        self._events = events
        self._config = config
        self._phase = "process startup (stdio)" if config.transport == "stdio" else "HTTP transport setup"
        self._ready: asyncio.Future[ClientSession] = (
            asyncio.get_running_loop().create_future()
        )
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(config, workspace))

    @asynccontextmanager
    async def startup(self) -> AsyncIterator[ClientSession]:
        """Time the transport and handshake together with tool discovery."""
        config = self._config
        timer = asyncio.timeout(config.startup_timeout_seconds)
        try:
            async with timer:
                session = await self._ready
                if self._events is None:
                    self._phase = "tool discovery (tools/list)"
                else:
                    # Event catalogue pages have their own per-request timeout.
                    timer.reschedule(None)
                    self._phase = "event discovery (events/list)"
                yield session
        except Exception as error:
            cause = unwrap_exception_group(error)
            if timer.expired():
                detail = f"startup_timeout_seconds={config.startup_timeout_seconds}"
            elif isinstance(cause, (TimeoutError, httpx2.TimeoutException)) or (
                isinstance(cause, MCPError) and cause.code == types.REQUEST_TIMEOUT
            ):
                detail = str(cause) or "request timeout"
            else:
                raise
            raise TimeoutError(
                f"MCP server '{config.identifier}' timed out during {self._phase}, {detail}"
            ) from error

    async def _run(self, config: McpServerConfig, workspace: Path) -> None:
        try:
            async with AsyncExitStack() as stack:
                if config.transport == "stdio":
                    cwd = Path(config.cwd) if config.cwd is not None else workspace
                    if not cwd.is_absolute():
                        cwd = workspace / cwd
                    parameters = StdioServerParameters(
                        command=config.command or "",
                        args=list(config.args),
                        cwd=str(cwd),
                        env={**os.environ, **config.env},
                    )
                    read, write = await stack.enter_async_context(stdio_client(parameters))
                else:
                    env = {
                        **os.environ,
                        **config.env,
                    }
                    proxy = _http_proxy(config.url or "", env)
                    cafile = env.get("SSL_CERT_FILE")
                    capath = env.get("SSL_CERT_DIR")
                    verify = (
                        ssl.create_default_context(cafile=cafile, capath=capath)
                        if cafile or capath
                        else httpx2.create_ssl_context(trust_env=False)
                    )
                    client = await stack.enter_async_context(
                        httpx2.AsyncClient(
                            headers=config.headers,
                            trust_env=False,
                            proxy=proxy,
                            verify=verify,
                        )
                    )
                    read, write = await stack.enter_async_context(
                        streamable_http_client(config.url or "", http_client=client)
                    )
                if self._events is None:
                    self._phase = "initialization handshake (initialize)"
                    session = await stack.enter_async_context(ClientSession(
                        read, write, read_timeout_seconds=float(config.call_timeout_seconds),
                    ))
                    await session.initialize()
                else:
                    self._phase = "initialization handshake (server/discover)"
                    session = await stack.enter_async_context(ClientSession(
                        dispatcher=_EventsDispatcher(read, write, self._events),
                        extensions={EVENTS_EXTENSION: {}},
                    ))
                    result = await session.discover()
                    if EVENTS_EXTENSION not in (result.capabilities.extensions or {}):
                        raise ValueError(f"{config.identifier} does not advertise MCP Events")
                self._ready.set_result(session)
                await self._stop.wait()
        except BaseException as error:
            if not self._ready.done():
                self._ready.set_exception(error)
            elif not self._stop.is_set():
                raise

    async def close(self) -> None:
        self._stop.set()
        if not self._ready.done() or self._ready.cancelled():
            self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


def _http_proxy(url: str, environment: dict[str, str]) -> str | None:
    """Read proxy settings without inheriting platform-wide defaults."""
    values = {key.lower(): value for key, value in environment.items()}
    proxies = {
        scheme: values[f"{scheme}_proxy"]
        for scheme in ("http", "https", "all", "no")
        if values.get(f"{scheme}_proxy")
    }
    parsed = urlsplit(url)
    if proxy_bypass_environment(parsed.netloc, proxies):
        return None
    return proxies.get(parsed.scheme) or proxies.get("all")
