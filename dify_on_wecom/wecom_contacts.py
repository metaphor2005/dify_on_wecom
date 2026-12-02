"""企业微信通讯录：把智能机器人回调里的 open_userid 解析成姓名 + 工号。

智能机器人长连接回调只返回加密的 open_userid（例如 wobW42CwAAbZL...），
没有姓名，也没有明文 userid。这里用自建应用的 access_token 调两个接口：

1. POST /cgi-bin/batch/openuserid_to_userid  加密 open_userid -> 明文 userid
2. GET  /cgi-bin/user/get?userid=...         明文 userid -> name

拿不到姓名时全部降级为 None，调用方用 open_userid 兜底，绝不影响正常对话。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://qyapi.weixin.qq.com/cgi-bin/"
TOKEN_INVALID_ERRCODES = frozenset({40014, 41001, 42001})
TOKEN_REFRESH_MARGIN_SECONDS = 300.0
CACHE_MAX_SIZE = 5000


class ContactsError(RuntimeError):
    """通讯录接口调用失败。"""


@dataclass(frozen=True, slots=True)
class WeComUser:
    open_userid: str
    userid: str
    name: str

    @property
    def display(self) -> str:
        """给 Dify 用的展示名：姓名(工号)。"""
        if self.name and self.userid and self.name != self.userid:
            return f"{self.name}({self.userid})"
        return self.name or self.userid or self.open_userid


class ContactsClient:
    """带 token 缓存和用户缓存的企微通讯录客户端。"""

    def __init__(
        self,
        corp_id: str,
        corp_secret: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 5.0,
        cache_ttl: float = 3600.0,
        negative_ttl: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not corp_id or not corp_secret:
            raise ValueError("corp_id 和 corp_secret 不能为空")
        self._corp_id = corp_id
        self._corp_secret = corp_secret
        self._cache_ttl = max(0.0, float(cache_ttl))
        self._negative_ttl = max(0.0, float(negative_ttl))
        self._clock = clock
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
        )
        self._token = ""
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._cache: dict[str, tuple[float, WeComUser | None]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ 对外接口
    async def resolve(self, open_userid: str) -> WeComUser | None:
        """解析 open_userid；任何失败都返回 None，不抛异常。"""
        if not open_userid:
            return None

        now = self._clock()
        cached = self._cache.get(open_userid)
        if cached is not None and cached[0] > now:
            return cached[1]

        lock = self._locks.setdefault(open_userid, asyncio.Lock())
        async with lock:
            now = self._clock()
            cached = self._cache.get(open_userid)
            if cached is not None and cached[0] > now:
                return cached[1]

            try:
                user = await self._fetch(open_userid)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "解析企微用户失败 open_userid=%s: %s",
                    _mask(open_userid),
                    exc,
                )
                user = None

            ttl = self._cache_ttl if user is not None else self._negative_ttl
            self._cache[open_userid] = (self._clock() + ttl, user)
            self._prune_cache()
            return user

    # ------------------------------------------------------------------ 具体调用
    async def _fetch(self, open_userid: str) -> WeComUser | None:
        userid = await self._to_userid(open_userid)
        data = await self._request("GET", "user/get", params={"userid": userid})
        name = str(data.get("name") or "").strip()
        userid = str(data.get("userid") or userid)
        if not name:
            # 通讯录接口没返回姓名（例如应用没有查看权限）时按失败处理
            return None
        return WeComUser(open_userid=open_userid, userid=userid, name=name)

    async def _to_userid(self, open_userid: str) -> str:
        data = await self._request(
            "POST",
            "batch/openuserid_to_userid",
            json_body={"open_userid_list": [open_userid]},
        )
        for item in data.get("userid_list") or []:
            if not isinstance(item, dict):
                continue
            if item.get("open_userid") == open_userid and item.get("userid"):
                return str(item["userid"])

        invalid = data.get("invalid_open_userid_list") or []
        if open_userid in invalid:
            # 传进去的本来就是明文 userid，直接使用
            return open_userid

        raise ContactsError("openuserid_to_userid 未返回 userid")

    async def _access_token(self, *, force: bool = False) -> str:
        async with self._token_lock:
            now = self._clock()
            if not force and self._token and now < self._token_expires_at:
                return self._token

            data = await self._raw_request(
                "GET",
                "gettoken",
                params={"corpid": self._corp_id, "corpsecret": self._corp_secret},
            )
            token = str(data.get("access_token") or "")
            if not token:
                raise ContactsError("gettoken 未返回 access_token")
            expires_in = _to_float(data.get("expires_in"), 7200.0)
            self._token = token
            self._token_expires_at = (
                now + max(60.0, expires_in - TOKEN_REFRESH_MARGIN_SECONDS)
            )
            return token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        for attempt in (1, 2):
            token = await self._access_token(force=attempt == 2)
            query = dict(params or {})
            query["access_token"] = token
            data = await self._raw_request(
                method, path, params=query, json_body=json_body
            )

            errcode = int(data.get("errcode") or 0)
            if errcode == 0:
                return data
            if errcode in TOKEN_INVALID_ERRCODES and attempt == 1:
                logger.info("企微 access_token 失效(%s)，重新获取后重试", errcode)
                continue
            raise ContactsError(
                f"{path} 返回 errcode={errcode} errmsg={data.get('errmsg') or ''}"
            )

        raise ContactsError(f"{path} 重试后仍然失败")

    async def _raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            response = await self._http.request(
                method, path, params=params, json=json_body
            )
        except httpx.HTTPError as exc:
            raise ContactsError(f"请求企微 {path} 失败: {exc}") from exc

        if response.status_code >= 400:
            raise ContactsError(f"企微 {path} 返回 HTTP {response.status_code}")

        try:
            data = response.json()
        except ValueError as exc:
            raise ContactsError(f"企微 {path} 返回的不是 JSON") from exc
        if not isinstance(data, dict):
            raise ContactsError(f"企微 {path} 返回格式异常")
        return data

    def _prune_cache(self) -> None:
        if len(self._cache) <= CACHE_MAX_SIZE:
            return
        now = self._clock()
        expired = [key for key, (expires, _) in self._cache.items() if expires <= now]
        for key in expired:
            self._cache.pop(key, None)
            self._locks.pop(key, None)
        # 仍然过多时按插入顺序丢弃最旧的
        while len(self._cache) > CACHE_MAX_SIZE:
            key = next(iter(self._cache))
            self._cache.pop(key, None)
            self._locks.pop(key, None)


def _to_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _mask(value: str) -> str:
    if not value:
        return "<empty>"
    if len(value) <= 8:
        return value[0] + "***"
    return f"{value[:4]}***{value[-3:]}"
