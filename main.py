import asyncio
import os
from collections import OrderedDict
from contextlib import AsyncExitStack
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .api_client import APIClient
from .core.permission import PermissionManager
from .core.settings import load_settings
from .core.utils import extract_plain_text, is_qq_official, prepare_reply, session_key
from .external_packs import ExternalPackManager
from .handlers.delivery import DeliveryHandlers
from .handlers.generation import PREFETCHED_IMAGES_EXTRA_KEY, GenerationHandlers
from .handlers.help import HelpHandlers
from .handlers.info import InfoHandlers
from .handlers.management import ManagementHandlers
from .handlers.search import SearchHandlers
from .handlers.statistics import StatisticsHandlers
from .handlers.tools import ToolHandlers
from .local_client import LocalMemeClient
from .manager import MemeManager
from .recorder import StatsRecorder

# 限制去重表占用；与 QQ 的单条消息回复额度无关。
_QQ_RECENT_MESSAGES = 1024

_TOOLS = {
    "水平翻转": "flip_horizontal",
    "竖直翻转": "flip_vertical",
    "旋转": "rotate",
    "缩放": "resize",
    "裁剪": "crop",
    "灰度": "grayscale",
    "反色": "invert",
    "水平拼接": "merge_horizontal",
    "竖直拼接": "merge_vertical",
    "纵向拼接": "merge_vertical",
    "gif分解": "gif_split",
    "gif合成": "gif_merge",
    "gif倒放": "gif_reverse",
    "gif变速": "gif_change_duration",
}


def _user_message(event: AstrMessageEvent) -> bool:
    """排除程序唤醒、按钮、视图回调以及机器人自己的消息。"""
    if (
        event.event_kind != "message"
        or event.is_button_interaction()
        or event.get_ui_interaction() is not None
    ):
        return False
    sender = str(event.get_sender_id() or "")
    return bool(sender) and sender != str(event.get_self_id() or "")


class MemeMakerApiPlugin(
    Star,
    HelpHandlers,
    SearchHandlers,
    InfoHandlers,
    ManagementHandlers,
    StatisticsHandlers,
    ToolHandlers,
    GenerationHandlers,
    DeliveryHandlers,
):
    """表情制作、图片工具和表情库管理。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.meme_manager = MemeManager()
        self.pack_lock = asyncio.Lock()
        self._resources = AsyncExitStack()
        self._background_tasks: set[asyncio.Task] = set()
        self.active_sessions: dict[str, asyncio.Queue[AstrMessageEvent] | None] = {}
        self.search_sessions = {}
        self.processing_events = set()
        # 官 Q 可能在 handler 返回后重投。只缓存已消费的消息标识，不保留图片或事件对象。
        self._handled_qq: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._ready = False
        self._closing = False
        self.tools = _TOOLS
        self.commands = {
            "表情帮助": self.handle_meme_help,
            "表情列表": self.handle_meme_list,
            "表情详情": self.handle_meme_info,
            "表情详细": self.handle_meme_info,
            "表情搜索": self.handle_meme_search,
            "刷新表情": self.handle_refresh_memes,
            "禁用表情": self.handle_disable_meme,
            "启用表情": self.handle_enable_meme,
            "管理列表": self.handle_manager_list,
            "全局禁用表情": self.handle_global_disable_meme,
            "全局启用表情": self.handle_global_enable_meme,
            "群管理员": self.handle_group_admin_manager,
            "表情库列表": self.handle_pack_list,
            "扩展表情列表": self.handle_pack_list,
            "添加表情库": self.handle_pack_add,
            "更新表情库": self.handle_pack_update,
            "删除表情库": self.handle_pack_remove,
        }
        self._command_names = sorted(
            (*self.commands, *self.tools, "随机表情"), key=len, reverse=True
        )

    def _configure(self, settings: dict):
        """处理器只读取已校验的配置，用户配置本身仅在管理指令保存时修改。"""
        basic = settings["basic"]
        self.pack_management_enabled = not basic["api_url"]
        self.prefix = basic["command_prefix"]
        self.timeout = basic["timeout"]
        self.fuzzy_match = basic["fuzzy_match"]
        self.use_sender_when_no_image = basic["use_sender_when_no_image"]
        interactive = settings["interactive_settings"]
        self.interactive_enabled = interactive["enabled"]
        self.session_timeout = interactive["timeout"]
        self.recall_enabled = interactive["recall_prompts"]
        self.reprompt_threshold = interactive["reprompt_threshold"]
        multi = settings["multi_image_options"]
        self.direct_send_threshold = multi["direct_send_threshold"]
        self.send_forward_msg = multi["send_forward_msg"]
        self.zip_threshold = multi["zip_threshold"]
        self.zip_use_base64 = multi["zip_use_base64"]

    async def initialize(self):
        """先完成本地状态初始化，下载和构建索引不阻塞 AstrBot 启动。"""
        try:
            settings = load_settings(self.config)
            self._configure(settings)
            data_dir = StarTools.get_data_dir()
            self.recorder = StatsRecorder(data_dir / "usage_stats.db")
            self._resources.push_async_callback(self.recorder.close)
            await self.recorder.initialize()
            admins = self.context.get_config().get("admins_id", [])
            self.permission_manager = PermissionManager(
                admins if isinstance(admins, list) else [],
                settings["perms"],
                self.recorder,
            )
            check_updates = False
            if self.pack_management_enabled:
                packs = settings["external_packs"]
                self.external_repos = packs["repos"]
                check_updates = packs["auto_check_update_on_startup"]
                managed_home = (data_dir / "meme_home").resolve()
                previous = os.environ.get("MEME_HOME")
                self.meme_home = (
                    Path(
                        packs["meme_home"].strip()
                        or (previous or "").strip()
                        or managed_home
                    )
                    .expanduser()
                    .resolve()
                )
                os.environ["MEME_HOME"] = str(self.meme_home)
                self._resources.callback(self._restore_home, previous)
                self.pack_manager = ExternalPackManager(
                    data_dir=data_dir,
                    meme_home=self.meme_home,
                    github_proxy=packs["github_proxy"],
                    github_token=packs["github_token"],
                    managed_home=self.meme_home == managed_home,
                    timeout=self.timeout,
                    download_timeout=packs["download_timeout"],
                )
                self._resources.push_async_callback(self.pack_manager.close)
                self.api_client = LocalMemeClient(self.timeout)
            else:
                self.api_client = APIClient(settings["basic"]["api_url"], self.timeout)
            self._resources.push_async_callback(self.api_client.close)
            self._startup = self._create_background_task(self._bootstrap(check_updates))
        except BaseException:
            await self._resources.aclose()
            raise

    def _restore_home(self, previous: str | None):
        """不覆盖运行中由其他组件修改的环境变量。"""
        if os.environ.get("MEME_HOME") == str(self.meme_home):
            if previous is None:
                os.environ.pop("MEME_HOME", None)
            else:
                os.environ["MEME_HOME"] = previous

    async def _bootstrap(self, check_updates: bool):
        """隔离检查结束前禁止任何指令触发 Rust 的首次加载。"""
        if self.pack_management_enabled:
            try:
                async with self.pack_lock:
                    results = await self.pack_manager.sync_all(
                        self.external_repos, check_updates=check_updates
                    )
                    for result in results:
                        log = (
                            logger.warning
                            if result.status in ("failed", "partial")
                            else logger.info
                        )
                        log("表情库 %s：%s", result.repo_key, result.message)
            except Exception:
                logger.error("表情库启动检查失败", exc_info=True)
                return
            try:
                await self.api_client.check_resources()
            except Exception:
                logger.warning("素材检查失败，将使用已有素材", exc_info=True)
        await self.meme_manager.refresh_memes(self.api_client)
        # 首次拉取失败也允许管理员使用刷新指令恢复。
        self._ready = True

    async def _save_plugin_config(self):
        """4.30 的异步保存返回 False 表示快照已过期。"""
        if not await self.config.save_config_async():
            raise RuntimeError("配置已变更，未保存旧快照")

    def _create_background_task(self, coroutine):
        """统一跟踪后台任务，并及时读取异常。"""

        def done(task):
            self._background_tasks.discard(task)
            if not task.cancelled() and (exc := task.exception()):
                logger.error("表情后台任务失败", exc_info=exc)

        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(done)
        return task

    async def terminate(self):
        """停止接收新消息，等待任务和连接清理完成。"""
        self._closing = True
        tasks = tuple(self._background_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.active_sessions.clear()
        for page in self.search_sessions.values():
            page.timer.cancel()
        self.search_sessions.clear()
        self.processing_events.clear()
        self._handled_qq.clear()
        await self._resources.aclose()

    async def _prefetch_images(self, event: AstrMessageEvent):
        """在 AstrBot 清理临时图片前保存字节；空列表也是已预取的结果。"""
        if event.get_extra(PREFETCHED_IMAGES_EXTRA_KEY) is None:
            images = await self._get_images_from_message(event)
            event.set_extra(PREFETCHED_IMAGES_EXTRA_KEY, images)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def universal_handler(self, event: AstrMessageEvent):
        """优先处理当前用户的补参和翻页，再解析带前缀的命令。"""
        if self._closing or not _user_message(event):
            return
        session = session_key(event)
        message = getattr(event.message_obj, "message_id", None)
        key = (session, str(message or id(event)))
        track_qq = bool(message) and is_qq_official(event)
        if track_qq and key in self._handled_qq:
            event.stop_event()
            return
        if key in self.processing_events:
            return
        self.processing_events.add(key)
        try:
            queue = self.active_sessions.get(session)
            if queue is not None:
                await self._prefetch_images(event)
                if self.active_sessions.get(session) is queue and not queue.full():
                    queue.put_nowait(event)
                    event.stop_event()
                    return
            text = extract_plain_text(event)
            if page := self.turn_page(session, text):
                yield prepare_reply(event, event.plain_result(page))
                event.stop_event()
                return
            if not text.startswith(self.prefix):
                return
            text = text[len(self.prefix) :].strip()
            if not text:
                return
            cmd = next(
                (name for name in self._command_names if text.startswith(name)), None
            )
            stats = self.parse_stats_query(text)
            if not self._ready and cmd != "表情帮助":
                if cmd or stats:
                    status = event.plain_result(
                        "表情库检查失败，请检查日志后重载插件。"
                        if self._startup.done()
                        else "表情库正在准备中，请稍后重试。"
                    )
                    yield prepare_reply(event, status)
                    event.stop_event()
                return
            if stats:
                results = self.handle_meme_stats(event, stats)
            elif cmd and cmd != "随机表情":
                args = text[len(cmd) :].strip()
                if cmd in self.tools:
                    results = self.handle_image_tool(event, self.tools[cmd], args)
                else:
                    results = self.commands[cmd](event, args)
            else:
                if cmd:
                    handler, args = self.handle_random_meme, (text[len(cmd) :].strip(),)
                else:
                    trigger = await self.meme_manager.resolve(
                        text, self.fuzzy_match, self.recorder, event.get_group_id()
                    )
                    if trigger is None:
                        return
                    if trigger.shortcut is not None:
                        handler = self.handle_shortcut
                        args = (
                            trigger.meme,
                            trigger.shortcut,
                            trigger.match,
                            trigger.arguments,
                        )
                    else:
                        handler, args = (
                            self.meme_generate_handler,
                            (trigger.meme, trigger.arguments),
                        )
                await self._prefetch_images(event)
                if not self._closing:
                    self._create_background_task(handler(event, *args))
                event.stop_event()
                return
            async for result in results:
                yield prepare_reply(event, result)
            event.stop_event()
        except Exception:
            logger.error("表情消息处理失败", exc_info=True)
            yield prepare_reply(event, event.plain_result("表情处理失败，请稍后重试。"))
            event.stop_event()
        finally:
            self.processing_events.discard(key)
            if track_qq and event.is_stopped() and not self._closing:
                self._handled_qq[key] = None
                if len(self._handled_qq) > _QQ_RECENT_MESSAGES:
                    self._handled_qq.popitem(last=False)
