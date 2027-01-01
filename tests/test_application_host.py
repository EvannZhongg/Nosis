import asyncio
import builtins
import errno
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

try:
    from fastapi.testclient import TestClient
except ModuleNotFoundError:  # pragma: no cover - exercised without [server]
    TestClient = None

from agent_core import JsonlSessionStore, Session, Workspace
from agent_runtime.settings import SettingsStore
from interfaces import application_host
from interfaces.application_host import ApplicationHost, application_lock


class ApplicationHostCommandTest(unittest.TestCase):
    def test_server_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for arguments, http in (([], True), (["--no-http"], False)):
                with self.subTest(http=http), patch.object(
                    application_host, "run_application_host",
                ) as launch:
                    application_host.main([
                        "--workspace", str(root), "--config-directory", str(root), *arguments,
                    ])
                    launch.assert_called_once_with(root, root, http=http)

    def test_error_interrupt_and_signal_restoration(self):
        previous = signal.getsignal(signal.SIGTERM)
        with patch.object(application_host, "run_application_host", side_effect=KeyboardInterrupt):
            application_host.main([])
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        with patch.object(application_host, "run_application_host", side_effect=RuntimeError("failed")):
            with self.assertRaisesRegex(SystemExit, "Failed to start Nosis server: failed"):
                application_host.main([])
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_initializes_configuration_before_serving(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config"
            with (
                patch.object(ApplicationHost, "serve", new_callable=AsyncMock) as serve,
                patch("builtins.print"),
            ):
                application_host.run_application_host(root, config, http=False)
            serve.assert_awaited_once_with(http=False)
            self.assertTrue((config / "provider_config.json").is_file())
            self.assertTrue((config / "im_channels.json").is_file())
            with application_lock(config):
                pass

    def test_duplicate_is_rejected_before_initialization_or_adapter_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                application_lock(root),
                patch.object(application_host, "initialize_config_directory") as initialize,
                patch.object(application_host, "ApplicationHost") as host,
            ):
                with self.assertRaises(SystemExit) as failure:
                    application_host.main([
                        "--workspace", str(root), "--config-directory", str(root), "--no-http",
                    ])
                self.assertEqual(
                    str(failure.exception),
                    f"Failed to start Nosis server: already running for config directory: {root.resolve()}",
                )
                initialize.assert_not_called()
                host.assert_not_called()

    def test_headless_process_rejects_duplicate_and_shuts_down_on_signal(self):
        code = """
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from interfaces.application_host import main

root = Path(sys.argv[1])
def record(name):
    with (root / "closed").open("a") as file:
        file.write(name + "\\n")
registry = Mock(start=AsyncMock(), close_all=AsyncMock(side_effect=lambda: record("bridge")))
mobile = Mock(start=AsyncMock(side_effect=lambda: print("ready", flush=True)),
              close=AsyncMock(side_effect=lambda: record("im")))
with patch("interfaces.application_host.ActiveSessionRegistry", return_value=registry), \
     patch("interfaces.application_host.MobileService", return_value=mobile):
    main(["--workspace", str(root), "--config-directory", str(root / "config"), "--no-http"])
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = subprocess.Popen(
                [sys.executable, "-u", "-c", code, str(root)],
                cwd=Path(__file__).resolve().parents[1],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
            try:
                self.assertTrue(process.stdout.readline().startswith(b"Workspace:"))
                self.assertEqual(process.stdout.readline().strip(), b"ready")
                duplicate = subprocess.run([
                    sys.executable, "-m", "interfaces.application_host", "--no-http",
                    "--workspace", str(root), "--config-directory", str(root / "config"),
                ], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
                self.assertNotEqual(duplicate.returncode, 0)
                self.assertIn("already running", duplicate.stderr)
                process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
                _, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, stderr)
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=10)
            self.assertEqual((root / "closed").read_text().splitlines(), ["im", "bridge"])
            with application_lock(root / "config"):
                pass


class ApplicationLockTest(unittest.TestCase):
    def test_config_directories_are_independent_and_lock_is_released_on_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "stop"):
                with application_lock(root / "a"), application_lock(root / "b"):
                    with self.assertRaisesRegex(RuntimeError, "already running"):
                        with application_lock(root / "a"):
                            self.fail("duplicate acquired the lock")
                    raise ValueError("stop")
            with application_lock(root / "a"):
                pass

    def test_cross_process_lock_and_release_after_process_exit(self):
        code = """
import sys, time
from pathlib import Path
from interfaces.application_host import application_lock
with application_lock(Path(sys.argv[1])):
    print("locked", flush=True)
    time.sleep(60)
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = subprocess.Popen(
                [sys.executable, "-u", "-c", code, str(root)],
                cwd=Path(__file__).resolve().parents[1],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                self.assertEqual(process.stdout.readline().strip(), b"locked")
                with self.assertRaisesRegex(RuntimeError, "already running"):
                    with application_lock(root):
                        self.fail("another process acquired the lock")
            finally:
                process.kill()
                process.communicate(timeout=10)
            self.assertTrue((root / "server.lock").is_file())
            with application_lock(root):
                pass

    def test_headless_host_does_not_import_http_dependencies(self):
        code = """
import asyncio, builtins, tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

original_import = builtins.__import__
def guarded_import(name, *args, **kwargs):
    if name.split(".")[0] in {"fastapi", "starlette", "uvicorn", "websockets", "wsproto"}:
        raise AssertionError("HTTP dependency imported: " + name)
    return original_import(name, *args, **kwargs)
builtins.__import__ = guarded_import

from interfaces.application_host import ApplicationHost
from agent_core import JsonlSessionStore, Workspace
from agent_runtime.settings import SettingsStore

async def check(root):
    ready = asyncio.Event()
    mobile = Mock(start=AsyncMock(side_effect=ready.set), close=AsyncMock())
    registry = Mock(start=AsyncMock(), close_all=AsyncMock())
    with patch("interfaces.application_host.ActiveSessionRegistry", return_value=registry), \
         patch("interfaces.application_host.MobileService", return_value=mobile):
        host = ApplicationHost(Workspace(root), JsonlSessionStore(root / "sessions"), SettingsStore(root))
        task = asyncio.create_task(host.serve(http=False))
        await asyncio.wait_for(ready.wait(), 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        registry.start.assert_awaited_once()
        registry.close_all.assert_awaited_once()
        mobile.close.assert_awaited_once()

with tempfile.TemporaryDirectory() as directory:
    asyncio.run(check(Path(directory)))
"""
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class ApplicationHostLifecycleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = Mock(start=AsyncMock(), close_all=AsyncMock())
        self.mobile = Mock(start=AsyncMock(), close=AsyncMock())
        self.enterContext(patch.object(application_host, "ActiveSessionRegistry", return_value=self.registry))
        self.service = self.enterContext(patch.object(application_host, "MobileService", return_value=self.mobile))
        self.host = ApplicationHost(
            Workspace(self.root), JsonlSessionStore(self.root / "sessions"), SettingsStore(self.root),
        )

    async def stop(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_missing_http_dependencies_log_install_commands_without_stopping_im(self):
        original_import = builtins.__import__
        for dependency in ("fastapi", "uvicorn", "starlette"):
            with self.subTest(dependency=dependency):
                failed = asyncio.Event()
                missing = ModuleNotFoundError(f"No module named '{dependency}'", name=dependency)

                def import_http(name, *args, **kwargs):
                    if name == "interfaces.gui.server":
                        raise missing
                    return original_import(name, *args, **kwargs)

                with (
                    patch("builtins.__import__", side_effect=import_http),
                    patch.object(application_host.log, "error", side_effect=lambda *args: failed.set()) as log,
                ):
                    task = asyncio.create_task(self.host.serve())
                    try:
                        await asyncio.wait_for(failed.wait(), 2)
                        self.assertFalse(task.done())
                        self.assertEqual(log.call_args.args[1], "HTTP")
                        error = log.call_args.args[2]
                        self.assertIsInstance(error, RuntimeError)
                        self.assertIn("uv sync --extra server", str(error))
                        self.assertIn('python -m pip install -e ".[server]"', str(error))
                        self.assertIs(error.__cause__, missing)
                    finally:
                        await self.stop(task)

    async def test_unrelated_http_import_errors_are_not_relabelled(self):
        original_import = builtins.__import__
        for error in (
            ImportError("cannot import name 'serve_http'"),
            ModuleNotFoundError("No module named 'interfaces.gui.missing'", name="interfaces.gui.missing"),
        ):
            with self.subTest(error=error):
                def import_http(name, *args, **kwargs):
                    if name == "interfaces.gui.server":
                        raise error
                    return original_import(name, *args, **kwargs)

                with patch("builtins.__import__", side_effect=import_http):
                    with self.assertRaises(type(error)) as failure:
                        await self.host._serve_http()
                self.assertIs(failure.exception, error)

    async def test_parallel_adapter_startup_and_shutdown_before_bridge(self):
        http_ready, mobile_starting = asyncio.Event(), asyncio.Event()
        order = []

        async def mobile_start():
            mobile_starting.set()
            await asyncio.Future()

        async def serve_http():
            http_ready.set()
            try:
                await asyncio.Future()
            finally:
                order.append("http")

        self.mobile.start.side_effect = mobile_start
        self.mobile.close.side_effect = lambda: order.append("im")
        self.registry.close_all.side_effect = lambda: order.append("bridge")
        with patch.object(self.host, "_serve_http", side_effect=serve_http):
            task = asyncio.create_task(self.host.serve())
            self.addAsyncCleanup(self.stop, task)
            await asyncio.wait_for(http_ready.wait(), 2)
            await asyncio.wait_for(mobile_starting.wait(), 2)
            self.registry.start.assert_awaited_once()
            self.assertFalse(task.done())
            await self.stop(task)

        self.mobile.close.assert_awaited_once()
        self.registry.close_all.assert_awaited_once()
        self.assertCountEqual(order[:-1], ["http", "im"])
        self.assertEqual(order[-1], "bridge")
        self.service.assert_called_once_with(
            self.host.settings.directory, self.host.active_sessions,
            self.host.store, self.host.workspace,
        )

    async def test_im_failure_leaves_http_running_and_releases_mobile_resources(self):
        failed, ready = asyncio.Event(), asyncio.Event()
        self.mobile.start.side_effect = RuntimeError("transport unavailable")

        async def serve_http():
            ready.set()
            await asyncio.Future()

        with (
            patch.object(self.host, "_serve_http", side_effect=serve_http),
            patch.object(application_host.log, "error", side_effect=lambda *args: failed.set()) as log,
        ):
            task = asyncio.create_task(self.host.serve())
            self.addAsyncCleanup(self.stop, task)
            await asyncio.wait_for(ready.wait(), 2)
            await asyncio.wait_for(failed.wait(), 2)
            self.assertFalse(task.done())
            self.mobile.close.assert_awaited_once()
            self.registry.close_all.assert_not_awaited()
            self.assertEqual(log.call_args.args[1], "IM")
            await self.stop(task)
        self.registry.close_all.assert_awaited_once()

    async def test_headless_failure_is_reported_and_releases_bridge(self):
        self.mobile.start.side_effect = ValueError("invalid channels")
        with self.assertLogs(application_host.log, level="ERROR"):
            with self.assertRaisesRegex(ValueError, "invalid channels"):
                await self.host.serve(http=False)
        self.mobile.close.assert_awaited_once()
        self.registry.close_all.assert_awaited_once()

    async def test_bridge_startup_failure_releases_resources_without_starting_adapters(self):
        self.registry.start.side_effect = RuntimeError("bridge unavailable")
        with self.assertRaisesRegex(RuntimeError, "bridge unavailable"):
            await self.host.serve(http=False)
        self.service.assert_not_called()
        self.registry.close_all.assert_awaited_once()


@unittest.skipIf(TestClient is None, "Install the server extra to test HTTP")
class HttpAdapterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from interfaces.gui import server

        self.server = server
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = Mock(start=AsyncMock(), close_all=AsyncMock())
        self.store = JsonlSessionStore(self.root / "sessions")
        self.workspace = Workspace(self.root)
        self.settings = SettingsStore(self.root)

    async def test_fastapi_lifespan_does_not_own_shared_resources(self):
        app = self.server.create_app(self.workspace, self.store, self.settings, self.registry)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            self.assertEqual(client.get("/api/sessions").json(), [])
        self.registry.start.assert_not_awaited()
        self.registry.close_all.assert_not_awaited()

    async def test_occupied_http_port_serves_on_announced_port_alongside_im(self):
        import httpx

        ready = asyncio.Event()
        address = asyncio.get_running_loop().create_future()

        def capture_address(message, **kwargs):
            if message.startswith("Nosis GUI: "):
                address.set_result(message.removeprefix("Nosis GUI: "))

        mobile = Mock(start=AsyncMock(side_effect=ready.set), close=AsyncMock())
        with (
            socket.socket() as listener,
            patch.object(application_host, "ActiveSessionRegistry", return_value=self.registry),
            patch.object(application_host, "MobileService", return_value=mobile),
            patch("builtins.print", side_effect=capture_address),
        ):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            host = ApplicationHost(self.workspace, self.store, self.settings)
            occupied = listener.getsockname()[1]
            with patch.object(self.server, "PORT", occupied):
                task = asyncio.create_task(host.serve())
                try:
                    await asyncio.wait_for(ready.wait(), 2)
                    url = await asyncio.wait_for(address, 5)
                    self.assertEqual(httpx.URL(url).host, "127.0.0.1")
                    self.assertNotEqual(httpx.URL(url).port, occupied)
                    response = await asyncio.to_thread(httpx.get, f"{url}/api/sessions", trust_env=False)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), [])
                    self.assertFalse(task.done())
                    mobile.close.assert_not_awaited()
                    self.registry.close_all.assert_not_awaited()
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        mobile.close.assert_awaited_once()
        self.registry.close_all.assert_awaited_once()

    async def test_unrelated_bind_error_is_not_retried(self):
        error = OSError(errno.EADDRNOTAVAIL, "address unavailable")
        with patch.object(socket.socket, "bind", side_effect=error) as bind:
            with self.assertRaises(OSError) as failure:
                await self.server.serve_http(self.workspace, self.store, self.settings, self.registry)
        self.assertIs(failure.exception, error)
        bind.assert_called_once_with(("127.0.0.1", 8737))

    async def test_http_cancellation_gracefully_closes_listener_without_closing_sessions(self):
        import httpx

        self.registry = application_host.ActiveSessionRegistry(self.workspace, self.root)
        self.registry.close_all = AsyncMock()
        instances = []
        server_type = self.server.HostedServer

        def create_server(config):
            instance = server_type(config)
            instances.append(instance)
            return instance

        with (
            patch.object(self.server, "PORT", 0),
            patch.object(self.server, "HostedServer", side_effect=create_server),
            patch("builtins.print"),
        ):
            task = asyncio.create_task(self.server.serve_http(
                self.workspace, self.store, self.settings, self.registry,
            ))
            try:
                async def wait_started():
                    while not instances or not instances[0].started:
                        if task.done():
                            await task
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(wait_started(), 5)
                port = instances[0].servers[0].sockets[0].getsockname()[1]
                self.assertEqual(instances[0].config.port, port)
                client = await self.enterAsyncContext(httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", trust_env=False,
                ))
                response = await self.enterAsyncContext(client.stream("GET", "/api/session-list/stream"))
                self.assertEqual(response.status_code, 200)
                line = await anext(response.aiter_lines())
                self.assertEqual(json.loads(line.removeprefix("data: ")), {"groups": [], "running": []})
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
        self.registry.close_all.assert_not_awaited()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))

    async def test_session_stream_follows_automation_without_a_chat_attachment(self):
        from interfaces.bridge.event_stream import EventStream
        from interfaces.bridge_process import BridgeChannel

        registry = application_host.ActiveSessionRegistry(self.workspace, self.root)
        self.addAsyncCleanup(registry.close_all)
        app = self.server.create_app(self.workspace, self.store, self.settings, registry)
        incoming, snapshots = asyncio.Queue(), asyncio.Queue()

        async def send(message):
            if message.get("body"):
                snapshots.put_nowait(json.loads(message["body"].decode().removeprefix("data: ")))

        async def read():
            return await asyncio.wait_for(snapshots.get(), 2)

        task = asyncio.create_task(app({
            "type": "http", "method": "GET", "scheme": "http", "path": "/api/session-list/stream",
            "query_string": b"", "headers": [(b"host", b"127.0.0.1")],
        }, incoming.get, send))
        self.addCleanup(task.cancel)
        self.assertEqual(await read(), {"groups": [], "running": []})
        channel = BridgeChannel(Mock(), "auto")
        registry._adopt_session(channel)
        self.addCleanup(channel.finish)
        events = EventStream()
        channel.deliver(events.publish({"type": "automation_turn_started", "turn_id": "t", "text": "Check"}))
        session = Session("auto")
        session.begin_turn("t", source="automation", interactive=False)
        session.add_item("user", "Check", origin="automation")
        self.store.bind_workspace("auto", self.root)
        self.store.append_events("auto", session.journal, workspace=self.root)
        channel.deliver(events.publish(
            {"type": "context_window", "turn_id": "t"},
            state={"phase": "running", "turn_id": "t"}, items=[{"role": "user", "content": "Check"}],
        ))
        current = await read()
        self.assertEqual(current["groups"][0]["sessions"], [{"session_id": "auto", "title": "Check"}])
        self.assertEqual(current["running"], ["auto"])
        # A title can change while a previous notification is reading the index.
        loop = asyncio.get_running_loop()
        list_sessions = self.store.list_sessions

        def read_during_rename():
            groups = list_sessions()
            if groups[0]["sessions"][0]["title"] == "Check":
                self.store.set_title("auto", "Daily report", "generated")
                loop.call_soon_threadsafe(channel.deliver, events.publish({
                    "type": "session_title_updated", "session_id": "auto", "title": "Daily report",
                }))
            return groups

        with patch.object(self.store, "list_sessions", side_effect=read_during_rename):
            registry.notify_session_list_changed()
            self.assertEqual((await read())["groups"][0]["sessions"][0]["title"], "Daily report")
        channel.deliver(events.publish({"type": "turn_completed", "turn_id": "t"}, state={"phase": "idle", "turn_id": None}))
        self.assertEqual((await read())["running"], [])
        incoming.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(task, 2)

    def test_reports_missing_websocket_backend(self):
        with patch.object(self.server.importlib, "import_module", side_effect=ModuleNotFoundError):
            with self.assertRaisesRegex(RuntimeError, "uv sync --extra server"):
                self.server.require_websocket_backend()
