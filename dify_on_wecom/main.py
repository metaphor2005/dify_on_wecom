"""启动入口：python -m dify_on_wecom.main

只支持多机器人模式：每台机器人是一组「企微机器人 + Dify 应用」，
配置写在 ``BOTS_CONFIG_FILE`` 指向的 JSON 文件里（模板见 ``bots.example.json``）。
"""

from __future__ import annotations

import asyncio
import logging

from dotenv import load_dotenv

from .config import Settings, load_bot_settings
from .service import MultiBotService
from .wecom_app import WeComBot

logger = logging.getLogger(__name__)


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def run() -> None:
    settings = Settings.from_env()
    setup_logging(settings.log_level)

    # 全局项（端口、超时、限额等）只校验一次
    settings.validate_global()

    # 每台机器人合并出自己的 Settings，再交给同一个容器托管
    bots = [WeComBot(item) for item in load_bot_settings(settings)]
    await MultiBotService(bots).run()


def main() -> int:
    load_dotenv()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("已停止")
    except ValueError as exc:
        logger.error("配置错误: %s", exc)
        return 2
    except Exception:  # noqa: BLE001
        logger.exception("服务异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
