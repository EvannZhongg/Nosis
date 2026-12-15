"""Mobile commands and presentation over the shared frontend Session Host."""

import asyncio
import json
import logging
import secrets
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from agent_core import JsonlSessionStore, Workspace
from agent_runtime.attachments import store_attachment
from interfaces.session_host import ActiveSession, ActiveSessionRegistry, SessionAttachment

from .bindings import Bindings
from .views import Button, Card, Transport
from .streaming import TextStream

log = logging.getLogger(__name__)
HELP = (
    "先用 /workspaces 选择工作区，再用 /new 新建或 /sessions 恢复会话。\n"
    "/status 查看状态 · /cancel 取消提问或停止执行 · /takeover 接管当前会话\n"
    "支持发送图片、文件和图文消息；执行期间文字可作为补充指令，附件请在任务结束后发送。\n"
    "提问期间可选择选项并补充文字，在卡片中确认或取消当前题。"
)
COMMANDS = [
    ("/workspaces", "选择工作区"),
    ("/sessions", "选择会话"),
    ("/new", "新建会话"),
    ("/permissions", "会话权限"),
    ("/model", "切换模型"),
    ("/provider", "配置概览"),
    ("/refresh", "刷新运行环境"),
    ("/status", "当前状态"),
    ("/cancel", "取消提问或停止执行"),
    ("/takeover", "接管会话"),
    ("/help", "使用帮助"),
]
PERMISSIONS = {
    "ask_for_approval": "逐项审批",
    "workspace_access": "工作区访问",
    "full_access": "完全访问",
}
MAX_INBOUND_ATTACHMENT_BYTES = 100 * 1024 * 1024
ATTACHMENT_PROCESSING_SECONDS = 60
PHASES = {
    "inactive": "待启动",
    "starting": "准备中",
    "idle": "空闲",
    "running": "执行中",
    "waiting_approval": "等待审批",
    "waiting_user": "等待回复",
    "failed": "失败",
    "unknown": "未知",
}


def _page_actions(
    actions: list[dict],
    command: str | dict,
    page_text: str | int,
) -> tuple[int, list[dict]]:
    page = int(page_text) if page_text else 1
    if page < 1:
        raise ValueError("页码必须大于 0。")
    visible = actions[(page - 1) * 8 : page * 8]
    if page * 8 < len(actions):
        next_page = (
            {"kind": "command", "value": f"{command} {page + 1}"}
            if isinstance(command, str) else {**command, "page": page + 1}
        )
        visible.append({**next_page, "label": "下一页"})
    return page, visible


@dataclass
class Conversation:
    key: str
    chat_id: str
    user_id: str
    workspace: str | None = None
    session_id: str | None = None
    runtime: ActiveSession | None = None
    attachment: SessionAttachment | None = None
    reader: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    actions: dict[str, tuple[dict, str | None]] = field(default_factory=dict)
    interactions: dict[str, str] = field(default_factory=dict)
    question_drafts: dict[str, dict] = field(default_factory=dict)
    receipt: tuple[str, str] | None = None
    settings_requests: dict[str, tuple[str, str]] = field(default_factory=dict)
    streams: dict[tuple[str, int], TextStream] = field(default_factory=dict)
    attachment_id: str = field(default_factory=lambda: f"im:{uuid4()}")
    inbound: dict | None = None


class MobileController:
    def __init__(
        self,
        channel_id: str,
        allowed_users: tuple[str, ...],
        transport: Transport,
        host: ActiveSessionRegistry,
        store: JsonlSessionStore,
        bindings: Bindings,
        workspace: Workspace,
    ) -> None:
        self.channel_id = channel_id
        self.allowed_users = allowed_users
        self.transport = transport
        self.host = host
        self.store = store
        self.bindings = bindings
        self.workspace = str(workspace.path)
        self.conversations: dict[str, Conversation] = {}

    def _conversation(self, chat_id: str, user_id: str) -> Conversation:
        key = json.dumps([self.channel_id, chat_id, user_id])
        if key not in self.conversations:
            saved = self.bindings.get(key)
            self.conversations[key] = Conversation(
                key,
                chat_id,
                user_id,
                saved.get("workspace"),
                saved.get("session_id"),
            )
        return self.conversations[key]

    def authorized(self, user_id: str) -> bool:
        if user_id in self.allowed_users:
            return True
        log.warning("Rejected Feishu identity: channel=%s open_id=%s", self.channel_id, user_id)
        return False

    async def receive_message(
        self, chat_id: str, user_id: str, text: str, message_id: str,
        attachments: list[dict] | tuple = (),
    ) -> None:
        if not self.authorized(user_id):
            return
        conversation = self._conversation(chat_id, user_id)
        async with conversation.lock:
            record = self.bindings.receive(self.channel_id, chat_id, user_id, text, message_id, attachments)
            if record["status"] == "completed":
                return
            conversation.inbound = record
            try:
                if record["control"] is not None:
                    await self._recover_control(conversation, record)
                    return
                if record["turn"] is not None and await self._submitted(record):
                    if record["status"] == "submitted" and conversation.session_id == record["turn"]["session_id"]:
                        await self._attached(conversation)
                    return
                if attachments:
                    await self._input(conversation, text.strip(), attachments, message_id)
                else:
                    await self._text(conversation, text.strip())
                if record["turn"] is None and record["status"] != "completed":
                    self.bindings.mark(record, "completed")
            except (ValueError, OSError, RuntimeError) as error:
                if isinstance(error, ValueError):
                    self.bindings.mark(record, "completed")
                await self._show(conversation, "无法完成操作", str(error))
            finally:
                conversation.inbound = None

    def _send_control(self, c: Conversation, runtime: ActiveSession, message: dict) -> None:
        if c.inbound:
            self.bindings.prepare_control(c.inbound, c.session_id, message)
        runtime.send(message)
        if c.inbound:
            self.bindings.mark(c.inbound, "completed")

    async def _recover_control(self, c: Conversation, record: dict) -> None:
        control = record["control"]
        runtime = await self.host.get(control["session_id"])
        message = control["message"]
        if runtime is not None and not runtime.done and c.session_id == control["session_id"]:
            runtime = await self._attached(c)
        question = runtime.state["question"] if runtime is not None else None
        current = (
            question is not None and question["request_id"] == message["request_id"]
            if message["type"]
            in {"user_question_response", "user_question_cancel", "question_text"}
            else runtime is not None and runtime.turn_id == message["turn_id"]
        )
        if current and message["type"] == "question_text":
            draft = c.question_drafts.get(message["request_id"])
            current = (
                draft is not None
                and question["question"]["id"] == message["question_id"]
            )
        if runtime is None or runtime.done or c.session_id != control["session_id"] or not current:
            self.bindings.mark(record, "completed")
            await self._show(c, "请求已结束", "原任务或提问已结束，请查看当前状态。")
            return
        if message["type"] == "question_text":
            await self._edit_question_text(c, question, message["text"])
        else:
            self._send_control(c, runtime, message)

    async def _submitted(self, record: dict) -> bool:
        turn = record["turn"]
        runtime = await self.host.get(turn["session_id"])
        if runtime is not None and not runtime.done and runtime.turn_id == turn["turn_id"]:
            self.bindings.mark(record, "submitted")
            return True
        stored = self.store.load(turn["session_id"], recover=False)
        if turn["turn_id"] in stored.turns:
            self.bindings.mark(record, "completed")
            return True
        return False

    async def recover(self) -> None:
        for record in list(self.bindings.messages.values()):
            if record["channel_id"] == self.channel_id and record["status"] != "completed":
                await self.receive_message(record["chat_id"], record["user_id"], record["text"],
                                           record["message_id"], record["attachments"])
        for c in self.conversations.values():
            if c.runtime is not None and not c.runtime.done and c.runtime.owns_attachment(c.attachment_id):
                await self._deliver_event(c, c.runtime, c.runtime.state)

    async def receive_action(self, chat_id: str, user_id: str, message_id: str, token: str) -> None:
        if not self.authorized(user_id):
            return
        conversation = self._conversation(chat_id, user_id)
        async with conversation.lock:
            entry = conversation.actions.get(token)
            if entry is None or entry[1] != message_id:
                await self._show(conversation, "操作已失效", "请使用命令重新打开，或查看当前提问。")
                return
            action = entry[0]
            try:
                await self._action(conversation, action)
                if action["kind"] == "question":
                    return
            except (ValueError, OSError, RuntimeError) as error:
                await self._show(conversation, "无法完成操作", str(error))
                return
            conversation.actions = {
                key: value for key, value in conversation.actions.items() if value[1] != message_id
            }
            await self.transport.update(
                message_id, Card("已处理", action.get("label", "操作已提交"))
            )

    async def _show(
        self,
        c: Conversation,
        title: str,
        text: str,
        actions: list[dict] | None = None,
        *,
        message_id: str | None = None,
    ) -> str:
        buttons = []
        tokens = []
        for action in actions or []:
            token = secrets.token_urlsafe(24)
            tokens.append(token)
            c.actions[token] = (action, None)
            buttons.append(Button(action["label"], token))
        try:
            if message_id is None:
                message_id = await self.transport.send(
                    c.chat_id, Card(title, text, buttons)
                )
            else:
                await self.transport.update(message_id, Card(title, text, buttons))
                c.actions = {
                    key: value
                    for key, value in c.actions.items()
                    if value[1] != message_id
                }
        except BaseException:
            for token in tokens:
                c.actions.pop(token, None)
            raise
        for token in tokens:
            c.actions[token] = (c.actions[token][0], message_id)
        return message_id

    def _save(self, c: Conversation) -> None:
        self.bindings.save(c.key, c.workspace, c.session_id)

    def _assert_idle(self, c: Conversation) -> None:
        if c.runtime is not None and c.runtime.running:
            raise ValueError("当前会话正在执行，请先 /cancel 或等待完成。")

    async def _text(self, c: Conversation, text: str) -> None:
        if not text:
            return
        command, _, argument = text.partition(" ")
        if text == "/":
            c.actions = {
                key: value
                for key, value in c.actions.items()
                if value[0]["kind"] in {"approval", "question"}
            }
            await self._show(
                c,
                "可用命令",
                "点击执行命令，也可以直接发送命令文字。",
                [
                    {"kind": "command", "value": value, "label": f"{value} · {label}"}
                    for value, label in COMMANDS
                ],
            )
        elif command in {"/help", "/start"}:
            await self._show(
                c,
                "Nosis",
                HELP + "\n\n" + "\n".join(f"{value}：{label}" for value, label in COMMANDS),
            )
        elif command == "/workspaces":
            workspaces = list(
                dict.fromkeys(
                    [
                        self.workspace,
                        *[str(group["workspace"]) for group in self.store.list_sessions()],
                    ]
                )
            )
            await self._menu(c, "选择工作区", workspaces, "workspace", argument)
        elif command == "/sessions":
            if c.workspace is None:
                await self._text(c, "/workspaces")
                return
            sessions = self.store.list_workspace_sessions(c.workspace)
            await self._menu(c, "选择会话", sessions, "session", argument)
        elif command == "/new":
            self._assert_idle(c)
            if c.workspace is None:
                await self._text(c, "/workspaces")
                return
            await self._open(c, str(uuid4()))
            await self._show(c, "新会话已就绪", self._status(c))
        elif command == "/permissions":
            runtime = await self._attached(c)
            await self._show(
                c,
                "当前会话权限",
                f"当前：{PERMISSIONS[runtime.state['permission_preset']]}\n完全访问允许在宿主能力范围内执行操作。",
                [
                    {
                        "kind": "permission",
                        "value": value,
                        "label": label,
                        "session_id": c.session_id,
                    }
                    for value, label in PERMISSIONS.items()
                ],
            )
        elif command in {"/model", "/provider"}:
            if command == "/model":
                self._assert_idle(c)
            runtime = await self._attached(c)
            request_id = str(uuid4())
            c.settings_requests[request_id] = (command, argument)
            runtime.send({"type": "settings_get", "request_id": request_id})
        elif command == "/refresh":
            self._assert_idle(c)
            runtime = await self._attached(c)
            runtime.send({"type": "runtime_refresh"})
            await self._show(c, "正在刷新运行环境", "完成后会通知你。")
        elif command == "/status":
            runtime = await self.host.get(c.session_id) if c.session_id else None
            await self._show(c, "当前会话", self._status(c, runtime.state if runtime and not runtime.done else None))
        elif command == "/takeover":
            if c.session_id is None:
                raise ValueError("请先选择会话。")
            await self._open(c, c.session_id, takeover=True)
            await self._show(c, "已接管会话", self._status(c))
        elif command == "/cancel":
            runtime = await self._attached(c)
            if runtime.state["question"] is not None:
                await self._cancel_question(c, runtime.state["question"])
            elif runtime.turn_id is None:
                await self._show(c, "当前会话", "没有正在执行的任务。")
            else:
                self._send_control(c, runtime, {"type": "cancel", "turn_id": runtime.turn_id})
        elif command.startswith("/"):
            await self._text(c, "/")
        else:
            await self._input(c, text)

    async def _input(
        self, c: Conversation, text: str,
        attachments: list[dict] | tuple = (), message_id: str = "",
    ) -> None:
        if c.session_id is None:
            await self._show(c, "先选择会话", HELP)
            await self._text(c, "/workspaces" if c.workspace is None else "/sessions")
            return
        runtime = await self._attached(c)
        retry_turn = c.inbound["turn"] if c.inbound else None
        if retry_turn and retry_turn["session_id"] != c.session_id:
            raise ValueError("消息所属会话已变更，请先恢复原会话后重发。")
        if retry_turn and runtime.running:
            raise ValueError("原消息尚未提交，请等待当前任务结束后重试。")
        if attachments and runtime.running:
            raise ValueError("当前会话正在执行，附件请在任务结束后重新发送；提问请回复文字或点击选项。")
        question = runtime.state["question"]
        if question is not None:
            draft = c.question_drafts[question["request_id"]]
            item = question["question"]
            if not item["allow_free_text"]:
                raise ValueError("请点击当前提问卡片中的选项。")
            await self._edit_question_text(c, question, text)
        elif runtime.state["approval"] is not None:
            raise ValueError("请使用审批卡片中的允许或拒绝按钮。")
        elif runtime.running:
            self._send_control(c, runtime, {
                "type": "user_steer", "turn_id": runtime.turn_id,
                "steer_id": str(uuid4()), "text": text,
            })
        else:
            workspace = Workspace(Path(runtime.state["workspace"]))
            turn = self.bindings.prepare_turn(c.inbound, str(workspace.path), c.session_id) if c.inbound else None
            if turn and turn["session_id"] != c.session_id:
                raise ValueError("消息所属会话已变更，请先恢复原会话后重发。")
            stored = []
            submitted = False
            try:
                if c.inbound:
                    try:
                        incoming = c.inbound["message_id"]
                        reaction = await self.transport.react(incoming, "OnIt")
                        c.receipt = (incoming, reaction)
                    except Exception:
                        log.exception("Mobile receipt failed: %s", c.key)
                if attachments:
                    async with asyncio.timeout(ATTACHMENT_PROCESSING_SECONDS):
                        await self._download(message_id, attachments, workspace, stored)
                if not runtime.owns_attachment(c.attachment_id):
                    raise ValueError("会话已由其他端接管。可使用 /takeover 接管。")
                runtime.send({
                    "type": "user_turn", "turn_id": turn["turn_id"] if turn else str(uuid4()), "text": text,
                    **({"attachments": stored} if stored else {}),
                })
                submitted = True
                if c.inbound:
                    self.bindings.mark(c.inbound, "submitted")
            except BaseException:
                if not submitted:
                    await self._clear_receipt(c)
                    for attachment in stored:
                        workspace.resolve_path(attachment["path"]).unlink(missing_ok=True)
                raise

    async def _clear_receipt(self, c: Conversation) -> None:
        if c.receipt is not None:
            message_id, reaction_id = c.receipt
            c.receipt = None
            try:
                await self.transport.unreact(message_id, reaction_id)
            except Exception:
                log.exception("Mobile receipt removal failed: %s", c.key)

    async def _download(self, message_id: str, attachments, workspace: Workspace, stored: list) -> None:
        total = 0
        with tempfile.TemporaryDirectory(prefix="nosis-feishu-") as directory:
            for index, attachment in enumerate(attachments):
                path = Path(directory) / str(index)
                await self.transport.download_attachment(message_id, attachment, path)
                total += path.stat().st_size
                if total > MAX_INBOUND_ATTACHMENT_BYTES:
                    raise ValueError("本条消息的附件总大小不能超过 100 MiB。")
                with path.open("rb") as source:
                    stored.append(store_attachment(source, workspace, attachment["filename"]))

    async def _menu(
        self, c: Conversation, title: str, entries: list, kind: str, page_text: str
    ) -> None:
        c.actions = {
            key: value
            for key, value in c.actions.items()
            if value[0]["kind"] in {"approval", "question"}
        }
        actions = []
        for entry in entries:
            label = entry if isinstance(entry, str) else entry["title"]
            value = entry if isinstance(entry, str) else entry["session_id"]
            actions.append({"kind": kind, "value": value, "label": label, "workspace": c.workspace})
        command = "/workspaces" if kind == "workspace" else "/sessions"
        page, actions = _page_actions(actions, command, page_text)
        if kind == "session":
            actions.append({"kind": "command", "value": "/new", "label": "新建会话"})
        await self._show(c, title, f"第 {page} 页 · {len(entries)} 项", actions)

    async def _action(self, c: Conversation, action: dict) -> None:
        kind = action["kind"]
        if kind == "command":
            await self._text(c, action["value"])
        elif kind == "workspace":
            self._assert_idle(c)
            await self._detach(c)
            c.workspace, c.session_id = action["value"], None
            c.actions.clear()
            self._save(c)
            await self._text(c, "/sessions")
        elif kind == "session":
            self._assert_idle(c)
            if c.workspace != action["workspace"]:
                raise ValueError("工作区已切换，请重新选择会话。")
            await self._open(c, action["value"])
            await self._show(c, "会话已就绪", self._status(c))
        elif kind in {"permission", "model", "model_list"}:
            runtime = await self._attached(c)
            if action["session_id"] != c.session_id:
                raise ValueError("会话已切换，请重新打开命令菜单。")
            if kind == "permission":
                runtime.send({"type": "permission_set", "preset": action["value"]})
            elif kind == "model_list":
                self._assert_idle(c)
                name = action["provider"]
                choices = [
                    {"kind": "model", "session_id": c.session_id, "value": f"{name}/{alias}",
                     "label": alias if alias == model else f"{alias} · {model}"}
                    for alias, model in action["models"]
                ]
                page, visible = _page_actions(choices, action, action["page"])
                visible.append({"kind": "command", "value": "/model", "label": "返回服务商"})
                await self._show(c, f"{name} · 选择模型", f"当前：{runtime.state['model_ref']} · 第 {page} 页", visible)
            else:
                self._assert_idle(c)
                runtime.send({"type": "model_set", "model_ref": action["value"]})
        elif kind in {"approval", "question"}:
            runtime = await self._attached(c)
            field_name = "approval" if kind == "approval" else "question"
            request = runtime.state[field_name]
            if (
                request is None
                or request["request_id"] != action["request_id"]
                or c.session_id != action["session_id"]
            ):
                raise ValueError("该请求已结束，请查看当前状态。")
            if kind == "question":
                draft = c.question_drafts[request["request_id"]]
                item = request["question"]
                if action["question_id"] != item["id"]:
                    raise ValueError("该问题已回答，请使用当前卡片。")
                operation = action["operation"]
                if operation == "cancel":
                    await self._cancel_question(c, request)
                    return
                if operation == "select":
                    option_id = action["option_id"]
                    selected = draft["selected"]
                    if option_id in selected:
                        selected.remove(option_id)
                    elif item["multiple"]:
                        selected.append(option_id)
                    else:
                        draft["selected"] = [option_id]
                    await self._render_question(c, request)
                    return
                if operation == "clear_text":
                    draft["text"] = ""
                    await self._render_question(c, request)
                    return
                if not draft["selected"] and not draft["text"].strip():
                    raise ValueError("请选择选项或填写文字后确认。")
                answer = {
                    "question_id": item["id"],
                    "option_ids": list(draft["selected"]),
                }
                if draft["text"].strip():
                    answer["text"] = draft["text"].strip()
                await self._answer_question(c, request, answer)
                return
            runtime.send(
                {
                    "type": "approval_response",
                    "request_id": request["request_id"],
                    **action["response"],
                }
            )

    async def _attached(self, c: Conversation) -> ActiveSession:
        if c.runtime is None or c.runtime.done or (c.reader is not None and c.reader.done()):
            if c.session_id is None:
                raise ValueError("请先选择会话。")
            await self._open(c, c.session_id)
        if not c.runtime.owns_attachment(c.attachment_id):
            raise ValueError("该会话已由其他端控制。使用 /takeover 显式接管。")
        return c.runtime

    async def _open(self, c: Conversation, session_id: str, *, takeover: bool = False) -> None:
        bound = self.store.workspace_for(session_id)
        workspace = Workspace(Path(bound or c.workspace))
        runtime, created = await self.host.open_or_attach(
            session_id,
            {
                "type": "open_session",
                "session_id": session_id,
                "workspace": str(workspace.path),
                "model_ref": None,
            },
            workspace.path,
            attach_only=False,
        )
        # Detach our old subscription before reattaching to the same Session.
        await self._detach(c)
        attachment = await self.host.subscribe(runtime, c.attachment_id, created=created, takeover=takeover)
        if attachment is None:
            c.workspace, c.session_id = str(workspace.path), session_id
            self._save(c)
            raise ValueError("会话由其他端控制。可使用 /takeover 接管。")
        c.workspace, c.session_id = str(workspace.path), session_id
        c.runtime, c.attachment = runtime, attachment
        c.actions.clear()
        self._save(c)
        if (failure := attachment.failure) is not None:
            attachment.acknowledge(failure)
            await self._detach(c)
            raise RuntimeError(failure["error"]["message"])
        c.reader = asyncio.create_task(self._read(c, attachment))
        for field_name in ("approval", "question"):
            request = attachment.state.get(field_name)
            if request is not None:
                await self._interaction(c, request)

    async def _detach(self, c: Conversation) -> None:
        if c.attachment is not None:
            await c.attachment.close()
        if c.reader is not None and c.reader is not asyncio.current_task():
            c.reader.cancel()
            await asyncio.gather(c.reader, return_exceptions=True)
        c.interactions.clear()
        c.question_drafts.clear()
        c.actions.clear()
        c.settings_requests.clear()
        c.runtime = c.attachment = c.reader = None

    def _status(self, c: Conversation, state: dict | None = None) -> str:
        if state is None:
            state = c.runtime.state if c.runtime is not None and not c.runtime.done else {}
        return (
            f"工作区：{c.workspace or '未选择'}\n会话：{c.session_id or '未选择'}\n"
            f"状态：{PHASES[state.get('phase', 'unknown')]}\n模型：{state.get('model_ref') or '未知'}\n"
            f"权限：{PERMISSIONS.get(state.get('permission_preset'), '随会话恢复')}"
        )

    async def _interaction(self, c: Conversation, request: dict) -> None:
        request_id = request["request_id"]
        for previous in list(c.interactions):
            if previous != request_id:
                await self._resolve(c, previous, "请求已结束。")
        if request_id in c.interactions:
            return
        if request["type"] == "user_question":
            c.question_drafts[request_id] = {"selected": [], "text": ""}
            await self._render_question(c, request)
            return
        actions = [
            {
                "kind": "approval",
                "session_id": c.session_id,
                "request_id": request_id,
                "label": label,
                "response": {"approved": approved},
            }
            for label, approved in (("允许本次", True), ("拒绝", False))
        ]
        c.interactions[request_id] = await self._show(
            c, "需要执行许可", request["command"], actions
        )

    async def _render_question(self, c: Conversation, request: dict) -> None:
        request_id = request["request_id"]
        draft = c.question_drafts[request_id]
        item = request["question"]
        actions = []
        for option in item["options"]:
            label = option["label"]
            if option.get("recommended"):
                label += "（推荐）"
            label = ("☑ " if option["id"] in draft["selected"] else "☐ ") + label
            actions.append(
                {"label": label, "operation": "select", "option_id": option["id"]}
            )
        actions.append({"label": "确认本题", "operation": "confirm"})
        if draft["text"]:
            actions.append({"label": "清除文字", "operation": "clear_text"})
        actions.append({"label": "取消本题", "operation": "cancel"})
        actions = [
            {
                "kind": "question",
                "session_id": c.session_id,
                "request_id": request_id,
                "question_id": item["id"],
                **action,
            }
            for action in actions
        ]
        text = item["question"]
        text += "\n可多选。" if item["multiple"] else "\n单选。"
        for option in item["options"]:
            if option.get("description"):
                text += f"\n{option['label']}：{option['description']}"
        if item["allow_free_text"]:
            text += "\n可发送文字补充或自定义答案，与所选项一起提交。"
        if draft["text"]:
            text += f"\n已填写文字：{draft['text']}"
        text += "\n点击确认本题继续。"
        c.interactions[request_id] = await self._show(
            c,
            f"请做选择（第 {request['progress']['current']}/{request['progress']['total']} 题）",
            text,
            actions,
            message_id=c.interactions.get(request_id),
        )

    async def _edit_question_text(
        self, c: Conversation, request: dict, text: str
    ) -> None:
        draft = c.question_drafts[request["request_id"]]
        item = request["question"]
        if c.inbound:
            self.bindings.prepare_control(
                c.inbound,
                c.session_id,
                {
                    "type": "question_text",
                    "request_id": request["request_id"],
                    "question_id": item["id"],
                    "text": text,
                },
            )
        draft["text"] = text
        await self._render_question(c, request)
        if c.inbound:
            self.bindings.mark(c.inbound, "completed")

    async def _answer_question(
        self, c: Conversation, request: dict, answer: dict
    ) -> None:
        self._send_control(
            c,
            c.runtime,
            {
                "type": "user_question_response",
                "request_id": request["request_id"],
                "answer": answer,
            },
        )
        await self._resolve(c, request["request_id"], "回答已提交。")

    async def _cancel_question(self, c: Conversation, request: dict) -> None:
        self._send_control(
            c,
            c.runtime,
            {
                "type": "user_question_cancel",
                "request_id": request["request_id"],
            },
        )
        await self._resolve(c, request["request_id"], "已取消本题。")

    async def _resolve(self, c: Conversation, request_id: str, text: str) -> None:
        c.question_drafts.pop(request_id, None)
        message_id = c.interactions.pop(request_id, None)
        if message_id is not None:
            c.actions = {key: value for key, value in c.actions.items() if value[1] != message_id}
            await self.transport.update(message_id, Card("请求已结束", text))

    async def _settings(self, c: Conversation, event: dict) -> None:
        request = c.settings_requests.pop(event.get("request_id"), None)
        if request is None or not c.runtime.owns_attachment(c.attachment_id):
            return
        if event["type"] == "settings_update_failed":
            await self._show(c, "读取配置失败", event["error"]["message"])
            return
        command, argument = request
        settings = event["settings"]
        providers = settings["providers"]
        if command == "/model":
            actions = [
                {
                    "kind": "model_list",
                    "session_id": c.session_id,
                    "provider": item["id"],
                    "models": [(alias, entry["model"]) for alias, entry in item["models"].items()],
                    "page": 1,
                    "label": f"{item['id']} · {len(item['models'])} 个模型",
                }
                for item in providers
            ]
            page, actions = _page_actions(actions, command, argument)
            await self._show(
                c, "选择服务商", f"当前：{c.runtime.state['model_ref']} · 第 {page} 页", actions
            )
        else:
            text = "\n".join(f"{item['id']}：{'、'.join(item['models'])}" for item in providers)
            for name, field_name in (
                ("Skills", "skills"),
                ("Plugins", "plugins"),
                ("MCP", "mcp_servers"),
            ):
                items = settings.get(field_name, [])
                text += f"\n\n{name}：" + (
                    "、".join(str(item.get("name") or item.get("id")) for item in items) or "无"
                )
            await self._show(c, "配置概览", text[:10000])

    async def _read(self, c: Conversation, attachment: SessionAttachment) -> None:
        async def deliver(event: dict) -> None:
            try:
                await self._deliver_event(c, attachment.runtime, event)
            except Exception:
                log.exception("Mobile event delivery failed: %s (%s)", c.key, event["type"])

        try:
            await attachment.relay(deliver)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Mobile event delivery failed: %s", c.key)
        finally:
            for stream in c.streams.values():
                await stream.abort()
            c.streams.clear()
            await self._clear_receipt(c)
            await attachment.close()

    async def _deliver_event(self, c: Conversation, runtime: ActiveSession, event: dict) -> None:
        kind = event["type"]
        if kind in {"settings_snapshot", "settings_update_failed"}:
            await self._settings(c, event)
        elif kind in {"permission_changed", "model_changed", "runtime_refreshed"}:
            await self._show(c, "运行设置已更新", self._status(c))
        elif kind == "runtime_refresh_failed":
            await self._show(c, "刷新失败", event["error"]["message"])
        elif kind in {"approval_request", "user_question"}:
            await self._interaction(c, event)
        elif kind in {"assistant_delta", "assistant_message"}:
            key = (event["turn_id"], event["model_call_index"])
            stream = c.streams.get(key)
            if stream is None:
                stream = c.streams[key] = TextStream(
                    self.transport, c.chat_id, lambda: self._clear_receipt(c)
                )
            if kind == "assistant_delta":
                stream.append(event["text"])
            else:
                await stream.finish(event["content"])
        elif kind == "tool_media" and event["present_to_user"]:
            workspace = Workspace(Path(runtime.state["workspace"]))
            for attachment in event["attachments"]:
                if not runtime.owns_attachment(c.attachment_id):
                    break
                try:
                    path = workspace.resolve_path(attachment["path"])
                    await self.transport.send_attachment(c.chat_id, attachment, path)
                except (ValueError, OSError, RuntimeError) as error:
                    log.exception("Mobile attachment delivery failed: %s", c.key)
                    try:
                        await self._show(c, "附件发送失败", f"{attachment['filename']}：{error}")
                    except Exception:
                        log.exception("Mobile attachment error notification failed: %s", c.key)
        elif kind in {
            "turn_completed",
            "turn_cancelled",
            "turn_failed",
            "fatal",
            "session_open_failed",
        }:
            if event.get("turn_id"):
                self.bindings.finish_turn(runtime.session_id, event["turn_id"])
            for stream in c.streams.values():
                await stream.finish()
            c.streams.clear()
            await self._clear_receipt(c)
            if kind in {"fatal", "session_open_failed"}:
                for request_id in list(c.interactions):
                    await self._resolve(c, request_id, "请求已结束。")
            if kind != "turn_completed":
                title = "已停止" if kind == "turn_cancelled" else "执行失败"
                text = event["error"]["message"] if event.get("error") else self._status(c)
                await self._show(c, title, text)
        elif kind == "runtime_state":
            pending = [
                value["request_id"]
                for value in (event["approval"], event["question"])
                if value is not None
            ]
            for request_id in list(c.interactions):
                if request_id not in pending:
                    await self._resolve(c, request_id, "请求已结束。")
            for request in (event["approval"], event["question"]):
                if request is not None:
                    await self._interaction(c, request)
        elif kind == "user_steer_rejected":
            await self._show(c, "补充指令未接收", "当前执行已经结束，请重新发送。")
        elif kind == "attachment_replaced":
            for stream in c.streams.values():
                await stream.abort()
            c.streams.clear()
            await self._clear_receipt(c)
            for request_id in list(c.interactions):
                await self._resolve(c, request_id, "会话已由其他端接管。")
            await self._show(c, "会话已被接管", "使用 /takeover 可重新接管。")

    async def close(self) -> None:
        for conversation in self.conversations.values():
            await self._detach(conversation)
