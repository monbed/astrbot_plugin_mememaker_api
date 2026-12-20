"""命令路由、图片采集与权限检查共用的消息识别规则。"""

import re
from types import SimpleNamespace

import astrbot.api.message_components as Comp
from astrbot.api.event import AstrMessageEvent

QQ_OFFICIAL_PLATFORMS = frozenset({"qq_official", "qq_official_webhook"})
AVATAR_MISSING = "mememaker_mentioned_avatar_missing"
_SYNTHETIC_AT_IDS = frozenset({"all", "qq_official", "unknown_selfid"})
_QQ_MENTION_TAG_RE = re.compile(
    r'<qqbot-at-user\s+id="([^"]+)"\s*/>|<@!?([A-Za-z0-9_-]+)>|<qqbot-at-everyone\s*/>'
)


def session_key(event: AstrMessageEvent) -> str:
    """不依赖框架的会话隔离配置，且允许各平台 ID 自身含有分隔符。"""
    platform = event.get_platform_id() or event.get_platform_name()
    return repr(
        (str(platform), str(event.get_group_id() or ""), str(event.get_sender_id()))
    )


def is_qq_official(event: AstrMessageEvent) -> bool:
    """判断事件是否来自 QQ 官方机器人平台（WebSocket 或 Webhook）。"""
    return event.get_platform_name() in QQ_OFFICIAL_PLATFORMS


def prepare_reply(event: AstrMessageEvent, result):
    """官 Q 默认使用 Markdown，帮助、参数和用户输入均应按原文展示。"""
    if is_qq_official(event):
        result.use_markdown(False)
    return result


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


def qq_sender_role(event: AstrMessageEvent) -> str | None:
    """4.30 的群消息包装器未保留 member_role 属性，原始载荷仍包含该字段。"""
    if not is_qq_official(event):
        return None
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    payload = getattr(raw, "raw_data", None)
    if not isinstance(payload, dict):
        return None
    author = payload.get("author")
    group, sender = event.get_group_id(), event.get_sender_id()
    # 只信任本次当前群发送者的角色，不能使用被 @ 用户或引用消息的身份。
    if (
        not group
        or not sender
        or payload.get("group_openid") != group
        or not isinstance(author, dict)
        or author.get("member_openid") != sender
    ):
        return None
    role = author.get("member_role")
    return role if role in ("owner", "admin", "member") else None


def qq_mentions(event: AstrMessageEvent):
    """频道私信的 botpy 对象没有 mentions；4.30 的 raw_data 仍保留事件原文。"""
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    payload = getattr(raw, "raw_data", None)
    entries = payload.get("mentions") if isinstance(payload, dict) else None
    if isinstance(entries, list) and entries:
        return [SimpleNamespace(**item) for item in entries if isinstance(item, dict)]
    return getattr(raw, "mentions", None) or ()


def message_parts(event: AstrMessageEvent):
    """保留 AstrBot 已解析的 At；仅用本条事件确认的 mentions 补齐频道中残留的标记。"""
    parts = event.get_messages()
    if not is_qq_official(event):
        return parts
    mentions = qq_mentions(event)
    existing = {str(part.qq) for part in parts if isinstance(part, Comp.At)}
    result = []
    for part in parts:
        if not isinstance(part, Comp.Plain) or "<" not in part.text:
            result.append(part)
            continue
        pos = 0
        for tag in _QQ_MENTION_TAG_RE.finditer(part.text):
            uid = tag[1] or tag[2]
            mention = next(
                (m for m in mentions if uid and matches_mention(m, uid)), None
            )
            if (
                uid
                and not mention
                and uid not in existing
                and uid != event.get_self_id()
            ):
                continue  # 普通文本中的伪标记不是用户身份。
            if tag.start() > pos:
                result.append(Comp.Plain(text=part.text[pos : tag.start()]))
            if mention and uid not in existing:
                result.append(
                    Comp.At(qq=uid, name=getattr(mention, "username", None) or "")
                )
            pos = tag.end()
        if pos < len(part.text):
            result.append(Comp.Plain(text=part.text[pos:]))
    return result


def is_ignored_at(event: AstrMessageEvent, seg: Comp.At) -> bool:
    """判断某个 At 消息段是否应被忽略（系统占位或 QQ 官方平台的唤醒 @机器人）。"""
    qq = str(getattr(seg, "qq", "") or "").strip()
    if not qq or qq in _SYNTHETIC_AT_IDS:
        return True
    if is_qq_official(event):
        self_id = str(event.get_self_id() or "").strip()
        if self_id and qq == self_id:
            return True
        for mention in qq_mentions(event):
            if matches_mention(mention, qq) and (
                getattr(mention, "is_you", False)
                or getattr(mention, "scope", None) == "all"
            ):
                return True
    return False


def matches_mention(mention, user_id: str) -> bool:
    """QQ 频道、群和私聊提及使用不同的标识字段。"""
    return any(
        str(getattr(mention, field, "") or "") == user_id
        for field in ("id", "member_openid", "user_openid")
    )


def mention_target(event: AstrMessageEvent, seg: Comp.At) -> tuple[str, str]:
    """群成员使用 member_openid 与群昵称，频道使用原本的用户标识。"""
    uid = str(seg.qq).strip()
    name = getattr(seg, "name", None)
    if is_qq_official(event):
        for mention in qq_mentions(event):
            if matches_mention(mention, uid):
                uid = getattr(mention, "member_openid", None) or uid
                name = (
                    getattr(mention, "member_nickname", None)
                    or name
                    or getattr(mention, "username", None)
                )
                break
    return uid, name or uid


def extract_plain_text(event: AstrMessageEvent) -> str:
    """从消息链提取纯文本，并清理 QQ 官方平台可能残留的原始提及标记。"""
    text = " ".join(
        c.text for c in message_parts(event) if isinstance(c, Comp.Plain) and c.text
    )
    return text.strip()


def get_ats(event: AstrMessageEvent) -> list[str]:
    """从消息事件中提取所有有效 @ 用户的 ID（已过滤机器人唤醒提及与占位 ID）。"""
    return [
        mention_target(event, seg)[0]
        for seg in message_parts(event)
        if isinstance(seg, Comp.At) and not is_ignored_at(event, seg)
    ]
