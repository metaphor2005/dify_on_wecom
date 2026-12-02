"""P0 加固回归测试。

覆盖四件事：
1. /health 真实状态（starting / ok / degraded / unhealthy + 503）
2. 企微流式回复失败时改发普通消息兜底
3. Dify 瞬时错误（网络/超时/5xx/限流）在无内容时重试一次
4. 图片上传失败降级为纯文字回答

运行：python tests/test_hardening.py
"""

from __future__ import annotations

import asyncio
import struct
import sys
import tempfile
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dify_on_wecom.config import DEFAULT_ERROR_REPLY, Settings
from dify_on_wecom.dify_client import DifyChunk, DifyError
from dify_on_wecom.health import start_health_server
from dify_on_wecom.wecom_app import WeComBot, _is_transient_error

replies: list[tuple[str, bool]] = []
seq = 0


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


def next_msgid() -> str:
    global seq
    seq += 1
    return f"hardening-{seq}"


def text_frame(content: str = "问题", userid: str = "u-h") -> dict:
    return {
        "body": {
            "msgid": next_msgid(),
            "chattype": "single",
            "from": {"userid": userid},
            "msgtype": "text",
            "text": {"content": content},
        }
    }


def build(**overrides) -> WeComBot:
    settings = Settings(
        dify_api_key="x",
        wecom_bot_id="x",
        wecom_secret="x",
        image_storage_dir=tempfile.mkdtemp(prefix="hardening-"),
        stream_update_interval=0.01,
        stream_keepalive_seconds=0,
        dify_retry_delay_seconds=0.0,
        **overrides,
    )
    app = WeComBot(settings)

    async def fake_reply(f, stream_id, content, finish=False, **kwargs):
        replies.append((content, finish))

    app.client.reply_stream = fake_reply
    return app


def finals() -> list[str]:
    return [content for content, finish in replies if finish]


class ScriptedDify:
    """按脚本依次抛出异常或返回答案。"""

    def __init__(self, outcomes: list[tuple]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0
        self.last_files: object = "unset"

    async def upload_file(self, *args, **kwargs) -> str:
        return "file-1"

    async def stream(
        self, query, *, user, conversation_id="", files=None, extra_inputs=None
    ):
        self.calls += 1
        self.last_files = files
        outcome = self.outcomes.pop(0) if self.outcomes else ("answer", "答")
        if outcome[0] == "raise":
            raise outcome[1]
        if outcome[0] == "partial_then_raise":
            yield DifyChunk(event="message", answer="半截", conversation_id="c1")
            raise outcome[1]
        yield DifyChunk(event="message", answer=outcome[1], conversation_id="c1")

    async def aclose(self) -> None:
        pass


class UploadFailDify:
    def __init__(self) -> None:
        self.stream_calls = 0
        self.files: object = "unset"

    async def upload_file(self, *args, **kwargs) -> str:
        raise DifyError("upload failed", status_code=500)

    async def stream(
        self, query, *, user, conversation_id="", files=None, extra_inputs=None
    ):
        self.stream_calls += 1
        self.files = files
        yield DifyChunk(event="message", answer="这是文字回答", conversation_id="c1")

    async def aclose(self) -> None:
        pass


async def test_health_statuses() -> None:
    app = build()
    now = time.monotonic()

    # 启动宽限期内：starting
    app.client = SimpleNamespace(is_connected=False)
    app._started_at = now
    app._disconnected_at = now
    app._authenticated = False
    assert app.health()["status"] == "starting"

    # 已连接且已认证：ok
    app.client = SimpleNamespace(is_connected=True)
    app._authenticated = True
    health = app.health()
    assert health["status"] == "ok", health
    assert health["wecom_down_seconds"] == 0, health

    # 断连 10 秒：degraded（仍返回 200）
    app.client = SimpleNamespace(is_connected=False)
    app._authenticated = False
    app._started_at = now - 600
    app._disconnected_at = now - 10
    assert app.health()["status"] == "degraded"

    # 断连 301 秒：unhealthy（返回 503）
    app._disconnected_at = now - 301
    assert app.health()["status"] == "unhealthy"

    # 配置为 0：永不 unhealthy
    app2 = build(health_unhealthy_after_seconds=0)
    app2.client = SimpleNamespace(is_connected=False)
    app2._started_at = time.monotonic() - 10_000
    app2._disconnected_at = time.monotonic() - 10_000
    assert app2.health()["status"] == "degraded"
    print("PASS 健康状态：starting / ok / degraded / unhealthy，阈值可关闭")


async def test_health_endpoint_status_code() -> None:
    state = {"status": "unhealthy"}
    runner = await start_health_server("127.0.0.1", 0, lambda: dict(state))
    try:
        import aiohttp

        port = runner.addresses[0][1]
        async with aiohttp.ClientSession() as session:
            response = await session.get(f"http://127.0.0.1:{port}/health")
            assert response.status == 503, response.status

            state["status"] = "degraded"
            response = await session.get(f"http://127.0.0.1:{port}/health")
            assert response.status == 200, response.status

            state["status"] = "ok"
            response = await session.get(f"http://127.0.0.1:{port}/health")
            assert response.status == 200, response.status
    finally:
        await runner.cleanup()
    print("PASS /health：unhealthy 返回 503，degraded/ok 返回 200")


async def test_transient_retry() -> None:
    # 5xx：重试一次后成功
    replies.clear()
    app = build()
    dify = ScriptedDify([("raise", DifyError("boom", status_code=503)), ("answer", "答")])
    app.dify = dify
    await app._on_message(text_frame("5xx", "u-503"))
    assert dify.calls == 2, dify.calls
    assert finals()[-1] == "答", finals()

    # 网络错误（transient=True）：重试
    replies.clear()
    app = build()
    dify = ScriptedDify([("raise", DifyError("net down", transient=True)), ("answer", "答")])
    app.dify = dify
    await app._on_message(text_frame("网络", "u-net"))
    assert dify.calls == 2, dify.calls
    assert finals()[-1] == "答", finals()

    # 400 业务错误：不重试
    replies.clear()
    app = build()
    dify = ScriptedDify([("raise", DifyError("bad", status_code=400))])
    app.dify = dify
    await app._on_message(text_frame("400", "u-400"))
    assert dify.calls == 1, dify.calls
    assert finals()[-1] == DEFAULT_ERROR_REPLY, finals()

    # 已经流出一部分内容后再报错：不重试（避免重复输出）
    replies.clear()
    app = build()
    dify = ScriptedDify(
        [("partial_then_raise", DifyError("boom", status_code=503))]
    )
    app.dify = dify
    await app._on_message(text_frame("半截", "u-partial"))
    assert dify.calls == 1, dify.calls
    assert finals()[-1] == DEFAULT_ERROR_REPLY, finals()

    # workflow 业务失败：不重试
    replies.clear()
    app = build()
    dify = ScriptedDify([("raise", DifyError("workflow failed", transient=False))])
    app.dify = dify
    await app._on_message(text_frame("wf", "u-wf"))
    assert dify.calls == 1, dify.calls

    # 瞬时错误判定
    assert _is_transient_error(DifyError("x")) is True
    assert _is_transient_error(DifyError("x", status_code=500)) is True
    assert _is_transient_error(DifyError("x", status_code=429)) is True
    assert _is_transient_error(DifyError("x", status_code=400)) is False
    assert _is_transient_error(DifyError("x", transient=False)) is False
    print("PASS Dify 瞬时错误重试一次；4xx/工作流失败/已输出内容不重试")


async def test_upload_failure_degrades_to_text() -> None:
    replies.clear()
    app = build()
    dify = UploadFailDify()
    app.dify = dify

    item = await app.images.add("u-upload", PNG, filename="a.png")
    assert item.path.exists()

    await app._on_message(text_frame("这张图是什么", "u-upload"))
    answer = finals()[-1]
    assert "这是文字回答" in answer, answer
    assert "图片发送失败" in answer, answer
    assert dify.files is None, dify.files
    assert dify.stream_calls == 1, dify.stream_calls
    assert not item.path.exists(), "本轮结束后本地图片必须删除"
    assert app.images.total_count() == 0
    print("PASS 图片上传失败降级为纯文字，并提示用户、删除本地文件")


async def test_reply_fallback() -> None:
    replies.clear()
    app = build()
    app.dify = ScriptedDify([("answer", "答")])
    state = {"reply": 0}

    async def flaky_stream(f, stream_id, content, finish=False, **kwargs):
        if finish:
            raise RuntimeError("stream send failed")
        replies.append((content, finish))

    async def fake_reply(frame, body, cmd=None):
        state["reply"] += 1
        replies.append((body["text"]["content"], True))

    app.client.reply_stream = flaky_stream
    app.client.reply = fake_reply

    await app._on_message(text_frame("回复兜底", "u-fallback"))
    assert state["reply"] == 1, state
    assert finals()[-1] == "答", finals()
    print("PASS 流式最终回复失败时，普通消息补发成功")

    # 两个通道都失败也不能抛异常
    replies.clear()
    app2 = build()
    app2.dify = ScriptedDify([("answer", "答")])

    async def dead(*args, **kwargs):
        raise RuntimeError("all channels down")

    app2.client.reply_stream = dead
    app2.client.reply = dead
    await app2._on_message(text_frame("全挂", "u-dead"))
    assert app2.sessions.pending_count() == 0
    print("PASS 流式与普通消息都失败时不抛异常，资源正常回收")


async def main() -> None:
    await test_health_statuses()
    await test_health_endpoint_status_code()
    await test_transient_retry()
    await test_upload_failure_degrades_to_text()
    await test_reply_fallback()
    print("ALL HARDENING CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
