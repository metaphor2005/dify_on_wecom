"""企业微信智能机器人（长连接）与 Dify 的桥接逻辑。"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import time
from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from aibot import WSClient, WSClientOptions, generate_req_id

from . import __version__
from .config import Settings
from .dify_client import DifyClient, DifyError
from .filters import (
    apply_reply_prefix,
    group_allowed,
    resolve_group_text,
    resolve_single_text,
    strip_leading_mentions,
    truncate_content,
)
from .images import ImageRejected, ImageStore, StagedImage
from .session import SessionState, SessionStore
from .wecom_contacts import ContactsClient

logger = logging.getLogger(__name__)

THINKING_TEXT = "正在思考…"
EMPTY_REPLY_TEXT = "（AI 没有返回内容，请换个问法再试试）"
TIMEOUT_REPLY_TEXT = "（响应时间过长，请稍后再试）"
BUSY_TEXT = "当前咨询较多，请稍后再试。"
SESSION_BUSY_TEXT = "上一条还在处理中，请稍后再发"
IMAGE_CLEARED_TEXT = "已清空暂存图片。"
IMAGE_STAGED_TEXT = (
    "已收到 {added} 张图片，当前共暂存 {total} 张（最多暂存3张），"
    "会和您的下一条文字提问一起发送给 AI，5 分钟内有效。"
    "如需清空，请回复“删除”。"
)

DEDUPE_MAX_SIZE = 2000
DEDUPE_TTL_SECONDS = 600.0


def _mask(value: str) -> str:
    if not value:
        return "<empty>"
    if len(value) <= 8:
        return value[0] + "***"
    return f"{value[:4]}***{value[-3:]}"


def _is_transient_error(exc: DifyError) -> bool:
    """瞬时错误：网络抖动、超时、5xx、限流，可在无内容时重试一次。"""
    if exc.transient is not None:
        return bool(exc.transient)
    status = exc.status_code
    return status is None or status >= 500 or status == 429


def install_signal_handlers(stop_event: asyncio.Event) -> None:
    """把 Ctrl+C / SIGTERM 变成 stop_event，让退出流程可控。

    Windows 的默认事件循环不支持 add_signal_handler，
    这时什么都不做，由 KeyboardInterrupt 兜底。
    """
    loop = asyncio.get_running_loop()
    installed = False
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
            installed = True
        except (NotImplementedError, RuntimeError):
            pass
    if not installed:
        logger.info("当前平台不支持信号回调，使用 Ctrl+C 退出")


class SdkLogger:
    """把 wecom-aibot-python-sdk 的日志接入标准 logging。"""

    def __init__(self, name: str = "wecom.sdk") -> None:
        self._logger = logging.getLogger(name)

    def _log(self, level: int, message: str, args: tuple[Any, ...]) -> None:
        if args:
            message = f"{message} {' '.join(str(arg) for arg in args)}"
        self._logger.log(level, message)

    def debug(self, message: str, *args: Any) -> None:
        self._log(logging.DEBUG, message, args)

    def info(self, message: str, *args: Any) -> None:
        self._log(logging.INFO, message, args)

    def warn(self, message: str, *args: Any) -> None:
        self._log(logging.WARNING, message, args)

    def error(self, message: str, *args: Any) -> None:
        self._log(logging.ERROR, message, args)


class StreamResponder:
    """把不断增长的文本通过同一个 stream_id 刷新到同一条企微消息里。"""

    def __init__(
        self,
        client: WSClient,
        frame: dict[str, Any],
        *,
        reply_prefix: str = "",
        update_interval: float = 2.5,
        keepalive_seconds: float = 30.0,
        max_length: int = 4000,
    ) -> None:
        self._client = client
        self._frame = frame
        self._stream_id = generate_req_id("stream")
        self._reply_prefix = reply_prefix
        self._update_interval = max(0.0, update_interval)
        self._keepalive_seconds = max(0.0, keepalive_seconds)
        self._max_length = max_length
        self._last_sent_text: str | None = None
        self._last_sent_at = 0.0
        self._closed = False
        self._keepalive_task: asyncio.Task[None] | None = None

    def _compose(self, text: str) -> str:
        return truncate_content(
            apply_reply_prefix(self._reply_prefix, text), self._max_length
        )

    async def _send(self, content: str, finish: bool) -> bool:
        # 网络抖动、回执超时都不应该中断整轮对话，记录日志后继续
        try:
            await self._client.reply_stream(
                self._frame, self._stream_id, content, finish
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("企微流式回复失败(finish=%s): %s", finish, exc)
            return False

    async def _fallback_reply(self, content: str) -> bool:
        """流式通道不可用时改发普通文本消息，避免用户完全收不到答案。"""
        reply = getattr(self._client, "reply", None)
        if reply is None:
            return False
        try:
            await reply(
                self._frame,
                {"msgtype": "text", "text": {"content": content}},
            )
            logger.info("流式回复失败，已改用普通消息补发")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("普通消息补发失败: %s", exc)
            return False

    async def start(self, placeholder: str) -> None:
        content = self._compose(placeholder) or " "
        self._last_sent_text = content
        self._last_sent_at = time.monotonic()
        await self._send(content, False)

        if self._keepalive_seconds > 0:
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())

    async def _keepalive_loop(self) -> None:
        """长时间没有新内容时，定期刷新一次，避免流式消息被服务端判定空闲。"""
        try:
            while not self._closed:
                await asyncio.sleep(self._keepalive_seconds)
                if self._closed:
                    return
                if time.monotonic() - self._last_sent_at >= self._keepalive_seconds:
                    await self._send(self._last_sent_text or " ", False)
                    self._last_sent_at = time.monotonic()
        except asyncio.CancelledError:
            pass

    async def update(self, text: str) -> None:
        if self._closed:
            return
        now = time.monotonic()
        if now - self._last_sent_at < self._update_interval:
            return
        content = self._compose(text)
        if not content or content == self._last_sent_text:
            return
        await self._send(content, False)
        self._last_sent_text = content
        self._last_sent_at = now

    async def finish(self, text: str) -> None:
        if self._closed:
            return
        self._closed = True
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            self._keepalive_task = None

        content = self._compose(text) or " "
        delivered = await self._send(content, True)
        if not delivered:
            delivered = await self._fallback_reply(content)
        if not delivered:
            logger.error("最终回复发送失败，本轮内容未送达")
        self._last_sent_text = content
        self._last_sent_at = time.monotonic()


def extract_message_text(body: dict[str, Any]) -> str | None:
    """从 text / voice / mixed 消息里取出文本，其他类型返回 None。"""
    msgtype = body.get("msgtype")

    if msgtype == "text":
        return str((body.get("text") or {}).get("content") or "")

    if msgtype == "voice":
        # 长连接模式下语音消息自带转写文本
        return str((body.get("voice") or {}).get("content") or "")

    if msgtype == "mixed":
        items = (body.get("mixed") or {}).get("msg_item") or []
        parts: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("msgtype") == "text":
                content = (item.get("text") or {}).get("content") or ""
                if content:
                    parts.append(str(content))
        return "\n".join(parts)

    return None


def extract_message_images(body: dict[str, Any]) -> list[dict[str, Any]]:
    """从 image / mixed 消息里取出图片引用（url + aeskey）。"""
    msgtype = body.get("msgtype")

    if msgtype == "image":
        image = body.get("image") or {}
        if isinstance(image, dict) and image.get("url"):
            return [image]
        return []

    if msgtype == "mixed":
        items = (body.get("mixed") or {}).get("msg_item") or []
        images: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict) or item.get("msgtype") != "image":
                continue
            image = item.get("image") or {}
            if isinstance(image, dict) and image.get("url"):
                images.append(image)
        return images

    return []


def extract_wecom_context(frame: dict[str, Any]) -> dict[str, str]:
    """把企微回调里能拿到的字段整理成 Dify inputs（值统一为字符串）。"""
    body = frame.get("body") or {}
    if not isinstance(body, dict):
        return {}
    headers = frame.get("headers") or {}
    if not isinstance(headers, dict):
        headers = {}
    sender = body.get("from") or {}
    if not isinstance(sender, dict):
        sender = {}

    fields = {
        "wecom_userid": sender.get("userid"),
        "wecom_user_name": sender.get("name"),
        "wecom_corpid": sender.get("corpid"),
        "wecom_chatid": body.get("chatid"),
        "wecom_chattype": body.get("chattype"),
        "wecom_msgid": body.get("msgid"),
        "wecom_aibotid": body.get("aibotid"),
        "wecom_msgtype": body.get("msgtype"),
        "wecom_req_id": headers.get("req_id"),
    }
    context = {key: str(value) for key, value in fields.items() if value}

    for key, value in (
        ("wecom_quote", body.get("quote")),
        ("wecom_compat_info", body.get("compat_info")),
    ):
        if value:
            context[key] = json.dumps(value, ensure_ascii=False)
    return context


@dataclass(slots=True)
class TurnProgress:
    """一轮问答的中间状态。

    ``buffer`` 用来判断瞬时错误重试时是否已经输出过内容（输出了就不能重试，
    否则用户会看到重复文字）；``upload_failed`` 记录本轮有几张图没传上去。
    """

    buffer: str = ""
    upload_failed: int = 0


class WeComBot:
    """一个「企微机器人 + Dify 应用」的运行实例。

    多机器人模式下，每个机器人各建一个实例。会话、图片、去重、并发、
    健康状态都挂在这个实例上，因此不同机器人之间天然隔离，不会串。
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.name = settings.bot_name
        self.dify = DifyClient(settings)
        self.sessions = SessionStore(
            expires_in_seconds=settings.expires_in_seconds,
            max_messages=settings.dify_conversation_max_messages,
        )
        self.images = ImageStore(
            settings.image_storage_dir,
            max_bytes=settings.image_max_bytes,
            max_per_user=settings.image_max_per_user,
            ttl_seconds=settings.image_ttl_seconds,
            allowed_types=settings.image_allowed_types,
        )
        self.contacts: ContactsClient | None = None
        # 通讯录客户端可能是多个机器人共享的，只有自己创建的才由自己关闭
        self._owns_contacts = False
        self.client = WSClient(
            WSClientOptions(
                bot_id=settings.wecom_bot_id,
                secret=settings.wecom_secret,
                reconnect_interval=1000,
                max_reconnect_attempts=settings.wecom_max_reconnect_attempts,
                heartbeat_interval=30000,
                logger=SdkLogger(),
            )
        )

        self._started_at = time.monotonic()
        # 最近一次断连时间；启动时视为“还没连上”，用于健康状态判定
        self._disconnected_at: float | None = self._started_at
        self._last_healthy_at = self._started_at
        self._dedupe: OrderedDict[str, float] = OrderedDict()
        self._running = False
        self._closed = False
        self._authenticated = False
        self._cleanup_task: asyncio.Task[None] | None = None
        self._image_cleanup_task: asyncio.Task[None] | None = None
        self._turn_sem = asyncio.Semaphore(settings.max_concurrent_turns)
        self._register_handlers()

    # ------------------------------------------------------------------ 生命周期
    def _register_handlers(self) -> None:
        """把回调绑定到「本实例」，这样每个机器人只处理自己的消息。"""
        self.client.on(
            "connected", lambda: logger.info("[%s] 企微 WebSocket 已连接", self.name)
        )
        self.client.on("authenticated", self._on_authenticated)
        self.client.on("disconnected", self._on_disconnected)
        self.client.on(
            "reconnecting",
            lambda attempt: logger.info("[%s] 企微正在重连（第 %s 次）", self.name, attempt),
        )
        self.client.on(
            "error", lambda error: logger.error("[%s] 企微 SDK 错误: %s", self.name, error)
        )

        self.client.on("message.text", self._on_message)
        self.client.on("message.voice", self._on_message)
        self.client.on("message.mixed", self._on_message)
        self.client.on("message.image", self._on_message)

        if self.settings.wecom_welcome_text:
            self.client.on("event.enter_chat", self._on_enter_chat)

    def _on_authenticated(self) -> None:
        self._authenticated = True
        self._disconnected_at = None
        self._last_healthy_at = time.monotonic()
        logger.info("[%s] 企微机器人认证成功", self.name)

    def _on_disconnected(self, reason: str) -> None:
        self._authenticated = False
        self._disconnected_at = time.monotonic()
        logger.warning("[%s] 企微连接断开: %s", self.name, reason)

    async def start(self) -> None:
        """启动后台清理任务（不建立 WebSocket 连接）。

        通讯录客户端按需创建：没配 CORP_ID / CORP_SECRET 就不建，
        多机器人配置相同凭证时可以复用同一个客户端。
        """
        if self._running:
            return
        self._running = True
        self._ensure_contacts()
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())
        self._image_cleanup_task = asyncio.create_task(self._image_cleanup_loop())

    def _ensure_contacts(self) -> ContactsClient | None:
        """按需创建通讯录客户端；没配凭证就返回 None。"""
        if self.contacts is None and self.settings.wecom_contact_enabled:
            self.contacts = ContactsClient(
                self.settings.wecom_corp_id, self.settings.wecom_corp_secret
            )
            self._owns_contacts = True
        return self.contacts

    def use_shared_contacts(self, contacts: ContactsClient) -> None:
        """改用外部共享的通讯录客户端；关闭时不负责清理它。"""
        self.contacts = contacts
        self._owns_contacts = False

    async def stop(self) -> None:
        """停止清理任务并关闭所有连接；重复调用安全。"""
        if self._closed:
            return
        self._closed = True
        self._running = False

        tasks = [
            task
            for task in (self._cleanup_task, self._image_cleanup_task)
            if task is not None
        ]
        self._cleanup_task = None
        self._image_cleanup_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            self.client.disconnect()
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 关闭企微连接失败", self.name)
        await asyncio.sleep(0)  # 给 SDK 的异步关闭任务一个调度机会

        try:
            await self.dify.aclose()
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 关闭 Dify 连接失败", self.name)
        if self.contacts is not None and self._owns_contacts:
            try:
                await self.contacts.aclose()
            except Exception:  # noqa: BLE001
                logger.exception("[%s] 关闭企微通讯录连接失败", self.name)
            self.contacts = None
            self._owns_contacts = False

    async def connect_with_retry(self, stop_event: asyncio.Event) -> None:
        """初始连接失败时退避重试，避免一次异常让进程退出。"""
        delay = 1.0
        while not stop_event.is_set():
            try:
                await self.client.connect()
                return
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception(
                    "[%s] 连接企业微信失败，%.0f 秒后重试", self.name, delay
                )
                try:
                    # 失败时重置 SDK 内部状态，避免重试被判定为“已连接”
                    self.client.disconnect()
                except Exception:  # noqa: BLE001
                    logger.exception("[%s] 重置企微连接状态失败", self.name)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, 60.0)

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(60)
                removed = await self.sessions.cleanup()
                if removed:
                    logger.info("清理过期会话 %s 个", removed)
                self._prune_dedupe()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("会话清理任务异常")

    async def _image_cleanup_loop(self) -> None:
        """定期删除超过 TTL 未使用的暂存图片。"""
        interval = self.settings.image_cleanup_interval_seconds
        while True:
            try:
                await asyncio.sleep(interval)
                removed = await self.images.cleanup()
                if removed:
                    logger.info("清理过期暂存图片 %s 张", removed)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("暂存图片清理任务异常")

    def health(self) -> dict[str, Any]:
        now = time.monotonic()
        connected = bool(self.client.is_connected)
        healthy = connected and self._authenticated

        if healthy:
            self._disconnected_at = None
            self._last_healthy_at = now
            status = "ok"
            down_seconds = 0.0
        else:
            since = (
                self._disconnected_at
                if self._disconnected_at is not None
                else self._started_at
            )
            down_seconds = now - since
            if now - self._started_at < self.settings.health_startup_grace_seconds:
                status = "starting"
            elif (
                self.settings.health_unhealthy_after_seconds > 0
                and down_seconds >= self.settings.health_unhealthy_after_seconds
            ):
                status = "unhealthy"
            else:
                status = "degraded"

        return {
            "service": "dify_on_wecom",
            "version": __version__,
            "bot": self.name,
            "status": status,
            "running": self._running,
            "uptime_seconds": round(now - self._started_at, 1),
            "wecom_connected": connected,
            "wecom_authenticated": self._authenticated,
            "wecom_down_seconds": round(max(0.0, down_seconds), 1),
            "wecom_last_healthy_seconds_ago": round(
                max(0.0, now - self._last_healthy_at), 1
            ),
            "wecom_contact_enabled": self.settings.wecom_contact_enabled,
            "dify_app_type": self.settings.dify_app_type,
            "active_sessions": self.sessions.active_count(),
            "pending_turns": self.sessions.pending_count(),
            "staged_images": self.images.total_count(),
        }

    # ------------------------------------------------------------------ 去重
    def _is_duplicate(self, msgid: str) -> bool:
        if not msgid:
            return False
        now = time.monotonic()
        self._prune_dedupe(now)
        if msgid in self._dedupe:
            return True
        self._dedupe[msgid] = now
        while len(self._dedupe) > DEDUPE_MAX_SIZE:
            self._dedupe.popitem(last=False)
        return False

    def _prune_dedupe(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        while self._dedupe:
            _, ts = next(iter(self._dedupe.items()))
            if now - ts < DEDUPE_TTL_SECONDS and len(self._dedupe) <= DEDUPE_MAX_SIZE:
                break
            self._dedupe.popitem(last=False)

    # ------------------------------------------------------------------ 消息入口
    async def _on_enter_chat(self, frame: dict[str, Any]) -> None:
        try:
            await self.client.reply_welcome(
                frame,
                {
                    "msgtype": "text",
                    "text": {"content": self.settings.wecom_welcome_text},
                },
            )
        except Exception:  # noqa: BLE001
            logger.exception("发送欢迎语失败")

    async def _on_message(self, frame: dict[str, Any]) -> None:
        try:
            body = frame.get("body") or {}
            if not isinstance(body, dict):
                return

            raw_text = extract_message_text(body)
            image_refs = extract_message_images(body)
            if not raw_text and not image_refs:
                return

            chattype = str(body.get("chattype") or "single").lower()
            chatid = str(body.get("chatid") or "")
            userid = str((body.get("from") or {}).get("userid") or "")
            msgid = str(body.get("msgid") or "")
            wecom_context = extract_wecom_context(frame)

            if not userid:
                return
            if self._is_duplicate(msgid):
                logger.debug("忽略重复消息 msgid=%s", msgid)
                return

            if chattype == "group" and not group_allowed(
                chatid, self.settings.group_name_white_list
            ):
                logger.info("群 %s 不在白名单，忽略消息", chatid or "<unknown>")
                return

            command_text = (raw_text or "").strip()
            if chattype == "group":
                command_text = strip_leading_mentions(raw_text or "").strip()
            if command_text == "删除":
                removed = await self.images.clear(userid)
                await self._reply_text(frame, IMAGE_CLEARED_TEXT)
                logger.info("清空暂存图片 user=%s count=%s", _mask(userid), removed)
                return

            text: str | None = None
            reply_prefix = ""
            if raw_text:
                if chattype == "group":
                    text = resolve_group_text(
                        raw_text, self.settings.group_chat_prefix
                    )
                else:
                    text = resolve_single_text(
                        raw_text, self.settings.single_chat_prefix
                    )
                    reply_prefix = self.settings.single_chat_reply_prefix
            if text is not None:
                text = text.strip()

            has_text = bool(text)
            if not has_text and not image_refs:
                logger.debug("消息未匹配前缀，忽略: %r", (raw_text or "")[:50])
                return

            session_key = f"{chattype}:{chatid or 'dm'}:{userid}"

            notice = ""
            if image_refs and has_text:
                # 图文同一条消息：先把之前暂存的图片取出来腾出名额，再一起发送
                kind = "图文"
                staged = await self.images.take(userid)
                new_images, errors = await self._collect_images(userid, image_refs)
                images = await self._merge_images(staged, new_images)
                notice = "\n".join(errors)
            elif image_refs:
                # 只有图片：暂存起来，等用户的下一条文字
                new_images, errors = await self._collect_images(userid, image_refs)
                await self._reply_text(
                    frame, self._staged_notice(userid, len(new_images), errors)
                )
                return
            else:
                # 纯文字：把之前暂存的图片一并带上
                kind = "文字"
                images = await self.images.take(userid)

            logger.info(
                "收到%s消息 chattype=%s user=%s text_len=%s images=%s",
                kind,
                chattype,
                _mask(userid),
                len(text or ""),
                len(images),
            )
            await self._handle_turn(
                frame,
                session_key=session_key,
                userid=userid,
                query=text or "",
                reply_prefix=reply_prefix,
                images=images,
                notice=notice,
                wecom_context=wecom_context,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("处理企微消息异常")

    async def _collect_images(
        self,
        userid: str,
        refs: list[dict[str, Any]],
    ) -> tuple[list[StagedImage], list[str]]:
        """下载前 N 张图片并落盘；返回成功列表和可直接回复的错误提示。"""
        images: list[StagedImage] = []
        errors: list[str] = []
        limit = self.settings.image_max_per_user

        if len(refs) > limit:
            errors.append(f"一次最多处理前 {limit} 张图片。")

        capacity = self.images.remaining(userid)
        if capacity <= 0:
            errors.append(
                f"每个用户最多暂存 {limit} 张图片，"
                "请先发送文字提问或回复“删除”清空。"
            )
            return images, errors
        if len(refs) > capacity and capacity < limit:
            errors.append(
                f"当前最多还能暂存 {capacity} 张图片，本次只处理前 {capacity} 张。"
            )

        for ref in refs[: min(limit, capacity)]:
            url = str(ref.get("url") or "")
            aeskey = str(ref.get("aeskey") or "")
            if not url:
                continue
            try:
                data, filename = await self.client.download_file(
                    url, aeskey or None
                )
                # 先下载再判断大小；超限直接丢弃，不落盘
                if len(data) > self.images.max_bytes:
                    logger.warning(
                        "图片超过大小限制，已丢弃 user=%s size=%s",
                        _mask(userid),
                        len(data),
                    )
                    errors.append(
                        f"单张图片不能超过 {self.images.size_limit_text()}。"
                    )
                    continue
                image = await self.images.add(
                    userid,
                    data,
                    filename=str(filename or ""),
                    source_url=url,
                )
                images.append(image)
            except ImageRejected as exc:
                errors.append(str(exc))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("下载图片失败 user=%s", _mask(userid))
                errors.append("图片下载失败，请稍后重试。")

        return images, errors

    async def _merge_images(
        self, staged: list[StagedImage], new_images: list[StagedImage]
    ) -> list[StagedImage]:
        # 本次消息里的图片优先保留，之前暂存的排在后面
        merged = list(new_images) + list(staged)
        limit = self.settings.image_max_per_user
        if len(merged) <= limit:
            return merged
        dropped = merged[limit:]
        await self.images.discard(dropped)
        logger.info("图片超过上限 %s 张，丢弃 %s 张", limit, len(dropped))
        return merged[:limit]

    def _staged_notice(
        self, userid: str, added: int, errors: list[str]
    ) -> str:
        parts: list[str] = []
        if added:
            parts.append(
                IMAGE_STAGED_TEXT.format(
                    added=added, total=self.images.count(userid)
                )
            )
        parts.extend(errors)
        return "\n".join(parts) or "图片已收到。"

    @staticmethod
    def _degrade_note(failed: int) -> str:
        if failed <= 0:
            return ""
        return f"（有 {failed} 张图片发送失败，本条仅按文字回答）"

    async def _reply_text(self, frame: dict[str, Any], text: str) -> None:
        try:
            await self.client.reply_stream(
                frame, generate_req_id("stream"), text, True
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("发送提示消息失败，尝试普通消息: %s", exc)

        reply = getattr(self.client, "reply", None)
        if reply is None:
            return
        try:
            await reply(frame, {"msgtype": "text", "text": {"content": text}})
        except Exception:  # noqa: BLE001
            logger.exception("发送提示消息失败")

    # ------------------------------------------------------------------ 一轮问答
    async def _handle_turn(
        self,
        frame: dict[str, Any],
        *,
        session_key: str,
        userid: str,
        query: str,
        reply_prefix: str,
        images: list[StagedImage] | None = None,
        notice: str = "",
        wecom_context: dict[str, str] | None = None,
    ) -> None:
        images = list(images or [])
        state: SessionState = await self.sessions.get(session_key)

        if state.pending >= self.settings.session_queue_size:
            # 单会话积压过多：丢弃这一条，提示用户稍后再发
            logger.warning(
                "会话队列已满，丢弃消息 user=%s pending=%s",
                _mask(userid),
                state.pending,
            )
            await self.images.restore(images)
            await self._reply_text(frame, SESSION_BUSY_TEXT)
            return

        state.pending += 1
        entered = False
        try:
            # 同一会话串行处理；不同会话仍可并发
            async with state.lock:
                entered = True
                await self._run_turn(
                    frame,
                    state=state,
                    session_key=session_key,
                    userid=userid,
                    query=query,
                    reply_prefix=reply_prefix,
                    images=images,
                    notice=notice,
                    wecom_context=wecom_context,
                )
        except asyncio.CancelledError:
            if not entered:
                await self.images.restore(images)
            raise
        finally:
            state.pending -= 1

    async def _acquire_slot(
        self, frame: dict[str, Any], userid: str, images: list[StagedImage]
    ) -> bool:
        """占一个并发名额；拿不到就回复“稍后再试”并把图片还回暂存。"""
        try:
            await asyncio.wait_for(
                self._turn_sem.acquire(),
                timeout=self.settings.turn_queue_timeout_seconds,
            )
            return True
        except asyncio.TimeoutError:
            logger.warning("并发已满，拒绝本轮问答 user=%s", _mask(userid))
        except asyncio.CancelledError:
            await self.images.restore(images)
            raise

        await self.images.restore(images)
        await self._reply_text(frame, BUSY_TEXT)
        return False

    async def _run_turn(
        self,
        frame: dict[str, Any],
        *,
        state: SessionState,
        session_key: str,
        userid: str,
        query: str,
        reply_prefix: str,
        images: list[StagedImage],
        notice: str = "",
        wecom_context: dict[str, str] | None = None,
    ) -> None:
        if not await self._acquire_slot(frame, userid, images):
            return
        try:
            responder = StreamResponder(
                self.client,
                frame,
                reply_prefix=reply_prefix,
                update_interval=self.settings.stream_update_interval,
                keepalive_seconds=self.settings.stream_keepalive_seconds,
                max_length=self.settings.wecom_max_content_length,
            )
            started = time.monotonic()
            await responder.start(THINKING_TEXT)
            await self._answer_loop(
                responder=responder,
                state=state,
                session_key=session_key,
                userid=userid,
                query=query,
                images=images,
                notice=notice,
                wecom_context=wecom_context,
                started=started,
            )
        finally:
            # 回复已经 finish（或本轮失败）后，删除本地暂存图片
            await self.images.discard(images)
            self._turn_sem.release()

    async def _answer_loop(
        self,
        *,
        responder: StreamResponder,
        state: SessionState,
        session_key: str,
        userid: str,
        query: str,
        images: list[StagedImage],
        notice: str,
        wecom_context: dict[str, str] | None,
        started: float,
    ) -> None:
        """调用 Dify 并按需重试；成功后把答案和提示一起发给用户。"""
        for attempt in (1, 2):
            progress = TurnProgress()
            try:
                answer, conversation_id = await self._ask_dify(
                    query,
                    userid,
                    state,
                    responder,
                    started,
                    progress=progress,
                    images=images,
                    wecom_context=wecom_context,
                )
            except DifyError as exc:
                # 会话在 Dify 侧已不存在时，清空 conversation_id 重试一次
                if (
                    attempt == 1
                    and state.conversation_id
                    and exc.status_code in (400, 404)
                ):
                    logger.warning(
                        "Dify 会话可能已失效(%s)，清空会话后重试: %s",
                        exc.status_code,
                        exc,
                    )
                    await self.sessions.reset(session_key)
                    state.conversation_id = ""
                    continue

                # 网络抖动/超时/5xx/限流且还没产生任何内容时，重试一次
                if (
                    attempt == 1
                    and not progress.buffer
                    and _is_transient_error(exc)
                ):
                    delay = self.settings.dify_retry_delay_seconds
                    logger.warning(
                        "Dify 瞬时错误，%.1fs 后重试 user=%s: %s",
                        delay,
                        _mask(userid),
                        exc,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue

                logger.error("调用 Dify 失败 user=%s: %s", _mask(userid), exc)
                await responder.finish(self.settings.effective_error_reply)
                return

            except asyncio.CancelledError:
                raise

            except Exception:  # noqa: BLE001
                logger.exception("处理问答异常 user=%s", _mask(userid))
                await responder.finish(self.settings.effective_error_reply)
                return

            answer = answer.strip()
            if not answer:
                await responder.finish(EMPTY_REPLY_TEXT)
                return

            # 提示放最前面，避免答案太长被截断时丢掉
            notes = [
                text
                for text in (self._degrade_note(progress.upload_failed), notice)
                if text
            ]
            if notes:
                answer = "\n\n".join([*notes, answer])

            await self.sessions.record_turn(session_key, conversation_id)
            await responder.finish(answer)
            logger.info(
                "回复完成 user=%s 用时=%.1fs 字数=%s 图片=%s 图片失败=%s conversation=%s",
                _mask(userid),
                time.monotonic() - started,
                len(answer),
                len(images),
                progress.upload_failed,
                _mask(conversation_id),
            )
            return

    async def _resolve_dify_user(
        self, userid: str, context: dict[str, str]
    ) -> str:
        """解析企微用户，返回给 Dify 的 user 字段（姓名(工号)）。"""
        fallback = f"{self.settings.dify_user_prefix}{userid}"
        contacts = self._ensure_contacts()
        if contacts is None:
            return fallback

        try:
            user = await contacts.resolve(userid)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("解析企微用户异常 user=%s", _mask(userid))
            return fallback

        if user is None:
            logger.info("企微用户姓名未解析，使用 userid 兜底 user=%s", _mask(userid))
            return fallback

        context.setdefault("wecom_user_name", user.name)
        context.setdefault("wecom_user_account", user.userid)
        logger.info(
            "企微用户已解析 user=%s name=%s account=%s",
            _mask(userid),
            _mask(user.name),
            _mask(user.userid),
        )
        return user.display

    async def _ask_dify(
        self,
        query: str,
        userid: str,
        state: SessionState,
        responder: StreamResponder,
        started: float,
        progress: TurnProgress,
        images: list[StagedImage] | None = None,
        wecom_context: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        buffer = ""
        conversation_id = state.conversation_id
        context = dict(wecom_context or {})
        user = await self._resolve_dify_user(userid, context)
        max_seconds = self.settings.wecom_stream_max_seconds

        files: list[dict[str, Any]] = []
        for image in images or []:
            if not image.upload_file_id:
                try:
                    image.upload_file_id = await self.dify.upload_file(
                        image.path,
                        filename=image.filename,
                        media_type=image.media_type,
                        user=user,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # 图片传不上去不应该连累文字：降级为纯文字回答
                    logger.warning(
                        "上传图片失败，降级为纯文字 user=%s image=%s: %s",
                        _mask(userid),
                        image.id[:8],
                        exc,
                    )
                    progress.upload_failed += 1
                    continue
            files.append(image.dify_file())

        async def consume() -> tuple[str, str]:
            nonlocal buffer, conversation_id
            async with aclosing(
                self.dify.stream(
                    query,
                    user=user,
                    conversation_id=conversation_id,
                    files=files or None,
                    extra_inputs=context,
                )
            ) as stream:
                async for chunk in stream:
                    if chunk.conversation_id:
                        conversation_id = chunk.conversation_id

                    if chunk.answer:
                        if chunk.replace:
                            buffer = chunk.answer
                        else:
                            buffer += chunk.answer
                        progress.buffer = buffer

                    if buffer:
                        await responder.update(buffer)

                    if max_seconds > 0 and time.monotonic() - started >= max_seconds:
                        logger.warning(
                            "流式回复达到时间上限 %ss，提前结束", max_seconds
                        )
                        break
            return buffer, conversation_id

        if max_seconds <= 0:
            return await consume()

        # 硬性总时长上限：即使 Dify 中途长时间不返回数据，也会在 60 秒左右结束
        remaining = max_seconds - (time.monotonic() - started)
        if remaining <= 0:
            return buffer or TIMEOUT_REPLY_TEXT, conversation_id
        try:
            async with asyncio.timeout(remaining):
                return await consume()
        except TimeoutError:
            logger.warning("等待 Dify 回复达到上限 %ss，提前结束", max_seconds)
            return buffer or TIMEOUT_REPLY_TEXT, conversation_id
