from collections.abc import Mapping
from enum import IntEnum
from functools import wraps

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .utils import qq_sender_role


class PermLevel(IntEnum):
    """数字越小权限越高；插件管理员在授权群内等同于群管理员。"""

    SUPERUSER = 0
    OWNER = 1
    ADMIN = 2
    MEMBER = 3

    def __str__(self) -> str:
        return ("超管", "群主", "管理员", "成员")[self]


class PermissionManager:
    """每个插件实例独立持有配置快照及数据库引用。"""

    def __init__(self, superusers, perms, recorder_instance):
        self.superusers = frozenset(str(uid) for uid in superusers if uid)
        self.recorder = recorder_instance
        # 只有 schema 允许下放的指令才读取配置。未知指令或非法等级收紧到超管。
        config = perms if isinstance(perms, Mapping) else {}
        allowed = {
            str(level): level for level in PermLevel if level != PermLevel.MEMBER
        }
        self.requirements = {
            key: allowed.get(str(config.get(key)), PermLevel.SUPERUSER)
            for key in ("handle_refresh_memes", "handle_manager_list", "group_memes")
        }

    async def _native_level(
        self, event: AstrMessageEvent, group_id: str, uid: str
    ) -> PermLevel:
        """优先使用当前群成员的角色，频道等场景使用框架统一群信息。"""
        try:
            if role := qq_sender_role(event):
                return {"owner": PermLevel.OWNER, "admin": PermLevel.ADMIN}.get(
                    role, PermLevel.MEMBER
                )
            if event.get_platform_name() == "aiocqhttp" and getattr(event, "bot", None):
                member = await event.bot.get_group_member_info(
                    group_id=int(group_id), user_id=int(uid), no_cache=True
                )
                return {"owner": PermLevel.OWNER, "admin": PermLevel.ADMIN}.get(
                    member.get("role"), PermLevel.MEMBER
                )
            group = await event.get_group(group_id=group_id)
            if group:
                owner = getattr(group, "group_owner", None)
                if owner and uid == str(owner):
                    return PermLevel.OWNER
                admins = getattr(group, "group_admins", None) or ()
                if uid in map(str, admins):
                    return PermLevel.ADMIN
        except Exception:
            logger.warning(
                "无法获取群成员身份，将仅检查插件管理员授权。", exc_info=True
            )
        return PermLevel.MEMBER

    async def perm_block(self, event: AstrMessageEvent, perm_key: str) -> str | None:
        """仅检查消息发送者；私聊不能使用群内身份。"""
        uid = str(event.get_sender_id() or "")
        if uid and (event.is_admin() or uid in self.superusers):
            return None
        required = self.requirements.get(perm_key, PermLevel.SUPERUSER)
        if required == PermLevel.SUPERUSER:
            return "❌ 此指令仅限超管使用。"
        group_id = event.get_group_id()
        if uid and group_id:
            if await self._native_level(event, group_id, uid) <= required:
                return None
            if (
                required == PermLevel.ADMIN
                and await self.recorder.is_plugin_group_admin(group_id, uid)
            ):
                return None
        return f"❌ 您的权限不足以使用此指令（需要：{required}）。"


def perm_required(perm_key: str | None = None):
    """统一管理指令的鉴权、失败回执和事件终止，保留异步生成器语义。"""

    def decorator(handler):
        key = perm_key or handler.__name__

        @wraps(handler)
        async def wrapper(self, event: AstrMessageEvent, *args, **kwargs):
            try:
                denial = await self.permission_manager.perm_block(event, key)
                if denial:
                    yield event.plain_result(denial)
                    return
                async for result in handler(self, event, *args, **kwargs):
                    yield result
            except Exception:
                logger.error(f"管理指令 {key} 执行失败", exc_info=True)
                yield event.plain_result("操作失败，请检查后台日志。")
            finally:
                event.stop_event()

        return wrapper

    return decorator
