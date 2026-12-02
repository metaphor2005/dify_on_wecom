"""消息过滤：前缀匹配、群白名单、回复前缀、内容截断。"""

from __future__ import annotations

import re

# 群聊回调的正文形如 "@RobotA 你好"，开头的 @xxx 可能有多个
MENTION_PATTERN = re.compile(r"^(\s*@[^\s@]+)+")
PREFIX_TRIM_CHARS = " \t\r\n:：,，;；-—"


def strip_leading_mentions(text: str) -> str:
    """去掉开头的 @机器人名。"""
    return MENTION_PATTERN.sub("", text, count=1).strip()


def match_prefix(text: str, prefixes: tuple[str, ...]) -> str | None:
    """返回去掉前缀后的正文；未匹配返回 None。

    空前缀 "" 表示不需要前缀，直接放行。
    """
    if not prefixes:
        return text.strip()

    for prefix in prefixes:
        if prefix == "":
            return text.strip()
        if text.lower().startswith(prefix.lower()):
            return text[len(prefix) :].lstrip(PREFIX_TRIM_CHARS).strip()
    return None


def resolve_single_text(text: str, prefixes: tuple[str, ...]) -> str | None:
    """单聊：按配置决定是否需要前缀。"""
    return match_prefix(text.strip(), prefixes)


def resolve_group_text(text: str, prefixes: tuple[str, ...]) -> str | None:
    """群聊：先去掉 @机器人名，再匹配前缀。

    企业微信长连接模式下，群聊只有 @机器人 时才有回调，
    因此配置成 ["@bot"] 这种以 @ 开头的前缀时，只要消息 @ 了机器人就算命中。
    """
    mention_stripped = strip_leading_mentions(text)
    matched = match_prefix(mention_stripped, prefixes)
    if matched is not None:
        return matched

    matched = match_prefix(text.strip(), prefixes)
    if matched is not None:
        return matched

    if text.lstrip().startswith("@") and any(p.startswith("@") for p in prefixes):
        return mention_stripped
    return None


def group_allowed(chatid: str, whitelist: tuple[str, ...]) -> bool:
    """群白名单。ALL_GROUP / * 表示全部放行。

    长连接回调里没有群名称，这里用 chatid（群会话 ID）匹配。
    """
    if not whitelist:
        return False
    normalized = {item.strip().lower() for item in whitelist}
    if "all_group" in normalized or "*" in normalized:
        return True
    return bool(chatid) and chatid.lower() in normalized


def apply_reply_prefix(prefix: str, text: str) -> str:
    """给最终回复加前缀（只用于单聊）。"""
    return f"{prefix}{text}" if prefix else text


def truncate_content(text: str, limit: int) -> str:
    """按字符数截断，避免超过企微 markdown 的 20480 字节限制。"""
    if limit <= 0 or len(text) <= limit:
        return text
    suffix = "\n\n…（内容过长，已截断）"
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)].rstrip() + suffix
