"""多机器人运行容器。

程序只支持多机器人模式：配置了 ``BOTS_CONFIG_FILE`` 后，交给
这里的 ``MultiBotService``：

- 只开 **一个** 健康检查端口，所有机器人的状态聚合成一个 JSON；
- 只装 **一次** 信号处理，Ctrl+C 能同时停掉所有机器人；
- 每个机器人各有一个 ``WeComBot`` 实例，会话/图片/去重/并发互不共享；
- 关闭时并行停止，避免一个个等导致退出很慢。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import __version__
from .config import Settings
from .health import start_health_server
from .wecom_app import WeComBot, install_signal_handlers
from .wecom_contacts import ContactsClient

logger = logging.getLogger(__name__)

# 健康状态排序：值越大越严重，聚合时取最差的那个
_STATUS_ORDER = {"ok": 0, "starting": 1, "degraded": 2, "unhealthy": 3}


class MultiBotService:
    """把多个 ``WeComBot`` 当成一个进程来跑。"""

    def __init__(self, bots: list[WeComBot]) -> None:
        if not bots:
            raise ValueError("MultiBotService 至少需要一个机器人")
        self.bots = bots
        self._stop_event = asyncio.Event()
        self._runner: Any = None
        self._connect_tasks: list[asyncio.Task[None]] = []
        self._shared_contacts: list[ContactsClient] = []
        self._started = False
        self._closed = False

    # ------------------------------------------------------------------ 状态
    @property
    def settings(self) -> Settings:
        """所有机器人共享的全局配置（端口、日志等）。"""
        return self.bots[0].settings

    def health(self) -> dict[str, Any]:
        """聚合所有机器人的健康状态，整体取最差的那个。"""
        details = [bot.health() for bot in self.bots]
        worst = max(
            (str(item.get("status") or "ok") for item in details),
            key=lambda status: _STATUS_ORDER.get(status, 3),
        )
        return {
            "service": "dify_on_wecom",
            "version": __version__,
            "status": worst,
            "running": any(bool(item.get("running")) for item in details),
            "bots_count": len(details),
            "bots_ok": sum(1 for item in details if item.get("status") == "ok"),
            "bots": details,
        }

    # ------------------------------------------------------------------ 生命周期
    def _install_signal_handlers(self) -> None:
        install_signal_handlers(self._stop_event)

    async def start(self) -> None:
        """启动健康检查和各机器人的后台清理任务；不建立 WebSocket。"""
        if self._started:
            return
        self._started = True

        try:
            self._runner = await start_health_server(
                self.settings.health_host,
                self.settings.health_port,
                self.health,
            )
        except Exception:  # noqa: BLE001
            # 健康检查起不来不应阻止主服务运行
            logger.exception("健康检查服务启动失败，主服务继续运行")

        self._share_contacts()
        for bot in self.bots:
            try:
                await bot.start()
            except Exception:  # noqa: BLE001
                logger.exception("[%s] 启动后台任务失败", bot.name)

        logger.info(
            "多机器人模式启动，共 %s 个: %s",
            len(self.bots),
            ", ".join(bot.name for bot in self.bots),
        )

    def _share_contacts(self) -> None:
        """相同企业凭证的机器人共用通讯录客户端，少换一次 token。"""
        pool: dict[tuple[str, str], ContactsClient] = {}
        for bot in self.bots:
            if not bot.settings.wecom_contact_enabled:
                continue
            key = (bot.settings.wecom_corp_id, bot.settings.wecom_corp_secret)
            shared = pool.get(key)
            if shared is None:
                shared = ContactsClient(*key)
                pool[key] = shared
            bot.use_shared_contacts(shared)
        self._shared_contacts = list(pool.values())

    async def connect_all(self) -> None:
        """并行连接所有机器人；单个失败不影响其他机器人。"""
        self._connect_tasks = [
            asyncio.create_task(
                bot.connect_with_retry(self._stop_event),
                name=f"connect-{bot.name}",
            )
            for bot in self.bots
        ]
        results = await asyncio.gather(
            *self._connect_tasks, return_exceptions=True
        )
        self._connect_tasks = []
        for bot, result in zip(self.bots, results):
            if isinstance(result, asyncio.CancelledError):
                continue
            if isinstance(result, BaseException):
                logger.error("[%s] 连接任务异常退出: %s", bot.name, result)

    async def stop(self) -> None:
        """停止所有机器人并关闭健康检查；重复调用安全。"""
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()

        tasks = [task for task in self._connect_tasks if not task.done()]
        self._connect_tasks = []
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        # 各机器人并行关闭，谁先关完算谁快
        results = await asyncio.gather(
            *(bot.stop() for bot in self.bots), return_exceptions=True
        )
        for bot, result in zip(self.bots, results):
            if isinstance(result, BaseException):
                logger.error("[%s] 关闭时出错: %s", bot.name, result)

        # 共享的通讯录客户端由容器统一关闭（每个凭证只关一次）
        if self._shared_contacts:
            results = await asyncio.gather(
                *(client.aclose() for client in self._shared_contacts),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    logger.error("关闭通讯录连接时出错: %s", result)
            self._shared_contacts = []

        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:  # noqa: BLE001
                logger.exception("关闭健康检查服务失败")
            self._runner = None

        logger.info("多机器人服务已退出")

    async def run(self) -> None:
        """多机器人模式入口：安装信号处理，然后一直运行到收到停止信号。"""
        self._install_signal_handlers()

        try:
            await self.start()

            for bot in self.bots:
                logger.info(
                    "[%s] 正在连接企业微信: bot_id=%s app_type=%s",
                    bot.name,
                    bot.settings.wecom_bot_id[:4] + "***",
                    bot.settings.dify_app_type,
                )

            await self.connect_all()
            if not self._stop_event.is_set():
                logger.info(
                    "全部机器人已启动，健康检查地址: http://127.0.0.1:%s/health",
                    self.settings.health_port,
                )
                await self._stop_event.wait()
        finally:
            await self.stop()
