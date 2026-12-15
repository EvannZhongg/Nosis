import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4
from unittest.mock import AsyncMock, patch

from agent_core import JsonlSessionStore, TurnControl, Workspace
from agent_runtime.attachments import parse_attachments
from tests.image_fixtures import png_bytes
from interfaces.bridge.event_stream import EventStream
from interfaces.bridge.protocol import runtime_state_message
from interfaces.mobile.bindings import Bindings
from interfaces.mobile.config import load_channels
from interfaces.mobile.controller import MobileController
from interfaces.mobile.feishu import render_card
from interfaces.mobile.service import MobileService
from interfaces.mobile.views import Button, Card
from interfaces.session_host import ActiveSessionRegistry, SessionRunningError


class Transport:
    def __init__(self):
        self.messages = {}
        self.updates = []
        self.texts = {}
        self.text_updates = []
        self.text_changed = asyncio.Event()
        self.downloads = []
        self.attachments = []
        self.resources = {}
        self.reactions = []
        self.removed_reactions = []
        self.closed_streams = []

    async def react(self, message_id, emoji):
        self.reactions.append((message_id, emoji))
        return f"reaction{len(self.reactions)}"

    async def unreact(self, message_id, reaction_id):
        self.removed_reactions.append((message_id, reaction_id))

    async def close_stream(self, handle):
        self.closed_streams.append(handle)

    async def download_attachment(self, message_id, attachment, path):
        self.downloads.append((message_id, attachment, path))
        path.write_bytes(self.resources[attachment["key"]])

    async def send_attachment(self, chat_id, attachment, path):
        self.attachments.append((chat_id, attachment, path.read_bytes()))
        return f"attachment{len(self.attachments)}"

    async def send(self, chat_id, card):
        message_id = f"m{len(self.messages)}"
        self.messages[message_id] = (chat_id, card)
        return message_id

    async def update(self, message_id, card):
        self.updates.append((message_id, card))
        self.messages[message_id] = (self.messages[message_id][0], card)

    async def create_streaming_card(self, chat_id, text):
        message_id = f"text{len(self.texts)}"
        self.texts[message_id] = (chat_id, text)
        self.text_changed.set()
        return message_id

    async def stream_text(self, message_id, text):
        self.text_updates.append((message_id, text))
        self.texts[message_id] = (self.texts[message_id][0], text)
        self.text_changed.set()


class Channel:
    def __init__(self):
        self.sent = []
        self.queue = asyncio.Queue()
        self.stream = EventStream()
        self.state = runtime_state_message(
            phase="idle",
            approval=None,
            question=None,
            model_ref="second/a",
            permission_preset="ask_for_approval",
            context_window=None,
            cache_usage=None,
            jobs=[],
        )

    def emit(self, message):
        if message["type"] == "runtime_state":
            self.state.update(message)
            message = dict(self.state)
        self.queue.put_nowait(self.stream.publish(message))

    def send(self, message):
        self.sent.append(message)
        if message["type"] == "open_session":
            self.emit(dict(self.state, workspace=message["workspace"]))
        elif message["type"] == "user_turn":
            self.emit(dict(self.state, phase="running", turn_id=message["turn_id"]))

    async def read(self):
        return await self.queue.get()

    async def close(self):
        self.queue.put_nowait(None)


class Process:
    available = True

    def __init__(self):
        self.channels = []

    def open_channel(self, key):
        channel = Channel()
        self.channels.append(channel)
        return channel

    async def close(self):
        for channel in self.channels:
            await channel.close()


class MobileTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = Workspace(self.root)
        self.store = JsonlSessionStore(self.root / "sessions")
        self.host = ActiveSessionRegistry(self.workspace, self.root)
        self.process = Process()
        self.host._bridge = self.process
        self.transport = Transport()
        self.bindings = Bindings(self.root / "im_bindings.json")
        self.controller = MobileController(
            "feishu",
            ("ou_owner",),
            self.transport,
            self.host,
            self.store,
            self.bindings,
            self.workspace,
        )
        self.addAsyncCleanup(self.host.close_all)
        self.addAsyncCleanup(self.controller.close)

    async def text(self, text, user="ou_owner", chat="chat"):
        await self.controller.receive_message(chat, user, text, str(uuid4()))

    def conversation(self):
        return self.controller._conversation("chat", "ou_owner")

    async def click(self, button=0, message_id=None, user="ou_owner", chat="chat"):
        if message_id is None:
            message_id = next(reversed(self.transport.messages))
        card = self.transport.messages[message_id][1]
        await self.controller.receive_action(chat, user, message_id, card.buttons[button].token)

    async def open(self):
        await self.text("/workspaces")
        await self.click()
        await self.click()  # New Session button, since this workspace has no journals.
        return self.conversation(), self.process.channels[-1]

    async def settle(self):
        for _ in range(10):
            await asyncio.sleep(0)

    async def question(self, c, channel, *, free_text=True):
        request = {
            "type": "user_question",
            "request_id": "turn:q1",
            "turn_id": "turn",
            "question": {
                "id": "q1",
                "multiple": False,
                "question": "选择方案",
                "options": [{"id": "a", "label": "方案 A"}],
                "allow_free_text": free_text,
            },
            "progress": {"current": 1, "total": 1},
        }
        channel.emit(
            dict(channel.state, type="runtime_state", phase="waiting_user", question=request)
        )
        channel.emit(request)
        await self.settle()
        return request

    async def test_first_message_does_not_create_an_implicit_session(self):
        await self.text("你好")
        self.assertIsNone(self.conversation().session_id)
        self.assertEqual(self.process.channels, [])
        self.assertTrue(next(reversed(self.transport.messages.values()))[1].buttons)

    async def test_slash_shows_commands_and_button_opens_workspace_picker(self):
        await self.text("/")
        card = next(reversed(self.transport.messages.values()))[1]
        self.assertEqual(card.title, "可用命令")
        self.assertTrue(any(button.label.startswith("/cancel") for button in card.buttons))
        for command in ("/permissions", "/model", "/provider", "/refresh"):
            self.assertTrue(any(button.label.startswith(command) for button in card.buttons))
        await self.click(0)
        self.assertEqual(next(reversed(self.transport.messages.values()))[1].title, "选择工作区")

    async def test_permissions_model_and_refresh_reuse_existing_bridge_commands(self):
        c, channel = await self.open()
        await self.text("/permissions")
        await self.click(1)
        self.assertEqual(channel.sent[-1], {"type": "permission_set", "preset": "workspace_access"})
        await self.text("/model")
        request_id = channel.sent[-1]["request_id"]
        self.assertEqual(channel.sent[-1]["type"], "settings_get")
        channel.emit(
            {
                "type": "settings_snapshot",
                "request_id": request_id,
                "settings": {"providers": [{"id": "second", "models": {"a": {"model": "model-a"}, "b": {"model": "model-b"}}}]},
            }
        )
        await self.settle()
        await self.click()
        self.assertEqual(channel.sent[-1]["type"], "settings_get")
        await self.click(1)
        self.assertEqual(channel.sent[-1], {"type": "model_set", "model_ref": "second/b"})
        await self.text("/refresh")
        self.assertEqual(channel.sent[-1], {"type": "runtime_refresh"})

    async def test_workspace_and_model_next_page_buttons(self):
        groups = [{"workspace": f"workspace-{index}"} for index in range(9)]
        with patch.object(self.store, "list_sessions", return_value=groups):
            await self.text("/workspaces")
            first_page = next(reversed(self.transport.messages.values()))[1]
            self.assertEqual(len(first_page.buttons), 9)
            self.assertEqual(first_page.buttons[-1].label, "下一页")
            await self.click(8)
        last_page = next(reversed(self.transport.messages.values()))[1]
        self.assertIn("第 2 页", last_page.text)
        self.assertEqual(
            [button.label for button in last_page.buttons], ["workspace-7", "workspace-8"]
        )

        c, channel = await self.open()
        providers = [{"id": f"p{index}", "models": {f"m{i}": {"model": "model"} for i in range(9)}} for index in range(9)]
        await self.text("/model")
        for page in (1, 2):
            channel.emit(
                {
                    "type": "settings_snapshot",
                    "request_id": channel.sent[-1]["request_id"],
                    "settings": {"providers": providers},
                }
            )
            await self.settle()
            card = next(reversed(self.transport.messages.values()))[1]
            self.assertIn(f"第 {page} 页", card.text)
            if page == 1:
                self.assertEqual(len(card.buttons), 9)
                self.assertEqual(card.buttons[-1].label, "下一页")
                await self.click(8)
            else:
                self.assertEqual([button.label for button in card.buttons], ["p8 · 9 个模型"])
                await self.click()
                await self.click(8)
                await self.click()
                self.assertEqual(channel.sent[-1], {"type": "model_set", "model_ref": "p8/m8"})

    async def test_pending_turn_can_be_cancelled_before_first_runtime_event(self):
        c, channel = await self.open()
        await self.text("开始")
        turn_id = channel.sent[-1]["turn_id"]
        await self.text("/cancel")
        self.assertEqual(channel.sent[-1], {"type": "cancel", "turn_id": turn_id})

    async def test_message_redelivery_is_deduplicated_across_restart(self):
        await self.controller.receive_message("chat", "ou_owner", "/help", "delivery-1")
        count = len(self.transport.messages)
        self.controller.bindings = Bindings(self.bindings.path)
        await self.controller.receive_message("chat", "ou_owner", "/help", "delivery-1")
        self.assertEqual(len(self.transport.messages), count)

    async def test_concurrent_turn_redelivery_and_recovery_submit_only_once(self):
        c, channel = await self.open()
        await asyncio.gather(*[
            self.controller.receive_message("chat", "ou_owner", "run", "duplicate")
            for _ in range(8)
        ])
        self.controller.bindings = Bindings(self.bindings.path)
        await self.controller.recover()
        self.assertEqual(len([m for m in channel.sent if m["type"] == "user_turn"]), 1)
        self.assertEqual(self.transport.reactions, [("duplicate", "OnIt")])
        channel.emit({"type": "turn_completed", "turn_id": c.runtime.turn_id})
        await self.settle()
        self.controller.bindings = Bindings(self.bindings.path)
        await self.controller.receive_message("chat", "ou_owner", "run", "duplicate")
        self.assertEqual(len([m for m in channel.sent if m["type"] == "user_turn"]), 1)

    async def test_receipt_is_removed_only_after_visible_text_and_on_takeover(self):
        c, channel = await self.open()
        await self.text("run")
        receipt = c.receipt
        channel.emit({"type": "assistant_delta", "turn_id": "turn", "model_call_index": 0, "text": "\n"})
        await self.settle()
        self.assertEqual(c.receipt, receipt)
        channel.emit({"type": "assistant_delta", "turn_id": "turn", "model_call_index": 0, "text": "visible"})
        await asyncio.wait_for(self.transport.text_changed.wait(), 1)
        await self.settle()
        self.assertIsNone(c.receipt)
        self.assertEqual(self.transport.removed_reactions, [receipt])
        channel.emit({"type": "attachment_replaced"})
        await self.settle()
        self.assertEqual(self.transport.closed_streams, ["text0"])

    async def test_receipt_failures_do_not_prevent_turn_submission(self):
        c, channel = await self.open()
        with patch.object(self.transport, "react", side_effect=RuntimeError("offline")):
            with self.assertLogs("interfaces.mobile.controller", level="ERROR"):
                await self.text("run")
        self.assertEqual(channel.sent[-1]["type"], "user_turn")
        self.assertIsNone(c.receipt)

    async def test_failed_output_keeps_receipt_until_terminal_event(self):
        c, channel = await self.open()
        await self.text("run")
        receipt = c.receipt
        with patch.object(self.transport, "create_streaming_card", side_effect=RuntimeError("offline")):
            with self.assertLogs("interfaces.mobile.streaming", level="ERROR"):
                channel.emit({"type": "assistant_message", "turn_id": "turn", "model_call_index": 0, "content": "reply"})
                await self.settle()
        self.assertEqual(c.receipt, receipt)
        channel.emit({"type": "turn_cancelled"})
        await self.settle()
        self.assertIsNone(c.receipt)
        self.assertEqual(self.transport.removed_reactions, [receipt])

    async def test_failed_download_can_be_redelivered_with_the_same_turn_identity(self):
        c, channel = await self.open()
        attachments = [{"type": "file", "key": "file", "filename": "report.txt"}]
        self.transport.resources["file"] = b"report"
        with patch.object(self.transport, "download_attachment", side_effect=RuntimeError("offline")):
            await self.controller.receive_message("chat", "ou_owner", "run", "retry", attachments)
        self.controller.bindings = Bindings(self.bindings.path)
        record = self.controller.bindings.messages[json.dumps(["feishu", "retry"])]
        turn_id = record["turn"]["turn_id"]
        self.assertEqual(record["status"], "received")
        await self.controller.receive_message("chat", "ou_owner", "run", "retry", attachments)
        self.assertEqual(channel.sent[-1]["turn_id"], turn_id)
        await self.controller.receive_message("chat", "ou_owner", "run", "retry", attachments)
        self.assertEqual(len([m for m in channel.sent if m["type"] == "user_turn"]), 1)

    async def test_recovery_resubmits_persisted_input_that_never_reached_runtime(self):
        c, channel = await self.open()
        record = self.bindings.receive("feishu", "chat", "ou_owner", "run", "crash", ())
        turn = self.bindings.prepare_turn(record, c.workspace, c.session_id)
        self.controller.bindings = Bindings(self.bindings.path)
        await self.controller.recover()
        self.assertEqual(channel.sent[-1], {"type": "user_turn", "turn_id": turn["turn_id"], "text": "run"})

    async def test_control_recovery_does_not_reinterpret_a_steer_as_a_new_turn(self):
        c, channel = await self.open()
        record = self.bindings.receive("feishu", "chat", "ou_owner", "extra", "steer", ())
        self.bindings.prepare_control(record, c.session_id,
                                      {"type": "user_steer", "turn_id": "ended", "steer_id": "steer", "text": "extra"})
        self.controller.bindings = Bindings(self.bindings.path)
        await self.controller.recover()
        self.assertFalse(any(m["type"] in {"user_turn", "user_steer"} for m in channel.sent))

    async def test_control_recovery_preserves_target_and_core_deduplicates_steers(self):
        c, channel = await self.open()
        await self.text("start")
        record = self.bindings.receive("feishu", "chat", "ou_owner", "extra", "steer", ())
        message = {"type": "user_steer", "turn_id": c.runtime.turn_id, "steer_id": "steer", "text": "extra"}
        self.bindings.prepare_control(record, c.session_id, message)
        self.controller.bindings = Bindings(self.bindings.path)
        await self.controller.recover()
        self.assertEqual(channel.sent[-1], message)
        control = TurnControl()
        self.assertTrue(control.steer("steer", "extra"))
        self.assertEqual(len(control.drain_steering()), 1)
        self.assertTrue(control.steer("steer", "extra"))
        self.assertEqual(control.drain_steering(), ())

    async def test_journal_prevents_reexecution_when_submission_confirmation_was_lost(self):
        c, channel = await self.open()
        record = self.bindings.receive("feishu", "chat", "ou_owner", "run", "crash", ())
        turn = self.bindings.prepare_turn(record, c.workspace, c.session_id)
        session = self.store.load(c.session_id)
        session.begin_turn(turn["turn_id"])
        self.store.bind_workspace(c.session_id, self.root)
        self.store.append_events(c.session_id, session.journal)
        self.controller.bindings = Bindings(self.bindings.path)
        await self.controller.recover()
        self.assertFalse(any(m["type"] == "user_turn" for m in channel.sent))
        self.assertEqual(self.controller.bindings.messages[json.dumps(["feishu", "crash"])]["status"], "completed")

    async def test_text_and_card_delivery_failures_do_not_stop_session_subscription(self):
        c, channel = await self.open()
        with self.assertLogs("interfaces.mobile", level="ERROR"):
            with patch.object(self.transport, "create_streaming_card", side_effect=RuntimeError("offline")):
                channel.emit({"type": "assistant_message", "turn_id": "turn", "model_call_index": 1, "content": "reply"})
                await self.settle()
            with patch.object(self.transport, "send", side_effect=RuntimeError("offline")):
                channel.emit({"type": "runtime_refreshed"})
                await self.settle()
        await self.question(c, channel)
        self.assertFalse(c.reader.done())
        self.assertTrue(c.interactions)
        channel.emit(dict(channel.state, phase="idle", turn_id=None, approval=None, question=None))
        channel.emit({"type": "turn_completed", "turn_id": "turn"})
        await self.settle()
        self.assertFalse(c.reader.done())
        self.assertFalse(c.interactions)
        self.assertEqual(next(reversed(self.transport.messages.values()))[1].title, "请求已结束")

    async def test_background_question_survives_turn_completion(self):
        c, channel = await self.open()
        request = {
            "type": "user_question",
            "turn_id": "first",
            "job_id": "job-first",
            "session_id": c.session_id,
            "request_id": "job-first:1",
            "question": {
                "id": "q1",
                "multiple": False,
                "question": "Continue?",
                "options": [{"id": "yes", "label": "Yes"}],
                "allow_free_text": True,
            },
            "progress": {"current": 1, "total": 1},
        }
        job = {"job_id": "job-first", "kind": "subagent", "status": "running", "details": {}}
        channel.emit(dict(channel.state, phase="idle", turn_id=None, question=request, jobs=[job]))
        channel.emit(request)
        channel.emit({"type": "turn_completed", "turn_id": "first"})
        await self.settle()
        self.assertIn(request["request_id"], c.interactions)
        self.assertFalse(c.runtime.running)
        self.assertTrue(c.runtime.busy)
        with self.assertRaises(SessionRunningError):
            await self.host.release_idle(c.session_id)
        channel.emit(dict(channel.state, phase="idle", question=None, jobs=[]))
        await self.settle()
        self.assertNotIn(request["request_id"], c.interactions)

    async def test_background_question_queue_advances_and_invalidates_old_cards(self):
        c, channel = await self.open()
        first = {
            "type": "user_question",
            "turn_id": "first",
            "job_id": "job-first",
            "session_id": c.session_id,
            "request_id": "job-first:1",
            "question": {
                "id": "q1",
                "multiple": False,
                "question": "First?",
                "options": [{"id": "yes", "label": "Yes"}],
                "allow_free_text": True,
            },
            "progress": {"current": 1, "total": 1},
        }
        second = dict(
            first,
            job_id="job-second",
            request_id="job-second:2",
            question=dict(first["question"], question="Second?"),
        )
        jobs = [
            {
                "job_id": request["job_id"],
                "kind": "ask_user",
                "status": "running",
                "details": {"question": request["question"]["question"]},
            }
            for request in (first, second)
        ]
        channel.emit(dict(channel.state, phase="idle", turn_id=None, question=first, jobs=jobs))
        await self.settle()
        card_id = c.interactions[first["request_id"]]
        token = self.transport.messages[card_id][1].buttons[0].token
        await self.controller.receive_action("chat", "ou_owner", card_id, token)
        channel.emit(dict(channel.state, question=second, jobs=jobs[1:]))
        channel.emit(second)
        await self.settle()
        self.assertEqual(list(c.interactions), [second["request_id"]])
        self.assertFalse(self.transport.messages[card_id][1].buttons)
        count = len(channel.sent)
        await self.controller.receive_action("chat", "ou_owner", card_id, token)
        self.assertEqual(len(channel.sent), count)
        await self.text("second answer")
        await self.click(1, c.interactions[second["request_id"]])
        self.assertEqual(
            channel.sent[-1],
            {
                "type": "user_question_response",
                "request_id": second["request_id"],
                "answer": {
                    "question_id": "q1",
                    "option_ids": [],
                    "text": "second answer",
                },
            },
        )
        channel.emit(dict(channel.state, question=None, jobs=[]))
        await self.settle()
        self.assertFalse(c.interactions)

    async def test_question_handoff_closes_previous_card_before_showing_the_next(self):
        c, channel = await self.open()
        first = await self.question(c, channel)
        previous_id = c.interactions[first["request_id"]]
        second = dict(
            first,
            request_id="job-next:2",
            job_id="job-next",
            question=dict(first["question"], question="Next?"),
        )
        async def show_next(chat_id, card):
            if card.text.startswith("Next?"):
                self.assertFalse(self.transport.messages[previous_id][1].buttons)
            return await original_send(chat_id, card)

        original_send = self.transport.send
        with patch.object(self.transport, "send", side_effect=show_next):
            channel.emit(dict(channel.state, question=second))
            await self.settle()
        self.assertEqual(list(c.interactions), [second["request_id"]])

    async def test_snapshot_restores_an_interaction_after_failed_delivery(self):
        c, channel = await self.open()
        with self.assertLogs("interfaces.mobile", level="ERROR"):
            with patch.object(self.transport, "send", side_effect=RuntimeError("offline")):
                request = await self.question(c, channel)
        self.assertFalse(c.interactions)
        channel.emit(dict(channel.state))
        await self.settle()
        self.assertIn(request["request_id"], c.interactions)

    async def test_attachment_batch_limit_cleans_saved_files_before_submission(self):
        c, channel = await self.open()
        self.transport.resources["file"] = b"abc"
        attachments = [{"type": "file", "key": "file", "filename": "report.txt"}] * 2
        with patch("interfaces.mobile.controller.MAX_INBOUND_ATTACHMENT_BYTES", 5):
            await self.controller.receive_message("chat", "ou_owner", "run", "large", attachments)
        self.assertFalse(any(m["type"] == "user_turn" for m in channel.sent))
        self.assertEqual(list((self.root / ".nosis/attachments").iterdir()), [])

    async def test_attachment_timeout_cleans_files_and_keeps_input_recoverable(self):
        c, channel = await self.open()
        self.transport.resources["file"] = b"abc"
        original = self.transport.download_attachment

        async def download(message_id, attachment, path):
            await original(message_id, attachment, path)
            if attachment["key"] == "slow":
                await asyncio.Event().wait()

        self.transport.resources["slow"] = b"partial"
        attachments = [{"type": "file", "key": key, "filename": key} for key in ("file", "slow")]
        with patch.object(self.transport, "download_attachment", side_effect=download):
            with patch("interfaces.mobile.controller.ATTACHMENT_PROCESSING_SECONDS", 0.1):
                await asyncio.wait_for(self.controller.receive_message("chat", "ou_owner", "run", "timeout", attachments), 2)
        self.assertFalse(any(m["type"] == "user_turn" for m in channel.sent))
        self.assertEqual(list((self.root / ".nosis/attachments").iterdir()), [])
        self.assertFalse(self.transport.downloads[-1][2].parent.exists())
        record = Bindings(self.bindings.path).messages[json.dumps(["feishu", "timeout"])]
        self.assertEqual(record["status"], "received")

    async def test_status_reads_host_without_taking_control_and_reports_unknown_when_absent(self):
        c, channel = await self.open()
        runtime = c.runtime
        await self.controller._detach(c)
        runtime.state["phase"] = "running"
        await self.text("/status")
        self.assertIn("状态：执行中", next(reversed(self.transport.messages.values()))[1].text)
        self.assertIsNone(c.runtime)
        runtime.done = True
        await self.text("/status")
        self.assertIn("状态：未知", next(reversed(self.transport.messages.values()))[1].text)
        runtime.done = False
        with patch.object(self.host, "get", new=AsyncMock(return_value=None)):
            await self.text("/status")
        self.assertIn("状态：未知", next(reversed(self.transport.messages.values()))[1].text)

    async def test_workspace_new_and_binding_survive_restart(self):
        c, channel = await self.open()
        self.assertEqual(channel.sent[0]["type"], "open_session")
        restored = Bindings(self.bindings.path).get(c.key)
        self.assertEqual(restored["session_id"], c.session_id)
        self.assertEqual(restored["workspace"], str(self.root.resolve()))

    async def test_unauthorized_and_forwarded_buttons_do_nothing(self):
        await self.text("/workspaces", user="ou_stranger")
        self.assertEqual(self.transport.messages, {})
        await self.text("/workspaces")
        card_id = next(reversed(self.transport.messages))
        token = self.transport.messages[card_id][1].buttons[0].token
        await self.controller.receive_action("other-chat", "ou_owner", card_id, token)
        self.assertIsNone(self.controller._conversation("other-chat", "ou_owner").workspace)
        self.assertEqual(self.process.channels, [])

    async def test_old_menu_cannot_change_selection(self):
        await self.text("/workspaces")
        card_id = next(reversed(self.transport.messages))
        token = self.transport.messages[card_id][1].buttons[0].token
        await self.text("/workspaces")
        await self.controller.receive_action("chat", "ou_owner", card_id, token)
        self.assertIsNone(self.conversation().workspace)

    async def test_questions_in_one_job_are_submitted_individually(self):
        c, channel = await self.open()
        first = {
            "type": "user_question",
            "job_id": "group",
            "request_id": "group:1",
            "turn_id": "turn",
            "question": {
                "id": "store",
                "question": "Store?",
                "multiple": False,
                "allow_free_text": False,
                "options": [{"id": "a", "label": "SQLite"}],
            },
            "progress": {"current": 1, "total": 2},
        }
        second = dict(
            first,
            request_id="group:2",
            progress={"current": 2, "total": 2},
            question={
                "id": "clients",
                "question": "Clients?",
                "multiple": True,
                "allow_free_text": True,
                "options": [
                    {"id": "a", "label": "GUI"},
                    {"id": "b", "label": "TUI"},
                ],
            },
        )
        channel.emit(dict(channel.state, question=first))
        await self.settle()
        first_card = c.interactions[first["request_id"]]
        old_token = self.transport.messages[first_card][1].buttons[0].token
        await self.click(0, first_card)
        await self.click(1, first_card)
        self.assertEqual(
            channel.sent[-1],
            {
                "type": "user_question_response",
                "request_id": "group:1",
                "answer": {"question_id": "store", "option_ids": ["a"]},
            },
        )
        channel.emit(dict(channel.state, question=second))
        await self.settle()
        card_id = c.interactions[second["request_id"]]
        self.assertIn("第 2/2 题", self.transport.messages[card_id][1].title)
        await self.click(0, card_id)
        await self.click(1, card_id)
        channel.emit(dict(channel.state, question=second))
        await self.settle()
        self.assertEqual(len(c.question_drafts[second["request_id"]]["selected"]), 2)
        count = len(channel.sent)
        await self.controller.receive_action("chat", "ou_owner", first_card, old_token)
        self.assertEqual(len(channel.sent), count)
        await self.click(2, card_id)
        self.assertEqual(
            channel.sent[-1],
            {
                "type": "user_question_response",
                "request_id": "group:2",
                "answer": {"question_id": "clients", "option_ids": ["a", "b"]},
            },
        )
        self.assertFalse(c.question_drafts)
        self.assertFalse(self.transport.messages[card_id][1].buttons)

    async def test_question_card_keeps_text_and_selection_until_explicit_confirmation(
        self,
    ):
        c, channel = await self.open()
        request = await self.question(c, channel)
        card_id = c.interactions[request["request_id"]]
        await self.click(1, card_id)
        self.assertFalse(
            any(message["type"] == "user_question_response" for message in channel.sent)
        )
        await self.text("补充细节")
        await self.click(0, card_id)
        card = self.transport.messages[card_id][1]
        self.assertIn("补充细节", card.text)
        self.assertTrue(card.buttons[0].label.startswith("☑"))
        self.assertFalse(
            any(message["type"] == "user_question_response" for message in channel.sent)
        )
        await self.click(2, card_id)
        self.assertNotIn("补充细节", self.transport.messages[card_id][1].text)
        await self.text("补充细节")
        self.assertTrue(
            self.transport.messages[card_id][1].buttons[0].label.startswith("☑")
        )
        await self.click(1, card_id)
        self.assertEqual(
            channel.sent[-1],
            {
                "type": "user_question_response",
                "request_id": request["request_id"],
                "answer": {
                    "question_id": "q1",
                    "option_ids": ["a"],
                    "text": "补充细节",
                },
            },
        )

    async def test_question_text_recovery_stays_a_draft_and_never_starts_a_turn(self):
        c, channel = await self.open()
        request = await self.question(c, channel)
        record = self.bindings.receive(
            "feishu", "chat", "ou_owner", "details", "draft-text", ()
        )
        self.bindings.prepare_control(
            record,
            c.session_id,
            {
                "type": "question_text",
                "request_id": request["request_id"],
                "question_id": "q1",
                "text": "details",
            },
        )
        self.controller.bindings = Bindings(self.bindings.path)
        count = len(channel.sent)
        await self.controller.recover()
        self.assertEqual(len(channel.sent), count)
        self.assertEqual(c.question_drafts[request["request_id"]]["text"], "details")
        self.assertEqual(
            self.controller.bindings.messages[json.dumps(["feishu", "draft-text"])][
                "status"
            ],
            "completed",
        )
        record = self.controller.bindings.receive(
            "feishu", "chat", "ou_owner", "late", "stale-text", ()
        )
        self.controller.bindings.prepare_control(
            record,
            c.session_id,
            {
                "type": "question_text",
                "request_id": "ended",
                "question_id": "q1",
                "text": "late",
            },
        )
        await self.controller.recover()
        self.assertEqual(len(channel.sent), count)
        self.assertEqual(c.question_drafts[request["request_id"]]["text"], "details")

    async def test_current_question_can_be_cancelled_from_the_card_or_command_while_idle(
        self,
    ):
        c, channel = await self.open()
        for via_command in (False, True):
            with self.subTest(via_command=via_command):
                request = await self.question(c, channel)
                card_id = c.interactions[request["request_id"]]
                await self.text("unfinished")
                if via_command:
                    await self.text("/cancel")
                else:
                    await self.click(3, card_id)
                self.assertEqual(
                    channel.sent[-1],
                    {
                        "type": "user_question_cancel",
                        "request_id": request["request_id"],
                    },
                )
                self.assertFalse(c.question_drafts)
                self.assertFalse(self.transport.messages[card_id][1].buttons)
                self.assertFalse(
                    any(message["type"] == "cancel" for message in channel.sent)
                )
                channel.emit(dict(channel.state, question=None))
                await self.settle()

    async def test_question_button_uses_bridge_and_is_single_use(self):
        c, channel = await self.open()
        await self.question(c, channel)
        card_id = next(reversed(self.transport.messages))
        token = self.transport.messages[card_id][1].buttons[0].token
        await self.controller.receive_action("chat", "ou_owner", card_id, token)
        await self.controller.receive_action("chat", "ou_owner", card_id, token)
        await self.click(1, card_id)
        responses = [
            message for message in channel.sent if message["type"] == "user_question_response"
        ]
        self.assertEqual(
            responses,
            [
                {
                    "type": "user_question_response",
                    "request_id": "turn:q1",
                    "answer": {"question_id": "q1", "option_ids": ["a"]},
                }
            ],
        )
        self.assertFalse(self.transport.messages[card_id][1].buttons)

    async def test_free_text_question_and_disallowed_free_text(self):
        c, channel = await self.open()
        await self.question(c, channel)
        await self.text("我自己的方案")
        await self.click(1, c.interactions["turn:q1"])
        self.assertEqual(channel.sent[-1]["answer"]["text"], "我自己的方案")
        self.assertEqual(channel.sent[-1]["type"], "user_question_response")
        channel.emit(dict(channel.state, type="runtime_state", question=None, phase="running"))
        await self.settle()
        await self.question(c, channel, free_text=False)
        count = len(channel.sent)
        await self.text("不合法的自由文本")
        self.assertEqual(len(channel.sent), count)

    async def test_approval_cannot_be_granted_with_plain_text(self):
        c, channel = await self.open()
        request = {
            "type": "approval_request",
            "request_id": "turn:a1",
            "turn_id": "turn",
            "command": "write file",
            "kind": "file",
        }
        channel.emit(
            dict(channel.state, type="runtime_state", approval=request, phase="waiting_approval")
        )
        channel.emit(request)
        await self.settle()
        card_id = next(reversed(self.transport.messages))
        await self.text("允许")
        self.assertFalse(any(message["type"] == "approval_response" for message in channel.sent))
        await self.click(1, card_id)
        self.assertEqual(
            channel.sent[-1],
            {"type": "approval_response", "request_id": "turn:a1", "approved": False},
        )

    async def test_expired_request_cannot_answer_a_new_question(self):
        c, channel = await self.open()
        await self.question(c, channel)
        card_id = next(reversed(self.transport.messages))
        token = self.transport.messages[card_id][1].buttons[0].token
        channel.emit(dict(channel.state, type="runtime_state", question=None, phase="running"))
        await self.settle()
        await self.controller.receive_action("chat", "ou_owner", card_id, token)
        self.assertFalse(
            any(message["type"] == "user_question_response" for message in channel.sent)
        )

    async def test_running_text_is_steer_and_cancel_keeps_turn_id(self):
        c, channel = await self.open()
        await self.text("开始工作")
        await self.settle()
        turn_id = channel.sent[-1]["turn_id"]
        await self.text("补充要求")
        self.assertEqual(channel.sent[-1]["type"], "user_steer")
        self.assertEqual(channel.sent[-1]["turn_id"], turn_id)
        await self.text("/cancel")
        self.assertEqual(channel.sent[-1], {"type": "cancel", "turn_id": turn_id})

    async def upload(self, attachments, *, text="", user="ou_owner", message_id=None):
        await self.controller.receive_message(
            "chat", user, text, message_id or str(uuid4()), attachments,
        )

    async def test_uploads_image_and_file_through_existing_user_turn(self):
        c, channel = await self.open()
        self.transport.resources = {"image-key": png_bytes(4, 3), "file-key": b"a,b\n1,2"}
        await self.upload([
            {"type": "image", "key": "image-key", "filename": "image"},
            {"type": "file", "key": "file-key", "filename": "report.csv"},
        ], text="分析这些附件", message_id="upload-1")
        turn = channel.sent[-1]
        self.assertEqual((turn["type"], turn["text"]), ("user_turn", "分析这些附件"))
        parts = parse_attachments(turn["attachments"], self.workspace)
        self.assertEqual([part.type for part in parts], ["image", "file"])
        self.assertTrue(parts[0].path.endswith(".png"))
        self.assertEqual(parts[1].filename, "report.csv")
        self.assertEqual(self.workspace.resolve_path(parts[1].path).read_bytes(), b"a,b\n1,2")
        self.assertTrue(all(item[0] == "upload-1" for item in self.transport.downloads))
        self.assertTrue(all(not item[2].exists() for item in self.transport.downloads))
        count = len(channel.sent)
        await self.upload([{"type": "image", "key": "image-key", "filename": "image"}], message_id="upload-1")
        self.assertEqual(len(channel.sent), count)
        self.assertEqual(len(self.transport.downloads), 2)

    async def test_attachment_only_input_starts_a_turn(self):
        c, channel = await self.open()
        self.transport.resources["file-key"] = b"hello"
        await self.upload([{"type": "file", "key": "file-key", "filename": "notes.txt"}])
        self.assertEqual(channel.sent[-1]["text"], "")
        self.assertEqual(channel.sent[-1]["attachments"][0]["type"], "file")

    async def test_upload_checks_identity_binding_and_busy_state_before_download(self):
        attachment = [{"type": "image", "key": "image-key", "filename": "image"}]
        await self.upload(attachment, user="outsider")
        self.assertEqual(self.controller.conversations, {})
        await self.upload(attachment)
        self.assertEqual(self.process.channels, [])
        c, channel = await self.open()
        await self.text("开始")
        count = len(channel.sent)
        await self.upload(attachment, text="/new")
        self.assertEqual(len(channel.sent), count)
        self.assertEqual(self.transport.downloads, [])
        self.assertIn("任务结束", next(reversed(self.transport.messages.values()))[1].text)

    async def test_failed_upload_cleans_stored_and_temporary_files_without_starting_turn(self):
        c, channel = await self.open()
        self.transport.resources["first"] = b"hello"
        original = self.transport.download_attachment

        async def download(message_id, attachment, path):
            if attachment["key"] == "second":
                path.write_bytes(b"partial")
                raise RuntimeError("download failed")
            await original(message_id, attachment, path)

        with patch.object(self.transport, "download_attachment", side_effect=download):
            await self.upload([
                {"type": "file", "key": "first", "filename": "first.txt"},
                {"type": "file", "key": "second", "filename": "second.txt"},
            ])
        self.assertFalse(any(message["type"] == "user_turn" for message in channel.sent))
        self.assertEqual(list((self.root / ".nosis/attachments").iterdir()), [])
        self.assertFalse(self.transport.downloads[0][2].parent.exists())
        self.assertIn("download failed", next(reversed(self.transport.messages.values()))[1].text)

    async def test_takeover_during_download_prevents_turn_and_removes_upload(self):
        c, channel = await self.open()
        self.transport.resources["key"] = b"hello"
        original = self.transport.download_attachment

        async def download(message_id, attachment, path):
            await original(message_id, attachment, path)
            await c.runtime.attach(0, "gui", takeover=True)

        with patch.object(self.transport, "download_attachment", side_effect=download):
            await self.upload([{"type": "file", "key": "key", "filename": "first.txt"}])
        self.assertFalse(any(message["type"] == "user_turn" for message in channel.sent))
        self.assertEqual(list((self.root / ".nosis/attachments").iterdir()), [])

    async def test_tool_media_delivers_images_and_files_and_reports_failures(self):
        c, channel = await self.open()
        image = self.root / "generated.png"
        image.write_bytes(png_bytes(3, 2))
        document = self.root / "report.txt"
        document.write_text("report", encoding="utf-8")
        attachments = [
            {"type": "image", "path": "generated.png", "filename": "generated.png"},
            {"type": "file", "path": "../outside.txt", "filename": "outside.txt"},
            {"type": "file", "path": "report.txt", "filename": "report.txt"},
        ]
        channel.emit({"type": "tool_media", "turn_id": "t1", "attachments": attachments, "present_to_user": True})
        await self.settle()
        self.assertEqual([item[1]["type"] for item in self.transport.attachments], ["image", "file"])
        self.assertEqual(self.transport.attachments[1][2], b"report")
        self.assertTrue(any(card.title == "附件发送失败" for _, card in self.transport.messages.values()))
        channel.emit({"type": "assistant_message", "turn_id": "t1", "model_call_index": 1, "content": "已完成"})
        await self.settle()
        self.assertIn(("chat", "已完成"), self.transport.texts.values())

    async def test_context_media_is_not_sent_until_explicitly_presented(self):
        c, channel = await self.open()
        path = self.workspace.resolve_path(".nosis/attachments/screenshot.png")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png_bytes(3, 2))
        attachment = {"type": "image", "path": ".nosis/attachments/screenshot.png", "filename": "screenshot.png"}
        channel.emit({"type": "tool_media", "turn_id": "observe", "attachments": [attachment], "present_to_user": False})
        await self.settle()
        self.assertEqual(self.transport.attachments, [])
        channel.emit({"type": "tool_media", "turn_id": "present", "attachments": [attachment], "present_to_user": True})
        await self.settle()
        self.assertEqual(len(self.transport.attachments), 1)
        self.assertFalse(c.reader.done())

    async def test_running_session_cannot_be_replaced(self):
        c, channel = await self.open()
        await self.text("开始工作")
        session_id = c.session_id
        await self.text("/new")
        self.assertEqual(c.session_id, session_id)
        self.assertEqual(len(self.process.channels), 1)

    async def test_gui_takeover_revokes_mobile_and_explicit_takeover_restores_it(self):
        c, channel = await self.open()
        runtime = c.runtime
        attachment = await asyncio.wait_for(runtime.attach(0, "gui", takeover=True), 2)
        queue = attachment[0]
        await self.settle()
        count = len(channel.sent)
        await self.text("不应执行")
        self.assertEqual(len(channel.sent), count)

        async def gui_detach():
            while (await queue.get()) is not None:
                pass
            await runtime.detach(queue, "gui")

        task = asyncio.create_task(gui_detach())
        await asyncio.wait_for(self.text("/takeover"), 2)
        await task
        self.assertTrue(runtime.owns_attachment(c.attachment_id))

    async def test_reconnect_renders_pending_question_from_runtime_snapshot(self):
        c, channel = await self.open()
        request = await self.question(c, channel)
        request["progress"] = {"current": 2, "total": 3}
        channel.emit(dict(channel.state, question=request))
        await self.settle()
        await self.controller._detach(c)
        await self.controller._open(c, c.session_id)
        self.assertEqual(
            next(reversed(self.transport.messages.values()))[1].title,
            "请做选择（第 2/3 题）",
        )

    async def test_terminal_event_clears_receipt_and_delivers_assistant_output(self):
        c, channel = await self.open()
        await self.text("工作")
        receipt = c.receipt
        card_count = len(self.transport.messages)
        self.assertIsNotNone(receipt)
        self.assertFalse(any(card.title == "Nosis 正在处理" for _, card in self.transport.messages.values()))
        channel.emit(
            {
                "type": "assistant_message",
                "content": "完成内容",
                "turn_id": "turn",
                "model_call_index": 0,
            }
        )
        channel.emit({"type": "turn_completed"})
        await self.settle()
        self.assertTrue(any(text == "完成内容" for _, text in self.transport.texts.values()))
        self.assertFalse(
            any(card.text == "完成内容" for _, card in self.transport.messages.values())
        )
        self.assertIsNone(c.receipt)
        self.assertIn(receipt, self.transport.removed_reactions)
        self.assertEqual(len(self.transport.messages), card_count)
        self.assertEqual(self.transport.closed_streams, ["text0"])

    async def test_assistant_deltas_stream_as_text_without_reasoning_or_duplicate_final_message(
        self,
    ):
        c, channel = await self.open()
        channel.emit(
            {
                "type": "reasoning_delta",
                "text": "private reasoning",
                "turn_id": "turn",
                "model_call_index": 0,
            }
        )
        channel.emit(
            {"type": "assistant_delta", "text": "第一段", "turn_id": "turn", "model_call_index": 0}
        )
        await asyncio.wait_for(self.transport.text_changed.wait(), 2)
        self.assertEqual(list(self.transport.texts.values()), [("chat", "第一段")])
        self.transport.text_changed.clear()
        channel.emit(
            {"type": "assistant_delta", "text": "第二段", "turn_id": "turn", "model_call_index": 0}
        )
        channel.emit(
            {
                "type": "assistant_message",
                "content": "第一段第二段",
                "turn_id": "turn",
                "model_call_index": 0,
            }
        )
        await asyncio.wait_for(self.transport.text_changed.wait(), 2)
        self.assertEqual(list(self.transport.texts.values()), [("chat", "第一段第二段")])
        self.assertEqual(len(self.transport.texts), 1)
        self.assertNotIn("private reasoning", str(self.transport.texts))


class MobileServiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_closes_presentations_before_the_transport(self):
        service = MobileService.__new__(MobileService)
        order = []

        class Controller:
            async def close(self):
                order.append("cards_and_receipts")
                raise RuntimeError("close failed")

        class ChannelTransport:
            async def close(self):
                order.append("transport")

        service.channels = [(ChannelTransport(), Controller())]
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            await service.close()
        self.assertEqual(order, ["cards_and_receipts", "transport"])


class BindingsTest(unittest.TestCase):
    def test_duplicate_receipts_do_not_write_in_any_state(self):
        with tempfile.TemporaryDirectory() as directory:
            bindings = Bindings(Path(directory) / "im_bindings.json")
            record = bindings.receive("feishu", "chat", "owner", "run", "message", ())
            for status in ("received", "submitted", "completed"):
                with self.subTest(status=status):
                    bindings.mark(record, status)
                    with patch("interfaces.mobile.bindings.atomic_write_text") as write:
                        self.assertIs(bindings.receive("feishu", "chat", "owner", "run", "message", ()), record)
                    write.assert_not_called()

    def test_failed_receipt_write_is_not_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "im_bindings.json"
            bindings = Bindings(path)
            with patch("interfaces.mobile.bindings.atomic_write_text", side_effect=OSError("disk unavailable")):
                with self.assertRaises(OSError):
                    bindings.receive("feishu", "chat", "owner", "run", "message", ())
            self.assertEqual(bindings.messages, {})
            record = bindings.receive("feishu", "chat", "owner", "run", "message", ())
            self.assertEqual(list(Bindings(path).messages.values()), [record])

    def test_failed_turn_mapping_write_is_not_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "im_bindings.json"
            bindings = Bindings(path)
            record = bindings.receive("feishu", "chat", "owner", "run", "message", ())
            with patch("interfaces.mobile.bindings.atomic_write_text", side_effect=OSError("disk unavailable")):
                with self.assertRaises(OSError):
                    bindings.prepare_turn(record, directory, "session")
            self.assertIsNone(record["turn"])
            turn = bindings.prepare_turn(record, directory, "session")
            self.assertEqual(list(Bindings(path).messages.values())[0]["turn"], turn)


class ConfigurationTest(unittest.TestCase):
    def test_dotenv_overrides_process_environment_without_interpolation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "im_channels.json").write_text(
                json.dumps(
                    {
                        "channels": [
                            {
                                "type": "feishu",
                                "id": "personal",
                                "app_id": "${APP_ID}",
                                "app_secret": "${SECRET}",
                                "allowed_users": ["ou_owner"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (root / ".env").write_text(
                "APP_ID=dotenv-app\nSECRET=${OTHER}\nOTHER=expanded-secret\n",
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"APP_ID": "process-app", "SECRET": "process-secret"}):
                config = load_channels(root)[0]
            self.assertEqual(config.app_id, "dotenv-app")
            self.assertEqual(config.app_secret, "${OTHER}")

            (root / ".env").write_text("SECRET=\n", encoding="utf-8")
            with patch.dict("os.environ", {"APP_ID": "process-app", "SECRET": "process-secret"}):
                with self.assertRaisesRegex(ValueError, "app_secret must be a non-empty string"):
                    load_channels(root)

    def test_credentials_support_env_and_never_appear_in_repr(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "im_channels.json").write_text(
                json.dumps(
                    {
                        "channels": [
                            {
                                "type": "feishu",
                                "id": "personal",
                                "app_id": "cli_test",
                                "app_secret": "${FEISHU_SECRET}",
                                "allowed_users": ["ou_owner"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"FEISHU_SECRET": "secret-value"}):
                configs = load_channels(root)
            self.assertEqual(configs[0].app_secret, "secret-value")
            self.assertNotIn("secret-value", repr(configs[0]))
            self.assertEqual(configs[0].allowed_users, ("ou_owner",))

    def test_missing_config_is_optional(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(load_channels(Path(directory)), [])

    def test_card_uses_opaque_callback_values(self):
        card = render_card(Card("Question", "Text", [Button("Answer", "opaque-token")]))
        self.assertEqual(card["elements"][1]["actions"][0]["value"], {"token": "opaque-token"})
        self.assertTrue(card["config"]["update_multi"])
