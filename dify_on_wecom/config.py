"""配置加载：环境变量给全局默认值，bots.json 给每台机器人覆盖。

约定：
- 列表类配置使用 JSON 数组，例如 SINGLE_CHAT_PREFIX='["bot", "ai"]'
- 字符串类配置既支持 JSON 字符串（'""' / '"bot"'），也支持裸字符串（bot）
- 字段名和类型只在 ``_ENV_FIELDS`` 里写一次，环境变量和 bots.json 共用
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import MISSING, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

VALID_APP_TYPES = ("chatbot", "agent", "workflow")
DEFAULT_ERROR_REPLY = "抱歉，AI 服务暂时不可用，请稍后再试。"
DEFAULT_API_BASE = "https://api.dify.ai/v1"


# ---------------------------------------------------------------------------
# 字段表：环境变量名 -> (Settings 属性名, 类型)
#
# 环境变量和 bots.json 都走这一张表，所以加一个配置项只需要改这里，
# 不用再同步维护「环境变量解析」和「机器人覆盖」两套代码。
# ---------------------------------------------------------------------------
_ENV_FIELDS: dict[str, tuple[str, str]] = {
    "BOTS_CONFIG_FILE": ("bots_config_file", "text"),
    # Dify
    "DIFY_API_BASE": ("dify_api_base", "text"),
    "DIFY_API_KEY": ("dify_api_key", "text"),
    "DIFY_APP_TYPE": ("dify_app_type", "text"),
    "DIFY_CONVERSATION_MAX_MESSAGES": ("dify_conversation_max_messages", "int"),
    "DIFY_ERROR_REPLY": ("dify_error_reply", "text"),
    "DIFY_INPUTS": ("dify_inputs", "object"),
    "DIFY_QUERY_INPUT_KEY": ("dify_query_input_key", "text"),
    "DIFY_USER_PREFIX": ("dify_user_prefix", "text"),
    "DIFY_TIMEOUT_SECONDS": ("dify_timeout_seconds", "float"),
    "DIFY_RETRY_DELAY_SECONDS": ("dify_retry_delay_seconds", "float"),
    # 会话 / 聊天前缀
    "EXPIRES_IN_SECONDS": ("expires_in_seconds", "int"),
    "SINGLE_CHAT_PREFIX": ("single_chat_prefix", "list"),
    "SINGLE_CHAT_REPLY_PREFIX": ("single_chat_reply_prefix", "json_str"),
    "GROUP_CHAT_PREFIX": ("group_chat_prefix", "list"),
    "GROUP_NAME_WHITE_LIST": ("group_name_white_list", "list"),
    # 企业微信
    "WECOM_CORP_ID": ("wecom_corp_id", "text"),
    "WECOM_CORP_SECRET": ("wecom_corp_secret", "text"),
    "WECOM_BOT_ID": ("wecom_bot_id", "text"),
    "WECOM_SECRET": ("wecom_secret", "text"),
    "WECOM_WELCOME_TEXT": ("wecom_welcome_text", "text"),
    "WECOM_MAX_RECONNECT_ATTEMPTS": ("wecom_max_reconnect_attempts", "int"),
    "WECOM_STREAM_MAX_SECONDS": ("wecom_stream_max_seconds", "int"),
    "WECOM_MAX_CONTENT_LENGTH": ("wecom_max_content_length", "int"),
    # 流式回复节奏
    "STREAM_UPDATE_INTERVAL": ("stream_update_interval", "float"),
    "STREAM_KEEPALIVE_SECONDS": ("stream_keepalive_seconds", "float"),
    # 并发
    "MAX_CONCURRENT_TURNS": ("max_concurrent_turns", "int"),
    "TURN_QUEUE_TIMEOUT_SECONDS": ("turn_queue_timeout_seconds", "float"),
    "SESSION_QUEUE_SIZE": ("session_queue_size", "int"),
    # 图片
    "IMAGE_STORAGE_DIR": ("image_storage_dir", "text"),
    "IMAGE_MAX_BYTES": ("image_max_bytes", "int"),
    "IMAGE_MAX_PER_USER": ("image_max_per_user", "int"),
    "IMAGE_TTL_SECONDS": ("image_ttl_seconds", "int"),
    "IMAGE_CLEANUP_INTERVAL_SECONDS": ("image_cleanup_interval_seconds", "float"),
    "IMAGE_ALLOWED_TYPES": ("image_allowed_types", "list"),
    "DIFY_IMAGE_INPUT_KEY": ("dify_image_input_key", "text"),
    # HTTP / 日志
    "HEALTH_HOST": ("health_host", "text"),
    "HEALTH_PORT": ("health_port", "int"),
    "HEALTH_STARTUP_GRACE_SECONDS": ("health_startup_grace_seconds", "float"),
    "HEALTH_UNHEALTHY_AFTER_SECONDS": ("health_unhealthy_after_seconds", "float"),
    "LOG_LEVEL": ("log_level", "text"),
}


@dataclass(slots=True)
class Settings:
    """一个机器人的运行配置。

    全局默认值来自环境变量；每台机器人在 ``bots.json`` 里覆盖自己的字段，
    没写的字段继承环境变量里的默认值。
    """

    # ---------- 机器人标识 ----------
    # 当前机器人的名字，用于日志、/health 和图片目录
    bot_name: str = "default"
    # 多机器人配置文件（JSON）；必填
    bots_config_file: str = ""

    # ---------- Dify ----------
    dify_api_base: str = DEFAULT_API_BASE
    dify_api_key: str = ""
    dify_app_type: str = "chatbot"  # chatbot / agent / workflow
    dify_conversation_max_messages: int = 5
    dify_error_reply: str = ""
    dify_inputs: dict[str, Any] = field(default_factory=dict)
    dify_query_input_key: str = "query"
    dify_user_prefix: str = "wecom_"
    dify_timeout_seconds: float = 60.0
    # 瞬时错误（网络/超时/5xx/限流）重试前的等待秒数
    dify_retry_delay_seconds: float = 0.5

    # ---------- 会话 ----------
    expires_in_seconds: int = 3600

    # ---------- 聊天前缀 / 白名单 ----------
    single_chat_prefix: tuple[str, ...] = ("",)
    single_chat_reply_prefix: str = ""
    group_chat_prefix: tuple[str, ...] = ("@bot",)
    group_name_white_list: tuple[str, ...] = ("ALL_GROUP",)

    # ---------- 企业微信 ----------
    wecom_corp_id: str = ""
    wecom_corp_secret: str = ""
    wecom_bot_id: str = ""
    wecom_secret: str = ""
    wecom_welcome_text: str = ""
    wecom_max_reconnect_attempts: int = -1
    wecom_stream_max_seconds: int = 60
    wecom_max_content_length: int = 4000

    # ---------- 流式回复节奏 ----------
    stream_update_interval: float = 2.5
    stream_keepalive_seconds: float = 15.0

    # ---------- 并发 ----------
    # 每个机器人有自己的信号量，互不抢名额
    max_concurrent_turns: int = 20
    turn_queue_timeout_seconds: float = 10.0
    # 单个会话允许的排队条数（含正在处理的那条）；多几格可以少丢消息
    session_queue_size: int = 3

    # ---------- 图片 ----------
    image_storage_dir: str = "data/images"
    image_max_bytes: int = 1024 * 1024
    image_max_per_user: int = 3
    image_ttl_seconds: int = 300
    image_cleanup_interval_seconds: float = 15.0
    image_allowed_types: tuple[str, ...] = ("jpg", "jpeg", "png", "webp", "svg")
    dify_image_input_key: str = ""

    # ---------- HTTP / 日志 ----------
    health_host: str = "0.0.0.0"
    health_port: int = 8080
    # 启动后多久内没连上才算异常（期间 /health 返回 starting，不判不健康）
    health_startup_grace_seconds: float = 120.0
    # 企微断连超过该秒数后 /health 返回 503；0 表示永不因断连返回 503
    health_unhealthy_after_seconds: float = 300.0
    log_level: str = "INFO"

    # ------------------------------------------------------------------ 加载
    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if environ is None else environ
        values: dict[str, Any] = {}

        for env_name, (attr, kind) in _ENV_FIELDS.items():
            raw = env.get(env_name)
            # 没写或写成空串，都用 dataclass 里的默认值
            if raw is None or not raw.strip():
                values[attr] = _default(attr)
            else:
                values[attr] = _coerce(raw, kind, f"环境变量 {env_name}")

        values["dify_api_base"] = (
            values["dify_api_base"] or DEFAULT_API_BASE
        ).rstrip("/")
        values["log_level"] = (values["log_level"] or "INFO").upper()
        values["dify_app_type"] = _app_type(
            values["dify_app_type"], "DIFY_APP_TYPE"
        )
        return cls(**values)

    # ------------------------------------------------------------------ 派生
    @property
    def effective_error_reply(self) -> str:
        return self.dify_error_reply.strip() or DEFAULT_ERROR_REPLY

    @property
    def wecom_contact_enabled(self) -> bool:
        """是否配置了自建应用凭证，可把 open_userid 解析成姓名。"""
        return bool(self.wecom_corp_id and self.wecom_corp_secret)

    # ------------------------------------------------------------------ 校验
    def validate(self) -> None:
        """校验一个机器人的必填项；多机器人模式下每台各调用一次。"""
        self.validate_global()

        required = {
            "DIFY_API_KEY": self.dify_api_key,
            "WECOM_BOT_ID": self.wecom_bot_id,
            "WECOM_SECRET": self.wecom_secret,
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError("缺少必填环境变量: " + ", ".join(missing))

    def validate_global(self) -> None:
        """检查与具体机器人无关的配置（端口、超时、限额等）。

        多机器人模式下，这些全局项只校验一次。
        """
        for name, value in {
            "HEALTH_PORT": self.health_port,
            "STREAM_UPDATE_INTERVAL": self.stream_update_interval,
            "MAX_CONCURRENT_TURNS": self.max_concurrent_turns,
            "TURN_QUEUE_TIMEOUT_SECONDS": self.turn_queue_timeout_seconds,
            "SESSION_QUEUE_SIZE": self.session_queue_size,
            "IMAGE_MAX_BYTES": self.image_max_bytes,
            "IMAGE_MAX_PER_USER": self.image_max_per_user,
            "IMAGE_TTL_SECONDS": self.image_ttl_seconds,
            "IMAGE_CLEANUP_INTERVAL_SECONDS": self.image_cleanup_interval_seconds,
        }.items():
            if value <= 0:
                raise ValueError(f"{name} 必须大于 0")

        for name, value in {
            "DIFY_CONVERSATION_MAX_MESSAGES": self.dify_conversation_max_messages,
            "EXPIRES_IN_SECONDS": self.expires_in_seconds,
            "DIFY_RETRY_DELAY_SECONDS": self.dify_retry_delay_seconds,
            "HEALTH_STARTUP_GRACE_SECONDS": self.health_startup_grace_seconds,
            "HEALTH_UNHEALTHY_AFTER_SECONDS": self.health_unhealthy_after_seconds,
        }.items():
            if value < 0:
                raise ValueError(f"{name} 不能小于 0")

        if bool(self.wecom_corp_id) != bool(self.wecom_corp_secret):
            raise ValueError(
                "WECOM_CORP_ID 和 WECOM_CORP_SECRET 需要同时配置"
                "（用于把企微 open_userid 解析成姓名）"
            )
        if not self.image_allowed_types:
            raise ValueError("IMAGE_ALLOWED_TYPES 不能为空")
        if not self.image_storage_dir.strip():
            raise ValueError("IMAGE_STORAGE_DIR 不能为空")


# ---------------------------------------------------------------------------
# 值转换：环境变量拿到的是字符串，bots.json 拿到的是 JSON 值，这里统一处理
# ---------------------------------------------------------------------------
def _coerce(value: Any, kind: str, where: str) -> Any:
    if kind == "text":
        return str(value).strip()
    if kind == "int":
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{where} 必须是整数，当前值: {value!r}") from exc
    if kind == "float":
        try:
            return float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{where} 必须是数字，当前值: {value!r}") from exc
    if kind == "list":
        return _list_value(value, where)
    if kind == "object":
        return _object_value(value, where)
    if kind == "json_str":
        return _json_str_value(value, where)
    raise AssertionError(f"未知类型: {kind}")


def _list_value(value: Any, where: str) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value)
    if isinstance(value, str):
        raw = value.strip()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            # 兼容 "bot,ai" 这种不带引号的写法
            parsed = [part.strip() for part in raw.split(",") if part.strip()]
        if isinstance(parsed, str):
            parsed = [parsed]
        if isinstance(parsed, (list, tuple)):
            return tuple(str(item) for item in parsed)
    raise ValueError(f"{where} 必须是字符串数组，当前值: {value!r}")


def _object_value(value: Any, where: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{where} 必须是 JSON 对象，当前值: {value!r}") from exc
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"{where} 必须是 JSON 对象，当前值: {value!r}")


def _json_str_value(value: Any, where: str) -> str:
    """兼容在 JSON 里再写一层引号的字符串，例如 ``"\\"bot\\""``。"""
    if not isinstance(value, str):
        return str(value).strip()
    raw = value.strip()
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(parsed, str):
        return parsed
    raise ValueError(f"{where} 必须是字符串，当前值: {value!r}")


def _app_type(value: str, where: str) -> str:
    app_type = (value or "chatbot").lower()
    if app_type not in VALID_APP_TYPES:
        raise ValueError(
            f"{where} 只能是 {', '.join(VALID_APP_TYPES)}，当前值: {app_type!r}"
        )
    return app_type


# dataclass 字段默认值，作为「没配置」时的兜底
_FIELD_DEFAULTS: dict[str, Any] = {}
for _f in fields(Settings):
    if _f.default is not MISSING:
        _FIELD_DEFAULTS[_f.name] = _f.default
    elif _f.default_factory is not MISSING:
        _FIELD_DEFAULTS[_f.name] = _f.default_factory()


def _default(attr: str) -> Any:
    value = _FIELD_DEFAULTS[attr]
    # 可变默认值（dict）必须拷贝，否则多个实例会共享
    return dict(value) if isinstance(value, dict) else value


# ---------------------------------------------------------------------------
# 多机器人配置
# ---------------------------------------------------------------------------
#
# BOTS_CONFIG_FILE 指向一个 JSON 文件，每个元素是一组「企微机器人 + Dify 应用」。
#
# 写法一：扁平写法，键名和 .env 完全一致（推荐，最直观）：
# {
#   "bots": [
#     {
#       "name": "hr",
#       "DIFY_API_BASE": "https://api.dify.ai/v1",
#       "DIFY_API_KEY": "app-...",
#       "DIFY_APP_TYPE": "chatbot",
#       "WECOM_BOT_ID": "...",
#       "WECOM_SECRET": "..."
#     }
#   ]
# }
#
# 写法二：嵌套写法（分组更清楚）：
# {
#   "bots": [
#     {
#       "name": "hr",
#       "wecom": {"bot_id": "...", "secret": "..."},
#       "dify":  {"api_base": "...", "api_key": "...", "app_type": "chatbot"},
#       "contacts": {"corp_id": "", "corp_secret": ""},
#       "limits": {"max_concurrent_turns": 20, "session_queue_size": 3},
#       "storage": {"image_dir": "data/images/hr"}
#     }
#   ]
# }
#
# 规则：
# - 两种写法可以混用；同一个字段同时出现时，顶层扁平写法优先；
# - 没写的字段继承环境变量里的全局默认值；
# - 每个机器人的会话、图片、去重、并发都是独立的，互不影响；
# - name / wecom.bot_id / storage.image_dir 不能重复。

# 嵌套写法 -> 扁平字段名（环境变量名）
_SECTIONS: dict[str, dict[str, str]] = {
    "wecom": {
        "bot_id": "WECOM_BOT_ID",
        "secret": "WECOM_SECRET",
        "corp_id": "WECOM_CORP_ID",
        "corp_secret": "WECOM_CORP_SECRET",
        "welcome_text": "WECOM_WELCOME_TEXT",
        "max_reconnect_attempts": "WECOM_MAX_RECONNECT_ATTEMPTS",
        "stream_max_seconds": "WECOM_STREAM_MAX_SECONDS",
        "max_content_length": "WECOM_MAX_CONTENT_LENGTH",
    },
    "dify": {
        "api_base": "DIFY_API_BASE",
        "api_key": "DIFY_API_KEY",
        "app_type": "DIFY_APP_TYPE",
        "conversation_max_messages": "DIFY_CONVERSATION_MAX_MESSAGES",
        "error_reply": "DIFY_ERROR_REPLY",
        "inputs": "DIFY_INPUTS",
        "query_input_key": "DIFY_QUERY_INPUT_KEY",
        "user_prefix": "DIFY_USER_PREFIX",
        "timeout_seconds": "DIFY_TIMEOUT_SECONDS",
        "retry_delay_seconds": "DIFY_RETRY_DELAY_SECONDS",
        "image_input_key": "DIFY_IMAGE_INPUT_KEY",
    },
    "contacts": {
        "corp_id": "WECOM_CORP_ID",
        "corp_secret": "WECOM_CORP_SECRET",
    },
    "limits": {
        "max_concurrent_turns": "MAX_CONCURRENT_TURNS",
        "turn_queue_timeout_seconds": "TURN_QUEUE_TIMEOUT_SECONDS",
        "session_queue_size": "SESSION_QUEUE_SIZE",
        "stream_max_seconds": "WECOM_STREAM_MAX_SECONDS",
        "image_max_bytes": "IMAGE_MAX_BYTES",
        "image_max_per_user": "IMAGE_MAX_PER_USER",
        "image_ttl_seconds": "IMAGE_TTL_SECONDS",
        "image_cleanup_interval_seconds": "IMAGE_CLEANUP_INTERVAL_SECONDS",
    },
    "storage": {"image_dir": "IMAGE_STORAGE_DIR"},
    "chat": {
        "single_prefix": "SINGLE_CHAT_PREFIX",
        "single_reply_prefix": "SINGLE_CHAT_REPLY_PREFIX",
        "group_prefix": "GROUP_CHAT_PREFIX",
        "group_white_list": "GROUP_NAME_WHITE_LIST",
    },
    "session": {
        "expires_in_seconds": "EXPIRES_IN_SECONDS",
        "queue_size": "SESSION_QUEUE_SIZE",
    },
}

# 机器人名转目录名时保留中文和常见符号，只去掉路径分隔符等危险字符
_NAME_UNSAFE = re.compile(r"[^\w.-]+")


def load_bot_settings(base: Settings) -> list[Settings]:
    """根据 BOTS_CONFIG_FILE 生成每个机器人的配置。

    只支持多机器人：必须提供 ``BOTS_CONFIG_FILE``；
    文件里每个元素生成一份独立的 Settings，并单独校验。
    """
    path = base.bots_config_file.strip()
    if not path:
        raise ValueError(
            "必须配置 BOTS_CONFIG_FILE（多机器人配置文件，模板见 bots.example.json）"
        )

    config_file = _resolve_config_path(path)
    try:
        raw = json.loads(config_file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"读取 BOTS_CONFIG_FILE 失败: {config_file}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"BOTS_CONFIG_FILE 不是合法 JSON: {config_file}: {exc}"
        ) from exc

    # 兼容三种写法：{"bots": [...]}、直接 [...]、或者直接写一个机器人对象
    if isinstance(raw, dict) and "bots" not in raw:
        items = [raw]
    else:
        items = raw.get("bots") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        raise ValueError("BOTS_CONFIG_FILE 需要包含至少一个机器人（bots 数组）")

    bots = [_build_bot(base, item, index) for index, item in enumerate(items)]
    _check_unique(bots)
    return bots


def _build_bot(base: Settings, raw: Any, index: int) -> Settings:
    """把 JSON 里的一个机器人配置合并到全局默认值上。"""
    if not isinstance(raw, dict):
        raise ValueError(f"第 {index + 1} 个机器人配置必须是 JSON 对象")

    name = _text(raw.get("name") or raw.get("bot_name")) or f"bot{index + 1}"
    values = _collect_fields(raw, name)

    overrides: dict[str, Any] = {}
    for env_name, value in values.items():
        attr, kind = _ENV_FIELDS[env_name]
        if value is not None:
            overrides[attr] = _coerce(value, kind, f"机器人 {name} 的 {env_name}")

    # 规范化：Dify 地址去掉尾部斜杠，应用类型统一小写
    overrides["dify_api_base"] = (
        overrides.get("dify_api_base") or base.dify_api_base
    ).rstrip("/")
    overrides["dify_app_type"] = _app_type(
        overrides.get("dify_app_type", base.dify_app_type), f"机器人 {name}"
    )

    bot = replace(base, bot_name=name, **overrides)

    for field_name, value in (
        ("WECOM_BOT_ID", bot.wecom_bot_id),
        ("WECOM_SECRET", bot.wecom_secret),
        ("DIFY_API_KEY", bot.dify_api_key),
    ):
        if not value:
            raise ValueError(f"机器人 {name} 缺少 {field_name}")

    # 没配 IMAGE_STORAGE_DIR 时按机器人名分子目录，天然避免图片互相清理
    if "IMAGE_STORAGE_DIR" not in values or not bot.image_storage_dir.strip():
        bot = replace(
            bot,
            image_storage_dir=str(
                Path(base.image_storage_dir) / _clean_dir_name(name, index)
            ),
        )

    # 相对目录统一锚定到项目根目录，换个目录启动也不会把图片写丢
    bot = replace(
        bot, image_storage_dir=_resolve_storage_dir(bot.image_storage_dir)
    )

    bot.validate()
    return bot


def _collect_fields(raw: Mapping[str, Any], name: str) -> dict[str, Any]:
    """把「嵌套写法」和「扁平环境变量写法」统一成 {环境变量名: 值}。"""
    values: dict[str, Any] = {}

    for section_name, mapping in _SECTIONS.items():
        section = _section(raw, section_name, name)
        for key, env_name in mapping.items():
            if key in section:
                values[env_name] = section[key]

    # 顶层直接写环境变量名（和 .env 一样）；顶层优先于嵌套
    for key, value in raw.items():
        if key in _ENV_FIELDS:
            values[key] = value

    return values


def _section(raw: Mapping[str, Any], key: str, bot: str) -> Mapping[str, Any]:
    value = raw.get(key) or {}
    if not isinstance(value, dict):
        raise ValueError(f"机器人 {bot} 的 {key} 必须是 JSON 对象")
    return value


def _text(value: Any, default: str = "") -> str:
    return default if value is None else str(value).strip()


def _clean_dir_name(name: str, index: int) -> str:
    """把机器人名转成安全的目录名，避免路径穿越。"""
    cleaned = _NAME_UNSAFE.sub("_", name).strip("._-")
    return cleaned or f"bot{index + 1}"


def _check_unique(bots: list[Settings]) -> None:
    """机器人名、企微 bot_id、图片目录都不能重复，否则会串或互相清理。"""
    names = _duplicates(bot.bot_name.casefold() for bot in bots)
    if names:
        raise ValueError("机器人 name 重复: " + ", ".join(names))

    bot_ids = _duplicates(bot.wecom_bot_id for bot in bots)
    if bot_ids:
        raise ValueError(
            "wecom.bot_id 重复（同一个企微机器人不能配置两次）: "
            + ", ".join(bot_ids)
        )

    dirs = _duplicates(
        os.path.normcase(os.path.abspath(bot.image_storage_dir)) for bot in bots
    )
    if dirs:
        raise ValueError(
            "多个机器人使用了同一个图片目录（会互相清理）: " + ", ".join(dirs)
        )


def _duplicates(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    found: list[str] = []
    for value in values:
        if value in seen and value not in found:
            found.append(value)
        seen.add(value)
    return found


def _resolve_config_path(path: str) -> Path:
    """把 BOTS_CONFIG_FILE 解析成真实路径。

    相对路径先按「项目根目录」找（``dify_on_wecom`` 包的上一层），
    找不到再按当前工作目录找，避免从别的目录启动时报 FileNotFoundError。
    """
    config_file = Path(path).expanduser()
    if config_file.is_absolute():
        return config_file

    project_root = Path(__file__).resolve().parent.parent
    candidate = project_root / config_file
    if candidate.is_file():
        return candidate
    return config_file.resolve()


def _resolve_storage_dir(value: str) -> str:
    """相对图片目录按项目根目录解析，保证不管从哪启动都指向同一处。"""
    path = Path(value).expanduser()
    if path.is_absolute():
        return str(path)
    return str(Path(__file__).resolve().parent.parent / path)
