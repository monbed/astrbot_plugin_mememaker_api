from functools import wraps
import inspect
from typing import Awaitable, Callable, Any, AsyncGenerator, Dict, List, Optional, Union, cast
from enum import IntEnum

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent


class PermLevel(IntEnum):
    """定义用户的权限等级。数字越小，权限越高。"""
    SUPERUSER = 0
    OWNER = 1
    ADMIN = 2
    MEMBER = 3
    UNKNOWN = 4

    def __str__(self):
        return {
            PermLevel.SUPERUSER: "超管",
            PermLevel.OWNER: "群主",
            PermLevel.ADMIN: "管理员",
            PermLevel.MEMBER: "成员",
        }.get(self, "未知")

    @classmethod
    def from_str(cls, perm_str: str):
        return {
            "超管": cls.SUPERUSER,
            "群主": cls.OWNER,
            "管理员": cls.ADMIN,
            "成员": cls.MEMBER,
        }.get(perm_str, cls.UNKNOWN)


class PermissionManager:
    _instance: Optional["PermissionManager"] = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(
        self,
        superusers: Optional[List[str]] = None,
        perms: Optional[Dict[str, str]] = None,
        recorder_instance=None, # 保留 recorder 用于插件管理员检查
    ):
        if self._initialized:
            return
        self.superusers = superusers or []
        if perms is None:
            raise ValueError("初始化必须传入 perms")
        self.perms: Dict[str, PermLevel] = {
            k: PermLevel.from_str(v) for k, v in perms.items()
        }
        self.recorder = recorder_instance
        self._initialized = True

    def configure(
        self,
        superusers: Optional[List[str]] = None,
        perms: Optional[Dict[str, str]] = None,
        recorder_instance=None,
    ) -> None:
        """在插件重载或配置更新时刷新权限管理器状态，避免残留旧配置或已关闭的数据库连接。"""
        if superusers is not None:
            self.superusers = list(superusers)
        if perms is not None:
            self.perms = {k: PermLevel.from_str(v) for k, v in perms.items()}
        if recorder_instance is not None:
            self.recorder = recorder_instance
        self._initialized = True

    @classmethod
    def get_instance(
        cls,
        superusers: Optional[List[str]] = None,
        perms: Optional[Dict[str, str]] = None,
        recorder_instance=None,
    ) -> "PermissionManager":
        if cls._instance is None:
            cls._instance = cls(
                superusers=superusers,
                perms=perms,
                recorder_instance=recorder_instance,
            )
        elif superusers is not None or perms is not None or recorder_instance is not None:
            cls._instance.configure(
                superusers=superusers,
                perms=perms,
                recorder_instance=recorder_instance,
            )
        return cls._instance

    async def _get_native_role(
        self, event: AstrMessageEvent, group_id: str, user_id: str
    ) -> Optional[str]:
        """查询用户在群内的原生身份，返回 "owner" / "admin" / "member" / None（查询失败）。

        - aiocqhttp（OneBot）：直接调 get_group_member_info，只查一个人，开销最小；
        - 其他平台：走框架统一的 event.get_group()，从 Group.group_owner / group_admins 判断。
        """
        bot = getattr(event, "bot", None)
        if event.get_platform_name() == "aiocqhttp" and bot is not None:
            try:
                info = await bot.get_group_member_info(
                    group_id=int(group_id), user_id=int(user_id), no_cache=True
                )
                return (info or {}).get("role", "member")
            except Exception:
                logger.warning(f"无法获取用户 {user_id} 在群 {group_id} 的原生权限信息。")
                return None

        try:
            group = await event.get_group(group_id=group_id)
        except Exception as e:
            logger.warning(f"通过框架获取群 {group_id} 信息失败: {e}")
            return None
        if not group:
            return None
        if group.group_owner and str(group.group_owner) == user_id:
            return "owner"
        if group.group_admins and user_id in {str(a) for a in group.group_admins}:
            return "admin"
        return "member"

    async def get_perm_level(
        self, event: AstrMessageEvent, user_id: str | int
    ) -> PermLevel:
        user_id = str(user_id)
        if not user_id:
            return PermLevel.MEMBER

        # 1. 超级用户：插件配置的 admins_id 列表，或框架已判定的 AstrBot 管理员（event.role == "admin"）
        #    先于群判断，这样超管在私聊里也能使用全局管理指令。
        if user_id in self.superusers:
            return PermLevel.SUPERUSER
        if user_id == str(event.get_sender_id()) and event.is_admin():
            return PermLevel.SUPERUSER

        group_id = event.get_group_id()
        if not group_id:
            return PermLevel.MEMBER # 私聊视为普通成员

        # 2. 检查平台原生权限（群主/管理员）
        role = await self._get_native_role(event, group_id, user_id)
        if role == "owner":
            return PermLevel.OWNER
        if role == "admin":
            return PermLevel.ADMIN

        # 3. 检查是否为插件数据库中手动设置的管理员
        if self.recorder and await self.recorder.is_plugin_group_admin(
            group_id, user_id
        ):
            return PermLevel.ADMIN  # 插件管理员等同于群管理员

        # 4. 如果以上都不是，则为普通成员
        return PermLevel.MEMBER

    # perm_block 只检查用户权限，不检查机器人自身或@对象
    async def perm_block(
        self, event: AstrMessageEvent, perm_key: str
    ) -> str | None:
        user_level = await self.get_perm_level(event, user_id=event.get_sender_id())
        required_level = self.perms.get(perm_key)

        if required_level is None:
            return None # 如果指令没有在perms中定义，则不进行权限控制

        if user_level > required_level:
            return f"❌ 您的权限（{user_level}）不足以使用此指令（需要：{required_level}）"

        return None


def perm_required(perm_key: str | None = None):
    """权限检查装饰器。"""
    def decorator(
        func: Callable[..., Union[AsyncGenerator[Any, Any], Awaitable[Any]]],
    ) -> Callable[..., AsyncGenerator[Any, Any]]:
        actual_perm_key = perm_key or func.__name__
        @wraps(func)
        async def wrapper(
            plugin_instance: Any,
            event: AstrMessageEvent,
            *args: Any,
            **kwargs: Any,
        ) -> AsyncGenerator[Any, Any]:
            perm_manager = PermissionManager.get_instance()

            if not perm_manager._initialized:
                logger.error(f"PermissionManager 未初始化（尝试访问权限项：{perm_key}）")
                yield event.plain_result("内部错误：权限系统未正确加载")
                event.stop_event()
                return

            # 判断权限
            result = await perm_manager.perm_block(event, perm_key=actual_perm_key)
            if result:
                yield event.plain_result(result)
                event.stop_event()
                return

            # 执行原始方法
            if inspect.isasyncgenfunction(func):
                async for item in func(plugin_instance, event, *args, **kwargs):
                    yield item
            else:
                await cast(
                    Awaitable[Any], func(plugin_instance, event, *args, **kwargs)
                )

        return wrapper
    return decorator
