import re
from typing import List

import astrbot.api.message_components as Comp
from astrbot.api.event import AstrMessageEvent

QQ_OFFICIAL_PLATFORMS = frozenset({"qq_official", "qq_official_webhook"})
_SYNTHETIC_AT_IDS = frozenset({"all", "qq_official", "unknown_selfid"})
_QQ_MENTION_TAG_RE = re.compile(
    r'<qqbot-at-user\s+id="[^"]*"\s*/>|<qqbot-at-everyone\s*/>|<@!?[A-Za-z0-9_-]+>'
)


def is_qq_official(event: AstrMessageEvent) -> bool:
    """判断事件是否来自 QQ 官方机器人平台（WebSocket 或 Webhook）。"""
    return event.get_platform_name() in QQ_OFFICIAL_PLATFORMS


def is_qq_official_guild(event: AstrMessageEvent) -> bool:
    """判断事件是否来自 QQ 官方频道（文字子频道或频道私信）。"""
    if not is_qq_official(event):
        return False
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if raw is None:
        return False
    if getattr(raw, "group_openid", None):
        return False
    if getattr(raw, "scene", None) == "guild":
        return True
    return bool(getattr(raw, "channel_id", None) or getattr(raw, "guild_id", None))


def is_ignored_at(event: AstrMessageEvent, seg: Comp.At) -> bool:
    """判断某个 At 消息段是否应被忽略（系统占位或 QQ 官方平台的唤醒 @机器人）。"""
    qq = str(getattr(seg, "qq", "") or "").strip()
    if not qq or qq in _SYNTHETIC_AT_IDS:
        return True
    if is_qq_official(event):
        self_id = str(event.get_self_id() or "").strip()
        if self_id and qq == self_id:
            return True
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        mentions = getattr(raw, "mentions", None) or []
        for mention in mentions:
            if (
                getattr(mention, "is_you", False) is True
                and str(getattr(mention, "id", "") or "") == qq
            ):
                return True
    return False


def extract_plain_text(event: AstrMessageEvent) -> str:
    """从消息链提取纯文本，并清理 QQ 官方平台可能残留的原始提及标记。"""
    text = " ".join(
        c.text for c in event.get_messages()
        if isinstance(c, Comp.Plain) and c.text
    )
    if is_qq_official(event) and text:
        text = _QQ_MENTION_TAG_RE.sub(" ", text)
    return text.strip()


def get_ats(event: AstrMessageEvent) -> List[str]:
    """从消息事件中提取所有有效 @ 用户的 ID（已过滤机器人唤醒提及与占位 ID）。"""
    user_ids: List[str] = []
    for seg in event.get_messages():
        if isinstance(seg, Comp.At) and not is_ignored_at(event, seg):
            user_ids.append(str(seg.qq).strip())
    return user_ids
