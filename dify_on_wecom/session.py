"""Dify conversation_id 的本地会话管理。

Dify 服务端没有"历史消息条数"参数，所以这里做两层控制：
1. EXPIRES_IN_SECONDS：会话闲置超时后清空 conversation_id
2. DIFY_CONVERSATION_MAX_MESSAGES：累计消息数达到上限后清空 conversation_id
   （一轮问答按 user + assistant 两条消息计算）
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class SessionState:
    conversation_id: str = ""
    message_count: int = 0
    updated_at: float = 0.0
    # 同一会话串行处理：后来的消息排队等待，避免并发写同一个 Dify conversation。
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # 当前正在处理 + 排队等待的轮数，用于限制单会话积压。
    pending: int = 0


class SessionStore:
    def __init__(
        self,
        expires_in_seconds: int = 3600,
        max_messages: int = 5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._expires_in = max(0, int(expires_in_seconds))
        self._max_messages = int(max_messages)
        self._clock = clock
        self._sessions: dict[str, SessionState] = {}
        self._guard = asyncio.Lock()

    def _expired(self, state: SessionState, now: float) -> bool:
        return self._expires_in > 0 and now - state.updated_at >= self._expires_in

    async def get(self, key: str) -> SessionState:
        """获取（或创建）会话；闲置超时会自动清空 conversation_id。"""
        async with self._guard:
            now = self._clock()
            state = self._sessions.get(key)
            if state is None:
                state = SessionState(updated_at=now)
                self._sessions[key] = state
            elif self._expired(state, now):
                state.conversation_id = ""
                state.message_count = 0
                state.updated_at = now
            else:
                # 有消息进来就刷新活跃时间，避免处理中的会话被清理任务删掉
                state.updated_at = now
            return state

    async def record_turn(self, key: str, conversation_id: str) -> None:
        """记录一轮成功问答，并在达到消息上限时清空会话。"""
        async with self._guard:
            state = self._sessions.get(key)
            if state is None:
                return

            state.conversation_id = conversation_id or ""
            state.updated_at = self._clock()
            state.message_count += 2  # user 一条 + assistant 一条

            if self._max_messages > 0 and state.message_count >= self._max_messages:
                state.conversation_id = ""
                state.message_count = 0

    async def reset(self, key: str) -> None:
        async with self._guard:
            state = self._sessions.get(key)
            if state is None:
                return
            state.conversation_id = ""
            state.message_count = 0
            state.updated_at = self._clock()

    async def cleanup(self) -> int:
        """删除长时间不活跃的会话，返回清理数量。"""
        if self._expires_in <= 0:
            return 0
        async with self._guard:
            now = self._clock()
            stale = [
                key
                for key, state in self._sessions.items()
                if now - state.updated_at >= self._expires_in
            ]
            for key in stale:
                self._sessions.pop(key, None)
            return len(stale)

    def active_count(self) -> int:
        if self._expires_in <= 0:
            return len(self._sessions)
        now = self._clock()
        return sum(
            1
            for state in self._sessions.values()
            if now - state.updated_at < self._expires_in
        )

    def pending_count(self) -> int:
        return sum(state.pending for state in self._sessions.values())
