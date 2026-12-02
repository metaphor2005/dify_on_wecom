"""轻量 HTTP 健康检查服务，默认监听 0.0.0.0:8080。"""

from __future__ import annotations

import logging
from typing import Any, Callable

from aiohttp import web

from . import __version__

logger = logging.getLogger(__name__)

HealthSnapshot = Callable[[], dict[str, Any]]


async def start_health_server(
    host: str,
    port: int,
    snapshot: HealthSnapshot,
) -> web.AppRunner:
    async def handle_health(_: web.Request) -> web.Response:
        payload = snapshot()
        status = str(payload.get("status") or "ok")
        # 只有持续断连超过阈值才返回 503，短暂抖动仍返回 200（status=degraded）
        code = 503 if status == "unhealthy" else 200
        return web.json_response(payload, status=code)

    async def handle_root(_: web.Request) -> web.Response:
        return web.json_response(
            {"service": "dify_on_wecom", "health": "/health", "version": __version__}
        )

    app = web.Application()
    app.router.add_get("/health", handle_health)
    app.router.add_get("/", handle_root)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    logger.info("健康检查服务已启动: http://%s:%s/health", host, port)
    return runner
