"""图片暂存：校验、落盘、过期清理，以及给 Dify 的文件元数据。

设计约定：
- 单进程内存登记 + 本地文件；进程重启后内存登记丢失，
  遗留文件会在超过 TTL 后按文件 mtime 清理；
- 每个用户最多暂存 ``max_per_user`` 张，单张不超过 ``max_bytes``；
- 暂存超过 ``ttl_seconds`` 未使用会自动删除；
- 文件名使用随机 ID，避免中文/特殊字符和路径穿越。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_MIME_BY_EXT = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "svg": "image/svg+xml",
}
_EXT_ALIASES = {"jpeg": "jpg", "jpe": "jpg"}
_SUPPORTED_TEXT = "JPG / JPEG / PNG / WEBP / SVG"


class ImageRejected(ValueError):
    """图片不符合要求；``str(exc)`` 可以直接回复给用户。"""


@dataclass(slots=True)
class StagedImage:
    """一张已落盘的暂存图片。只保留真正会被读到的字段。"""

    id: str
    user_key: str
    path: Path
    filename: str               # 上传 Dify 时作为文件名
    media_type: str             # 上传 Dify 时作为 MIME
    expires_mono: float         # 单调时钟，过期判断用
    upload_file_id: str = ""    # Dify /files/upload 返回的 id，重试时复用

    def is_expired(self, now: float) -> bool:
        return now >= self.expires_mono

    def dify_file(self) -> dict[str, Any]:
        """Dify chat-messages 的 files 数组元素。"""
        return {
            "type": "image",
            "transfer_method": "local_file",
            "upload_file_id": self.upload_file_id,
        }


def extension_from_name(name: str) -> str:
    suffix = Path(urlparse(name).path).suffix.lower().lstrip(".")
    return _EXT_ALIASES.get(suffix, suffix)


def sniff_extension(data: bytes) -> str | None:
    """通过文件头判断图片类型，防止扩展名伪装。"""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    head = data.lstrip(b"\xef\xbb\xbf \t\r\n")[:4096].lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return "svg"
    return None


class ImageStore:
    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        max_bytes: int = 1024 * 1024,
        max_per_user: int = 3,
        ttl_seconds: int = 300,
        allowed_types: Iterable[str] = ("jpg", "jpeg", "png", "webp", "svg"),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._root = Path(root)
        self._max_bytes = max(1, int(max_bytes))
        self._max_per_user = max(1, int(max_per_user))
        self._ttl = max(1, int(ttl_seconds))
        self._clock = clock
        self._lock = asyncio.Lock()
        self._available = True
        try:
            self._root.mkdir(parents=True, exist_ok=True)
        except OSError:
            # 图片目录不可用时只关闭图片能力，不能让整个服务起不来
            self._available = False
            logger.exception("图片暂存目录不可用: %s", self._root)

        self._allowed: set[str] = set()
        for item in allowed_types:
            ext = item.strip().lower().lstrip(".")
            if ext:
                self._allowed.add(_EXT_ALIASES.get(ext, ext))
        if not self._allowed:
            self._allowed = {"jpg", "png", "webp", "svg"}

        self._items: dict[str, OrderedDict[str, StagedImage]] = {}
        # 已被本轮问答取走、尚未上传/删除的图片；按 mtime 清理时要跳过
        self._inflight: dict[str, Path] = {}
        if self._available:
            self._sweep_expired_files()

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    def size_limit_text(self) -> str:
        if self._max_bytes >= 1024 * 1024:
            return f"{self._max_bytes / (1024 * 1024):g}MB"
        if self._max_bytes >= 1024:
            return f"{self._max_bytes / 1024:g}KB"
        return f"{self._max_bytes}B"

    # ------------------------------------------------------------------ 查询
    def count(self, user_key: str) -> int:
        return len(self._items.get(user_key, ()))

    def remaining(self, user_key: str) -> int:
        return max(0, self._max_per_user - self.count(user_key))

    def total_count(self) -> int:
        return sum(len(items) for items in self._items.values()) + len(
            self._inflight
        )

    # ------------------------------------------------------------------ 写入
    async def add(
        self,
        user_key: str,
        data: bytes,
        *,
        filename: str = "",
        source_url: str = "",
    ) -> StagedImage:
        if not self._available:
            raise ImageRejected("图片暂存目录不可用，请稍后重试。")
        if not data:
            raise ImageRejected("图片内容为空。")
        if len(data) > self._max_bytes:
            raise ImageRejected(f"单张图片不能超过 {self.size_limit_text()}。")

        declared = extension_from_name(filename) or extension_from_name(source_url)
        detected = sniff_extension(data)
        ext = declared or detected
        if not ext:
            raise ImageRejected(f"无法识别图片格式，仅支持 {_SUPPORTED_TEXT}。")
        if ext not in self._allowed:
            raise ImageRejected(f"不支持的图片格式：{ext}，仅支持 {_SUPPORTED_TEXT}。")
        if detected != ext:
            raise ImageRejected("图片内容与扩展名不一致，已拒绝。")

        async with self._lock:
            if self.count(user_key) >= self._max_per_user:
                raise ImageRejected(
                    f"每个用户最多暂存 {self._max_per_user} 张图片，"
                    "请先发送文字提问或回复“删除”清空。"
                )

            item_id = uuid.uuid4().hex
            path = self._user_dir(user_key) / f"{item_id}.{ext}"
            try:
                await asyncio.to_thread(self._write_file, path, data)
            except OSError as exc:
                logger.exception("保存图片失败: %s", path)
                raise ImageRejected("图片保存失败，请稍后重试。") from exc

            now_mono = self._clock()
            item = StagedImage(
                id=item_id,
                user_key=user_key,
                path=path,
                filename=path.name,
                media_type=_MIME_BY_EXT.get(ext, "application/octet-stream"),
                expires_mono=now_mono + self._ttl,
            )
            self._items.setdefault(user_key, OrderedDict())[item.id] = item
            logger.info(
                "暂存图片 user=%s id=%s ext=%s size=%s",
                user_key,
                item.id[:8],
                ext,
                len(data),
            )
            return item

    async def take(self, user_key: str) -> list[StagedImage]:
        """取出并移除该用户的全部暂存图片；文件保留给调用方上传后删除。"""
        async with self._lock:
            bucket = self._items.pop(user_key, None)
            if not bucket:
                return []
            now = self._clock()
            result: list[StagedImage] = []
            for item in bucket.values():
                if item.is_expired(now):
                    await asyncio.to_thread(self._unlink, item.path)
                else:
                    self._inflight[item.id] = item.path
                    result.append(item)
            return result

    async def clear(self, user_key: str) -> int:
        async with self._lock:
            bucket = self._items.pop(user_key, None)
            if not bucket:
                return 0
            for item in bucket.values():
                await asyncio.to_thread(self._unlink, item.path)
            return len(bucket)

    async def discard(self, items: Iterable[StagedImage]) -> None:
        """删除这些图片的本地文件（上传成功后调用）。"""
        items = list(items)
        if not items:
            return
        async with self._lock:
            for item in items:
                self._inflight.pop(item.id, None)
                bucket = self._items.get(item.user_key)
                if bucket is not None:
                    bucket.pop(item.id, None)
                    if not bucket:
                        self._items.pop(item.user_key, None)
        for item in items:
            await asyncio.to_thread(self._unlink, item.path)

    async def restore(self, items: Iterable[StagedImage]) -> None:
        """把取出的图片放回暂存区（例如并发已满、本轮没有真正发送时）。"""
        items = list(items)
        if not items:
            return
        async with self._lock:
            now = self._clock()
            for item in items:
                self._inflight.pop(item.id, None)
                if item.is_expired(now):
                    await asyncio.to_thread(self._unlink, item.path)
                    continue
                bucket = self._items.setdefault(item.user_key, OrderedDict())
                if len(bucket) >= self._max_per_user:
                    await asyncio.to_thread(self._unlink, item.path)
                    continue
                bucket[item.id] = item

    # ------------------------------------------------------------------ 清理
    async def cleanup(self) -> int:
        """删除超过 TTL 的暂存图片，返回删除数量。

        同时按“文件在服务器上的下载时间”（mtime）扫一遍磁盘，
        即使内存登记丢失，也能清掉遗留文件。
        """
        if not self._available:
            return 0
        removed = 0
        async with self._lock:
            now = self._clock()
            for user_key in list(self._items):
                bucket = self._items[user_key]
                for item_id, item in list(bucket.items()):
                    if item.is_expired(now):
                        bucket.pop(item_id, None)
                        removed += 1
                        await asyncio.to_thread(self._unlink, item.path)
                if not bucket:
                    self._items.pop(user_key, None)
        removed += await asyncio.to_thread(self._sweep_expired_files)
        return removed

    # ------------------------------------------------------------------ 内部
    def _user_dir(self, user_key: str) -> Path:
        digest = hashlib.sha256(user_key.encode("utf-8")).hexdigest()[:16]
        return self._root / digest

    def _sweep_expired_files(self) -> int:
        """按文件 mtime 清理超过 TTL 的文件（兜底，防止特殊意外遗留）。"""
        cutoff = time.time() - self._ttl
        removed = 0
        inflight = {str(p) for p in self._inflight.values()}
        try:
            paths = list(self._root.rglob("*"))
        except OSError:
            logger.exception("扫描图片目录失败: %s", self._root)
            return 0
        for path in paths:
            if not path.is_file():
                continue
            if str(path) in inflight:
                # 正在本轮问答中使用，不能按 TTL 删除
                continue
            try:
                if path.stat().st_mtime <= cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                logger.warning("按时间清理图片失败: %s", path)
        if removed:
            logger.info("按文件时间清理图片 %s 张", removed)
        return removed

    @staticmethod
    def _write_file(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    @staticmethod
    def _unlink(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("删除图片失败: %s", path)
