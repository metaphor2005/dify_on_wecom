"""多机器人隔离测试。

这里要证明的是「同一份代码跑多个机器人，彼此不串」：

1. 配置：扁平写法 / 嵌套写法都能用，未配置项继承全局默认值；
2. 会话：同一个用户分别找两个机器人，conversation_id 各自独立；
3. 去重：同一个 msgid 在两个机器人上互不影响；
4. 图片：目录、配额、清空操作互不影响；
5. 健康：聚合状态取最差，能看到每个机器人的明细；
6. 关闭：一个进程统一停掉所有机器人。

运行：python tests/test_multibot.py
"""

from __future__ import annotations

import asyncio
import json
import struct
import sys
import tempfile
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dify_on_wecom.config import Settings, load_bot_settings
from dify_on_wecom.dify_client import DifyChunk
from dify_on_wecom.images import ImageRejected
from dify_on_wecom.service import MultiBotService
from dify_on_wecom.wecom_app import WeComBot


def make_png() -> bytes:
    """生成一张合法的 1x1 PNG，避免依赖外部图片文件。"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    raw = b"\x00" + b"\xff\x00\x00"
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


PNG = make_png()


# --------------------------------------------------------------------------- 配置
def test_config_flat_and_nested() -> None:
    root = Path(tempfile.mkdtemp(prefix="multibot-cfg-"))
    config = {
        "bots": [
            {
                # 扁平写法：和 .env 一样的键名，一组就是一对连接
                "name": "hr",
                "DIFY_API_BASE": "https://dify.example/v1/",
                "DIFY_API_KEY": "app-hr",
                "DIFY_APP_TYPE": "chatbot",
                "DIFY_CONVERSATION_MAX_MESSAGES": 8,
                "EXPIRES_IN_SECONDS": 600,
                "SINGLE_CHAT_PREFIX": [""],
                "SINGLE_CHAT_REPLY_PREFIX": "\"HR:\"",
                "WECOM_BOT_ID": "bot-hr",
                "WECOM_SECRET": "secret-hr",
                "MAX_CONCURRENT_TURNS": 7,
                "SESSION_QUEUE_SIZE": 5,
                "IMAGE_MAX_PER_USER": 2,
            },
            {
                # 嵌套写法：分组更清楚，效果与扁平写法完全一样
                "name": "fin",
                "dify": {"api_key": "app-fin", "app_type": "agent"},
                "wecom": {"bot_id": "bot-fin", "secret": "secret-fin"},
                "limits": {"max_concurrent_turns": 9},
                "session": {"queue_size": 4},
            },
        ]
    }
    path = root / "bots.json"
    path.write_text(json.dumps(config), encoding="utf-8")

    base = Settings.from_env(
        {
            "BOTS_CONFIG_FILE": str(path),
            "IMAGE_STORAGE_DIR": str(root / "images"),
            "DIFY_API_KEY": "global-key",
            "WECOM_BOT_ID": "global-bot",
            "WECOM_SECRET": "global-secret",
        }
    )
    bots = load_bot_settings(base)

    hr, fin = bots
    assert hr.bot_name == "hr"
    assert hr.dify_api_base == "https://dify.example/v1", hr.dify_api_base
    assert hr.dify_api_key == "app-hr"
    assert hr.dify_conversation_max_messages == 8
    assert hr.expires_in_seconds == 600
    assert hr.max_concurrent_turns == 7
    assert hr.session_queue_size == 5
    assert hr.image_max_per_user == 2
    assert hr.single_chat_prefix == ("",)
    assert hr.single_chat_reply_prefix == "HR:"
    assert Path(hr.image_storage_dir).name == "hr"

    # 没写的字段继承全局默认值
    assert fin.dify_api_key == "app-fin"
    assert fin.dify_app_type == "agent"
    assert fin.dify_conversation_max_messages == base.dify_conversation_max_messages
    assert fin.session_queue_size == 4
    assert Path(fin.image_storage_dir).name == "fin"
    assert hr.image_storage_dir != fin.image_storage_dir

    # 只写一个机器人对象（不包 bots 数组）也要能用
    single = root / "single.json"
    single.write_text(
        json.dumps(
            {
                "name": "solo",
                "DIFY_API_KEY": "k-solo",
                "WECOM_BOT_ID": "bot-solo",
                "WECOM_SECRET": "secret-solo",
            }
        ),
        encoding="utf-8",
    )
    solo = load_bot_settings(
        Settings.from_env(
            {
                "BOTS_CONFIG_FILE": str(single),
                "IMAGE_STORAGE_DIR": str(root / "images"),
            }
        )
    )
    assert len(solo) == 1 and solo[0].bot_name == "solo"

    print("PASS 配置：扁平/嵌套写法都可读，未配置项继承全局默认值")


def test_relative_paths_are_anchored() -> None:
    """相对路径按项目根目录解析：换个目录启动也不会找不到 bots.json、写错图片目录。"""
    from dify_on_wecom.config import _resolve_config_path, _resolve_storage_dir

    assert _resolve_config_path("bots.json") == ROOT / "bots.json"
    assert _resolve_storage_dir("data/images") == str(ROOT / "data" / "images")
    # 绝对路径原样保留
    absolute = ROOT / "data" / "images" / "x"
    assert _resolve_storage_dir(str(absolute)) == str(absolute)
    print("PASS 路径：相对路径锚定项目根目录，绝对路径保持不变")


def test_config_rejects_duplicates() -> None:
    root = Path(tempfile.mkdtemp(prefix="multibot-dup-"))

    def load(items: list[dict]) -> list[Settings]:
        path = root / "bots.json"
        path.write_text(json.dumps({"bots": items}), encoding="utf-8")
        base = Settings.from_env(
            {
                "BOTS_CONFIG_FILE": str(path),
                "IMAGE_STORAGE_DIR": str(root / "images"),
            }
        )
        return load_bot_settings(base)

    common = {
        "DIFY_API_KEY": "k",
        "WECOM_BOT_ID": "b",
        "WECOM_SECRET": "s",
    }

    # 同一个企微机器人不能配两次，否则消息会被两个实例重复处理
    try:
        load(
            [
                {"name": "a", **common},
                {"name": "b", **common},
            ]
        )
    except ValueError as exc:
        assert "bot_id" in str(exc), exc
    else:
        raise AssertionError("重复 bot_id 没有被拒绝")

    # 两个机器人不能共用图片目录，否则清理任务会互删
    try:
        load(
            [
                {"name": "a", "WECOM_BOT_ID": "b1", "WECOM_SECRET": "s", "DIFY_API_KEY": "k",
                 "IMAGE_STORAGE_DIR": str(root / "shared")},
                {"name": "b", "WECOM_BOT_ID": "b2", "WECOM_SECRET": "s", "DIFY_API_KEY": "k",
                 "IMAGE_STORAGE_DIR": str(root / "shared")},
            ]
        )
    except ValueError as exc:
        assert "图片目录" in str(exc), exc
    else:
        raise AssertionError("共用图片目录没有被拒绝")

    # 机器人名也不能重复（日志和 /health 会分不清）
    try:
        load(
            [
                {"name": "a", "WECOM_BOT_ID": "b1", "WECOM_SECRET": "s", "DIFY_API_KEY": "k"},
                {"name": "A", "WECOM_BOT_ID": "b2", "WECOM_SECRET": "s", "DIFY_API_KEY": "k"},
            ]
        )
    except ValueError as exc:
        assert "name" in str(exc), exc
    else:
        raise AssertionError("重复 name 没有被拒绝")

    print("PASS 配置：重复的 name / bot_id / 图片目录都会被拒绝")


# --------------------------------------------------------------------------- 运行实例
def build_bot(name: str, root: Path, **overrides) -> WeComBot:
    settings = Settings(
        bot_name=name,
        dify_api_key=f"key-{name}",
        wecom_bot_id=f"bot-{name}",
        wecom_secret=f"secret-{name}",
        image_storage_dir=str(root / name),
        stream_update_interval=0.01,
        stream_keepalive_seconds=0,
        dify_retry_delay_seconds=0.0,
        **overrides,
    )
    bot = WeComBot(settings)

    async def fake_reply(frame, stream_id, content, finish=False, **kwargs):
        bot.test_replies.append((content, finish))  # type: ignore[attr-defined]

    bot.test_replies = []  # type: ignore[attr-defined]
    bot.client.reply_stream = fake_reply
    return bot


class RecordingDify:
    """记录每次调用参数，并返回带机器人前缀的答案。"""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.calls: list[dict] = []

    async def upload_file(self, *args, **kwargs) -> str:
        return f"file-{self.prefix}"

    async def stream(
        self, query, *, user, conversation_id="", files=None, extra_inputs=None
    ):
        self.calls.append(
            {
                "query": query,
                "conversation_id": conversation_id,
                "files": files,
            }
        )
        yield DifyChunk(
            event="message",
            answer=f"[{self.prefix}] {query}",
            conversation_id=f"conv-{self.prefix}",
        )

    async def aclose(self) -> None:
        pass


def text_frame(msgid: str, content: str, userid: str = "u-1") -> dict:
    return {
        "body": {
            "msgid": msgid,
            "chattype": "single",
            "from": {"userid": userid},
            "msgtype": "text",
            "text": {"content": content},
        }
    }


async def test_sessions_do_not_cross() -> None:
    root = Path(tempfile.mkdtemp(prefix="multibot-session-"))
    hr = build_bot("hr", root)
    fin = build_bot("fin", root)
    hr_dify, fin_dify = RecordingDify("hr"), RecordingDify("fin")
    hr.dify, fin.dify = hr_dify, fin_dify  # type: ignore[assignment]

    # 同一个用户先问 hr，再问 fin：两边都应该是新会话
    await hr._on_message(text_frame("m1", "第一个问题"))
    await fin._on_message(text_frame("m2", "第一个问题"))
    assert hr_dify.calls[0]["conversation_id"] == ""
    assert fin_dify.calls[0]["conversation_id"] == ""

    # 再各问一句，只能带上自己的 conversation_id
    await hr._on_message(text_frame("m3", "第二个问题"))
    await fin._on_message(text_frame("m4", "第二个问题"))
    assert hr_dify.calls[1]["conversation_id"] == "conv-hr"
    assert fin_dify.calls[1]["conversation_id"] == "conv-fin"

    assert hr.sessions._sessions["single:dm:u-1"].conversation_id == "conv-hr"
    assert fin.sessions._sessions["single:dm:u-1"].conversation_id == "conv-fin"

    print("PASS 会话：同一用户在不同机器人上的 conversation_id 互不影响")


async def test_dedupe_is_per_bot() -> None:
    root = Path(tempfile.mkdtemp(prefix="multibot-dedupe-"))
    hr = build_bot("hr", root)
    fin = build_bot("fin", root)
    hr_dify, fin_dify = RecordingDify("hr"), RecordingDify("fin")
    hr.dify, fin.dify = hr_dify, fin_dify  # type: ignore[assignment]

    # 同一个 msgid 发到两个机器人：各自都要处理
    await hr._on_message(text_frame("same-msg", "你好"))
    await fin._on_message(text_frame("same-msg", "你好"))
    assert len(hr_dify.calls) == 1
    assert len(fin_dify.calls) == 1

    # 重复投递只影响自己那一份
    await hr._on_message(text_frame("same-msg", "你好"))
    await fin._on_message(text_frame("same-msg", "你好"))
    assert len(hr_dify.calls) == 1
    assert len(fin_dify.calls) == 1

    print("PASS 去重：同一个 msgid 在每个机器人上各自独立计数")


async def test_images_are_isolated() -> None:
    root = Path(tempfile.mkdtemp(prefix="multibot-image-"))
    hr = build_bot("hr", root, image_max_per_user=1)
    fin = build_bot("fin", root, image_max_per_user=2)

    hr_image = await hr.images.add("u-1", PNG, filename="a.png")
    fin_image = await fin.images.add("u-1", PNG, filename="a.png")

    # 同一个用户、同一个文件名，但落在不同机器人的目录里
    assert hr_image.path != fin_image.path
    assert hr_image.path.parent.parent == root / "hr"
    assert fin_image.path.parent.parent == root / "fin"

    # 配额也各自计算：hr 满了不影响 fin
    try:
        await hr.images.add("u-1", PNG, filename="b.png")
    except ImageRejected:
        pass
    else:
        raise AssertionError("hr 的图片配额没有生效")
    fin_image_2 = await fin.images.add("u-1", PNG, filename="b.png")
    assert fin_image_2.path.exists()

    # 清空 hr 只删 hr 的文件
    await hr.images.clear("u-1")
    assert not hr_image.path.exists()
    assert fin_image.path.exists() and fin_image_2.path.exists()
    assert hr.images.total_count() == 0
    assert fin.images.total_count() == 2

    print("PASS 图片：目录、配额、清空操作都按机器人隔离")


def test_health_aggregation() -> None:
    root = Path(tempfile.mkdtemp(prefix="multibot-health-"))
    hr = build_bot("hr", root)
    fin = build_bot("fin", root)
    service = MultiBotService([hr, fin])

    now = time.monotonic()
    hr.client = SimpleNamespace(is_connected=True)  # type: ignore[assignment]
    hr._authenticated = True
    fin.client = SimpleNamespace(is_connected=False)  # type: ignore[assignment]
    fin._authenticated = False
    fin._started_at = now - 1000
    fin._disconnected_at = now - 1000

    health = service.health()
    assert health["status"] == "unhealthy", health
    assert health["bots_count"] == 2
    assert health["bots_ok"] == 1
    assert [item["bot"] for item in health["bots"]] == ["hr", "fin"]
    assert health["bots"][1]["wecom_down_seconds"] >= 900

    # 最差状态是 degraded 时，整体也是 degraded（健康检查仍返回 200）
    fin._disconnected_at = now - 5
    assert service.health()["status"] == "degraded"
    print("PASS 健康：聚合状态取最差，并带每个机器人的明细")


async def test_contacts_shared_by_credentials() -> None:
    """多个机器人用同一套企业凭证时，只创建一个通讯录客户端。"""
    root = Path(tempfile.mkdtemp(prefix="multibot-contacts-"))
    hr = build_bot(
        "hr", root, health_host="127.0.0.1", health_port=0,
        wecom_corp_id="corp", wecom_corp_secret="secret",
    )
    fin = build_bot(
        "fin", root, health_host="127.0.0.1", health_port=0,
        wecom_corp_id="corp", wecom_corp_secret="secret",
    )
    service = MultiBotService([hr, fin])
    await service.start()
    assert hr.contacts is not None
    assert hr.contacts is fin.contacts
    await service.stop()
    assert service._shared_contacts == []
    print("PASS 通讯录：相同企业凭证只创建一个客户端，避免重复换 token")


async def test_concurrency_pools_are_per_bot() -> None:
    """一个机器人被慢请求占满，不应拖住另一个机器人。"""
    root = Path(tempfile.mkdtemp(prefix="multibot-concurrency-"))
    hr = build_bot("hr", root, max_concurrent_turns=1)
    fin = build_bot("fin", root, max_concurrent_turns=1)
    gate = asyncio.Event()

    class SlowDify(RecordingDify):
        async def stream(self, query, **kwargs):
            await gate.wait()
            async for chunk in super().stream(query, **kwargs):
                yield chunk

    fin_dify = RecordingDify("fin")
    hr.dify = SlowDify("hr")  # type: ignore[assignment]
    fin.dify = fin_dify  # type: ignore[assignment]

    slow = asyncio.create_task(hr._on_message(text_frame("c1", "慢问题", "u-hr")))
    await asyncio.sleep(0.05)
    assert not slow.done()

    # hr 还卡着，fin 应该能正常答完
    await asyncio.wait_for(
        fin._on_message(text_frame("c2", "快问题", "u-fin")), timeout=3
    )
    assert len(fin_dify.calls) == 1
    assert not slow.done()

    gate.set()
    await asyncio.wait_for(slow, timeout=3)
    print("PASS 并发：每个机器人一个独立并发池，慢请求不会互相阻塞")


async def test_service_run_loop() -> None:
    """run() 应该一直运行到停止信号，然后统一关闭。"""
    root = Path(tempfile.mkdtemp(prefix="multibot-run-"))
    hr = build_bot("hr", root, health_host="127.0.0.1", health_port=0)
    fin = build_bot("fin", root, health_host="127.0.0.1", health_port=0)

    async def fake_connect(stop_event: asyncio.Event) -> None:
        return

    hr.connect_with_retry = fake_connect  # type: ignore[assignment]
    fin.connect_with_retry = fake_connect  # type: ignore[assignment]

    service = MultiBotService([hr, fin])
    task = asyncio.create_task(service.run())
    await asyncio.sleep(0.05)
    service._stop_event.set()
    await asyncio.wait_for(task, timeout=3)
    assert hr._closed and fin._closed
    print("PASS 运行：run() 收到停止信号后统一关闭所有机器人")


async def test_service_stop_is_idempotent() -> None:
    root = Path(tempfile.mkdtemp(prefix="multibot-stop-"))
    hr = build_bot("hr", root, health_host="127.0.0.1", health_port=0)
    fin = build_bot("fin", root, health_host="127.0.0.1", health_port=0)
    service = MultiBotService([hr, fin])

    await service.start()
    assert service._runner is not None
    assert hr._running and fin._running

    await service.stop()
    assert hr._closed and fin._closed
    assert service._runner is None

    # 重复关闭不能报错
    await service.stop()
    print("PASS 关闭：一个服务统一停掉所有机器人，重复调用安全")


async def main() -> None:
    test_config_flat_and_nested()
    test_relative_paths_are_anchored()
    test_config_rejects_duplicates()
    test_health_aggregation()
    await test_contacts_shared_by_credentials()
    await test_service_stop_is_idempotent()
    await test_service_run_loop()

    await test_sessions_do_not_cross()
    await test_dedupe_is_per_bot()
    await test_images_are_isolated()
    await test_concurrency_pools_are_per_bot()

    print("ALL MULTIBOT CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
