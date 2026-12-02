"""Dify 服务 API 客户端（SSE 流式）。

- chatbot / agent 应用：POST /chat-messages，带 conversation_id 续聊
- workflow 应用：POST /workflows/run，无 conversation_id，query 注入 inputs
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .config import Settings

logger = logging.getLogger(__name__)

_OUTPUT_KEYS = ("answer", "text", "output", "result", "content")


class DifyError(RuntimeError):
    """Dify 请求/业务错误。

    ``transient=True`` 表示瞬时错误（网络抖动、超时、5xx、限流），
    调用方可以在还没产生任何内容时重试一次。
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        transient: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.transient = transient


@dataclass(slots=True)
class DifyChunk:
    event: str
    answer: str = ""
    conversation_id: str = ""
    message_id: str = ""
    replace: bool = False
    data: dict[str, Any] = field(default_factory=dict)


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, indent=2)
    return str(value)


def _stringify_outputs(outputs: Any) -> str:
    """从 workflow 的 outputs 中取出最适合展示的文本。"""
    if outputs is None:
        return ""
    if isinstance(outputs, dict):
        for key in _OUTPUT_KEYS:
            value = outputs.get(key)
            if value:
                return _stringify(value)
        if len(outputs) == 1:
            return _stringify(next(iter(outputs.values())))
        return _stringify(outputs)
    return _stringify(outputs)


class DifyClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._http = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {settings.dify_api_key}",
                "Accept": "text/event-stream",
            },
            timeout=httpx.Timeout(settings.dify_timeout_seconds, connect=10.0),
            follow_redirects=True,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def upload_file(
        self,
        path: str | Path,
        *,
        filename: str,
        media_type: str,
        user: str,
    ) -> str:
        """上传本地文件到 Dify，返回 upload_file_id。"""
        url = f"{self._settings.dify_api_base}/files/upload"
        path = Path(path)
        try:
            fh = path.open("rb")
        except OSError as exc:
            raise DifyError(f"读取本地图片失败: {exc}", transient=False) from exc

        try:
            with fh:
                response = await self._http.post(
                    url,
                    files={"file": (filename, fh, media_type)},
                    data={"user": user},
                    headers={"Accept": "application/json"},
                )
        except httpx.TimeoutException as exc:
            raise DifyError(
                f"上传图片到 Dify 超时: {exc}", transient=True
            ) from exc
        except httpx.HTTPError as exc:
            raise DifyError(
                f"上传图片到 Dify 失败: {exc}", transient=True
            ) from exc

        if response.status_code >= 400:
            raw = response.text
            raise self._build_error(response.status_code, raw)

        try:
            payload = response.json()
        except ValueError as exc:
            raise DifyError(
                "Dify 文件上传返回的不是 JSON", transient=False
            ) from exc
        file_id = payload.get("id") if isinstance(payload, dict) else None
        if not file_id:
            raise DifyError("Dify 文件上传未返回 id", transient=False)
        return str(file_id)

    def _build_payload(
        self,
        query: str,
        conversation_id: str,
        user: str,
        files: list[dict[str, Any]] | None = None,
        extra_inputs: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        inputs = dict(self._settings.dify_inputs)
        # 企微上下文只补充用户没在 DIFY_INPUTS 里显式配置的键
        if extra_inputs:
            for key, value in extra_inputs.items():
                if key not in inputs and value not in (None, ""):
                    inputs[key] = value

        if self._settings.dify_app_type == "workflow":
            key = self._settings.dify_query_input_key.strip()
            if key and key not in inputs:
                inputs[key] = query
            image_key = self._settings.dify_image_input_key.strip()
            if files:
                if image_key:
                    inputs[image_key] = files
                else:
                    logger.warning(
                        "workflow 应用收到图片，但未配置 DIFY_IMAGE_INPUT_KEY，已忽略图片"
                    )
            return "/workflows/run", {
                "inputs": inputs,
                "response_mode": "streaming",
                "user": user,
            }

        payload: dict[str, Any] = {
            "inputs": inputs,
            "query": query,
            "response_mode": "streaming",
            "user": user,
        }
        if conversation_id:
            payload["conversation_id"] = conversation_id
        if files:
            payload["files"] = files
        return "/chat-messages", payload

    async def stream(
        self,
        query: str,
        *,
        user: str,
        conversation_id: str = "",
        files: list[dict[str, Any]] | None = None,
        extra_inputs: dict[str, Any] | None = None,
    ) -> AsyncIterator[DifyChunk]:
        path, payload = self._build_payload(
            query, conversation_id, user, files, extra_inputs
        )
        url = f"{self._settings.dify_api_base}{path}"

        logger.debug(
            "调用 Dify: %s app_type=%s conversation_id=%s",
            path,
            self._settings.dify_app_type,
            conversation_id or "<new>",
        )

        try:
            async with self._http.stream("POST", url, json=payload) as response:
                if response.status_code >= 400:
                    raw = (await response.aread()).decode("utf-8", "replace")
                    raise self._build_error(response.status_code, raw)
                async for chunk in self._iter_events(response):
                    yield chunk
        except httpx.TimeoutException as exc:
            raise DifyError(f"请求 Dify 超时: {exc}", transient=True) from exc
        except httpx.HTTPError as exc:
            raise DifyError(f"请求 Dify 失败: {exc}", transient=True) from exc

    @staticmethod
    def _build_error(status_code: int, raw: str) -> DifyError:
        code: str | None = None
        message = raw.strip()[:500] or f"HTTP {status_code}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            code = payload.get("code")
            message = str(payload.get("message") or code or message)
        return DifyError(
            f"Dify 返回 HTTP {status_code}: {message}",
            status_code=status_code,
            code=code,
            transient=status_code >= 500 or status_code == 429,
        )

    @staticmethod
    async def _iter_events(response: httpx.Response) -> AsyncIterator[DifyChunk]:
        streamed_text = False

        async for raw_line in response.aiter_lines():
            line = raw_line.strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith(("event:", "id:", "retry:")):
                continue
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line:
                continue
            if line == "[DONE]":
                break

            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                logger.debug("忽略无法解析的 SSE 数据: %s", line[:200])
                continue
            if not isinstance(data, dict):
                continue

            event = str(data.get("event") or "message")
            conversation_id = str(data.get("conversation_id") or "")
            message_id = str(data.get("message_id") or data.get("id") or "")

            if event == "ping":
                continue

            if event == "error":
                status = data.get("status")
                status_code = status if isinstance(status, int) else None
                raise DifyError(
                    f"Dify 流式返回错误: {data.get('message') or data.get('code')}",
                    status_code=status_code,
                    code=data.get("code"),
                    # 5xx 视为可重试；4xx（例如 invalid_param）通常重试也没用
                    transient=bool(status_code is not None and status_code >= 500),
                )

            if event in ("message", "agent_message"):
                answer = str(data.get("answer") or "")
                if answer:
                    streamed_text = True
                yield DifyChunk(
                    event=event,
                    answer=answer,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    data=data,
                )
                continue

            if event == "message_replace":
                answer = str(data.get("answer") or "")
                if answer:
                    streamed_text = True
                yield DifyChunk(
                    event=event,
                    answer=answer,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    replace=True,
                    data=data,
                )
                continue

            if event == "message_file":
                nested = data.get("data") if isinstance(data.get("data"), dict) else {}
                url = nested.get("url") or data.get("url")
                file_type = nested.get("type") or data.get("type")
                if url and file_type in (None, "image"):
                    yield DifyChunk(
                        event=event,
                        answer=f"\n\n![]({url})\n",
                        conversation_id=conversation_id,
                        message_id=message_id,
                        data=data,
                    )
                continue

            if event == "text_chunk":
                nested = data.get("data") if isinstance(data.get("data"), dict) else {}
                text = nested.get("text") or data.get("text") or data.get("answer") or ""
                if text:
                    streamed_text = True
                    yield DifyChunk(
                        event=event,
                        answer=str(text),
                        conversation_id=conversation_id,
                        message_id=message_id,
                        data=data,
                    )
                continue

            if event == "workflow_finished":
                workflow = data.get("data") if isinstance(data.get("data"), dict) else {}
                status = workflow.get("status")
                if status not in (None, "succeeded"):
                    # 工作流节点失败属于业务错误，重跑通常还是同样的结果
                    raise DifyError(
                        f"workflow 执行失败: {workflow.get('error') or status}",
                        transient=False,
                    )
                # 已有流式文本（message / text_chunk）时以流式内容为准，
                # 避免把 workflow_finished 里的完整 outputs 再追加一遍
                answer = "" if streamed_text else _stringify_outputs(workflow.get("outputs"))
                yield DifyChunk(
                    event=event,
                    answer=answer,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    data=data,
                )
                continue

            if event == "message_end":
                yield DifyChunk(
                    event=event,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    data=data,
                )
                continue

            # workflow_started / node_started / node_finished / agent_thought 等事件忽略
