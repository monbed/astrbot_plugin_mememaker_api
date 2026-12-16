import asyncio
import inspect
import shutil
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

# 核心导入：全部走 astrbot.api 稳定路径
from astrbot.api import logger, AstrBotConfig
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.event.filter import EventMessageType
from astrbot.api.star import Context, Star, StarTools

from .core.permission import PermissionManager
from .core.utils import extract_plain_text
from .api_client import APIClient
from .external_packs import (
    ExternalPackManager,
    detect_local_meme_generator_rustc,
    resolve_meme_home,
)
from .local_client import LocalMemeClient
from .manager import MemeManager
from .recorder import StatsRecorder

# 导入所有处理器 Mixin
from .handlers.help import HelpHandlers
from .handlers.search import SearchHandlers
from .handlers.management import ManagementHandlers
from .handlers.statistics import StatisticsHandlers
from .handlers.tools import ToolHandlers
from .handlers.generation import (
    GenerationHandlers,
    UserInGroupSessionFilter,
    PREFETCHED_IMAGES_EXTRA_KEY,
)
from .handlers.info import InfoHandlers

# 旧版本（作者 jmt059 时期）把数据放在 data/plugin_data/meme_maker_api 下；
# 现在改用框架按插件名自动解析的数据目录，首次启动时把旧数据库搬过来。
LEGACY_DATA_DIR_NAME = "meme_maker_api"
DB_FILE_NAME = "usage_stats.db"


# 插件元数据（名称/作者/版本/仓库）以 metadata.yaml 为准；
# @register 装饰器自 v3.5.19 起已废弃（现版本会触发 DeprecationWarning），框架自动识别 Star 子类。
class MemeMakerApiPlugin(
    Star,
    HelpHandlers,
    SearchHandlers,
    InfoHandlers,
    ManagementHandlers,
    StatisticsHandlers,
    ToolHandlers,
    GenerationHandlers
):
    """
    一个功能强大、高度模块化的表情包制作与图片处理插件。
    """
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        # 1. 加载配置
        # 空字符串不会被框架回填默认值，这里用 or 兜底
        raw_mode = str(self.config.get("backend_mode") or "local").strip().lower()
        self.backend_mode = raw_mode if raw_mode in ("local", "api") else "local"

        self.api_url = self.config.get("meme_generator_base_url") or "http://127.0.0.1:2233/"
        if not self.api_url.endswith('/'):
            self.api_url += '/'

        local_config = self.config.get("local_settings", {}) or {}
        self.check_resources_on_startup = bool(local_config.get("check_resources_on_startup", True))
        self.custom_meme_home = str(local_config.get("meme_home") or "").strip()

        packs_config = self.config.get("external_packs", {}) or {}
        raw_repos = packs_config.get("repos", [])
        self.external_repos: List[str] = (
            [str(r).strip() for r in raw_repos if str(r or "").strip()]
            if isinstance(raw_repos, list)
            else []
        )
        self.auto_check_pack_update = bool(packs_config.get("auto_check_update_on_startup", True))
        self.auto_update_meme_config = bool(packs_config.get("auto_update_config", True))
        self.github_proxy = str(packs_config.get("github_proxy") or "").strip()
        self.github_token = str(packs_config.get("github_token") or "").strip()
        self.preferred_rust_tag = str(packs_config.get("preferred_rust_tag") or "auto").strip()
        self.verify_rustc_abi = bool(packs_config.get("verify_rustc_abi", True))

        main_config = self.context.get_config()
        self.prefix = self.config.get("command_prefix", "-")
        self.superusers: List[str] = [str(uid) for uid in main_config.get("admins_id", [])]

        self.timeout = self.config.get("timeout", 20)
        self.fuzzy_match = self.config.get("fuzzy_match", True)
        self.use_sender_when_no_image = self.config.get("use_sender_when_no_image", True)
        self.bot_name = self.config.get("bot_display_name") or "Meme Bot"

        # 标签设置在 schema 中位于 label_settings 对象下（旧代码从顶层读取，导致始终使用默认值）
        label_config = self.config.get("label_settings", {}) or {}
        self.label_new_days = label_config.get("label_new_days", 7)
        self.label_hot_days = label_config.get("label_hot_days", 30)
        self.label_hot_threshold = label_config.get("label_hot_threshold", 20)

        interactive_config = self.config.get("interactive_settings", {}) or {}
        self.interactive_enabled = interactive_config.get("enabled", True)
        self.session_timeout = interactive_config.get("timeout", 60)
        recall_config = interactive_config.get("recall", {}) or {}
        self.recall_enabled = recall_config.get("enabled", False)

        reprompt_config = interactive_config.get("smart_reprompt", {}) or {}
        self.reprompt_enabled = reprompt_config.get("enabled", False)
        self.reprompt_threshold = reprompt_config.get("threshold", 2)

        multi_image_config = self.config.get("multi_image_options", {}) or {}
        self.direct_send_threshold = multi_image_config.get("direct_send_threshold", 3)
        self.send_forward_msg = multi_image_config.get("send_forward_msg", True)
        self.send_as_zip_enabled = multi_image_config.get("send_as_zip_enabled", True)
        self.zip_threshold = multi_image_config.get("zip_threshold", 20)
        self.zip_use_base64 = multi_image_config.get("zip_use_base64", False)

        # 2. 初始化所有管理器
        if self.backend_mode == "local":
            self.api_client: Any = LocalMemeClient(self.timeout)
        else:
            self.api_client = APIClient(self.api_url, self.timeout)
        self.meme_manager = MemeManager()

        # 数据目录：不传参数时框架从调用栈自动识别插件名（data/plugin_data/<插件名>），
        # 与 WebUI「卸载并删除数据」的清理路径保持一致。
        data_dir = StarTools.get_data_dir()
        # 在首次导入 meme_generator 前解析并应用 MEME_HOME：
        # local 模式默认落在插件数据目录 data/plugin_data/<插件名>/meme_home（便于 Docker 持久化与随插件卸载清理），
        # api 模式默认保持系统 $MEME_HOME 或 ~/.meme_generator 以匹配独立服务端。
        self.meme_home = resolve_meme_home(
            self.custom_meme_home,
            default_dir=(data_dir / "meme_home") if self.backend_mode == "local" else None,
            apply_env=(self.backend_mode == "local"),
        )
        self.db_path = data_dir / DB_FILE_NAME
        self._migrate_legacy_data(data_dir)
        self.recorder = StatsRecorder(self.db_path)
        self.pack_manager = ExternalPackManager(
            data_dir=data_dir,
            meme_home=self.meme_home,
            github_proxy=self.github_proxy,
            github_token=self.github_token,
            preferred_rust_tag=self.preferred_rust_tag,
            auto_update_config=self.auto_update_meme_config,
            verify_rustc_abi=self.verify_rustc_abi,
            timeout=max(int(self.timeout or 20), 60),
        )

        self.recall_message_ids: Dict[str, List[str]] = {}
        self.active_sessions: Dict[str, Any] = {}
        # 所有 fire-and-forget 的后台任务都登记在这里，terminate 时统一取消
        self._background_tasks: Set[asyncio.Task] = set()

        # 3. 构建指令到处理器的映射
        self.cmd_map = {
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
            "表情调用统计": self.handle_meme_stats,
            "随机表情": self.handle_random_meme,
            "水平翻转": "flip_horizontal",
            "竖直翻转": "flip_vertical",
            "纵向拼接": "merge_vertical",
            "旋转": "rotate",
            "缩放": "resize",
            "裁剪": "crop",
            "灰度": "grayscale",
            "反色": "invert",
            "水平拼接": "merge_horizontal",
            "竖直拼接": "merge_vertical",
            "gif分解": "gif_split",
            "gif合成": "gif_merge",
            "gif倒放": "gif_reverse",
            "gif变速": "gif_change_duration"
        }
        # 命令表按长度降序匹配，防止短命令截胡（如「表情」截胡「表情列表」）
        self._sorted_cmds = sorted(self.cmd_map.keys(), key=len, reverse=True)

        PermissionManager.get_instance(
            superusers=self.superusers,
            perms=self.config.get("perms", {}) or {},
            recorder_instance=self.recorder
        )
        logger.info("权限系统在插件初始化时加载完成。")
        self.processing_events: Set[Tuple[str, str, str]] = set()

    # ------------------------------------------------------------------ 生命周期

    async def initialize(self):
        """框架生命周期钩子：handler 绑定完成后调用，重 IO 初始化放这里。"""
        await self.recorder.initialize()
        # 启动引导放后台任务，避免资源/第三方库下载阻塞整个 AstrBot 启动流程
        self._create_background_task(self._startup_bootstrap())

    async def _startup_bootstrap(self) -> None:
        """按严格顺序完成：第三方表情库同步与更新检测 -> 自动配置 -> 内置素材补全 -> 首次加载表情表。

        顺序非常关键：Rust 版 meme_generator 在首次调用 get_memes() 时才会通过 LazyLock
        读取 $MEME_HOME/config.toml 并 dlopen libraries/ 中的动态库，因此把第三方库下载与
        config.toml 修改放在最前面，可实现首次启动或更新后即刻生效、无需二次重启。
        """
        if self.backend_mode == "local":
            try:
                host_rustc = await asyncio.to_thread(detect_local_meme_generator_rustc)
                self.pack_manager.host_rustc = host_rustc
                if host_rustc:
                    logger.info(f"检测到本地 meme-generator 本体编译工具链: rustc {host_rustc}")
            except Exception as e:
                logger.debug(f"探测本地 meme-generator rustc 版本失败: {e}")

        try:
            if self.external_repos or self.pack_manager.load_state():
                logger.info(
                    f"正在检查第三方表情包库（共 {len(self.external_repos)} 个，启动检测更新={self.auto_check_pack_update}）..."
                )
                results = await self.pack_manager.sync_all(
                    self.external_repos,
                    check_updates=self.auto_check_pack_update,
                )
                for item in results:
                    if item.status in ("installed", "updated", "pending_restart"):
                        logger.info(f"[第三方表情库] {item.repo_key}: {item.message}")
                    elif item.status in ("partial", "failed"):
                        logger.warning(f"[第三方表情库] {item.repo_key}: {item.message}")
            else:
                await asyncio.to_thread(self.pack_manager.apply_pending_updates)
                await asyncio.to_thread(self.pack_manager.quarantine_incompatible_libraries)
        except Exception as e:
            logger.error(f"启动同步第三方表情库异常: {e}", exc_info=True)

        if self.backend_mode == "local" and self.check_resources_on_startup:
            try:
                await self.api_client.check_resources()
            except Exception as e:
                logger.warning(f"本地内置表情包资源检查失败: {e}")

        await self.meme_manager.refresh_memes(self.api_client)

    async def _save_plugin_config(self) -> None:
        """兼容新旧版 AstrBot 的插件配置持久化辅助方法。"""
        save_async = getattr(self.config, "save_config_async", None)
        if callable(save_async):
            await save_async()
            return
        save_sync = getattr(self.config, "save_config", None)
        if callable(save_sync):
            await asyncio.to_thread(save_sync)

    async def terminate(self):
        """插件卸载/停用/重载时调用，用于释放资源"""
        tasks = [t for t in self._background_tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
        self.active_sessions.clear()
        self.recall_message_ids.clear()
        self.processing_events.clear()

        await self.api_client.close()
        await self.pack_manager.close()
        await self.recorder.close()
        logger.info("MemeMakerApiPlugin 成功终止，所有连接已关闭。")

    # ------------------------------------------------------------------ 工具方法

    def _create_background_task(self, coro) -> asyncio.Task:
        """创建并登记后台任务；任务结束后自动从登记表移除。"""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _migrate_legacy_data(self, data_dir: Path) -> None:
        """把旧目录 data/plugin_data/meme_maker_api 里的数据库搬到新目录（仅在新目录尚无数据库时执行）。"""
        try:
            legacy_db = data_dir.parent / LEGACY_DATA_DIR_NAME / DB_FILE_NAME
            if self.db_path.exists() or not legacy_db.exists():
                return
            shutil.move(str(legacy_db), str(self.db_path))
            logger.info(f"已将旧版数据库迁移到新目录: {legacy_db} -> {self.db_path}")
        except Exception as e:
            logger.warning(f"迁移旧版数据库失败（将从空数据库开始）: {e}")

    async def _prefetch_images(self, event: AstrMessageEvent) -> None:
        """在消息管道内把图片字节提取好并挂到事件 extra 上。

        AstrBot 4.26.0 起会把入站图片下载到 data/temp 并把 Image.url 改写成本地路径；
        4.26.0～4.28.0 还会在事件结束时删除这些临时文件。本插件的表情制作跑在后台任务里，
        等它去读图时文件可能已经没了，所以必须趁 handler 还在管道内时先把字节读出来。
        """
        if event.get_extra(PREFETCHED_IMAGES_EXTRA_KEY) is not None:
            return
        try:
            images = await self._get_images_from_message(event)
        except Exception as e:
            logger.warning(f"预取消息图片失败: {e}", exc_info=True)
            images = []
        event.set_extra(PREFETCHED_IMAGES_EXTRA_KEY, images)

    # ------------------------------------------------------------------ 消息入口

    @filter.event_message_type(EventMessageType.ALL, priority=100)
    async def universal_handler(self, event: AstrMessageEvent):
        # AstrBot >= 4.30.0：定时任务、后台工具结果、子代理结果也会作为 AgentWakeupEvent 进入流水线，
        # 只处理真实用户消息，避免劫持程序触发回合或误触发交互会话。
        if getattr(event, "event_kind", "message") != "message":
            return
        # 排除按钮回调（>= 4.29.4）与视图交互回调（>= 4.30.0）
        is_button_fn = getattr(event, "is_button_interaction", None)
        if callable(is_button_fn) and is_button_fn():
            return
        get_ui_fn = getattr(event, "get_ui_interaction", None)
        if callable(get_ui_fn) and get_ui_fn() is not None:
            return

        sender_id = str(event.get_sender_id() or "")
        self_id = str(event.get_self_id() or "")
        if sender_id and sender_id == self_id:
            return

        session_id = UserInGroupSessionFilter().filter(event)
        if session_id in self.active_sessions:
            session_future = self.active_sessions[session_id].get("future")
            if session_future and not session_future.done():
                # 会话续接消息：先在管道内把图片读出来，再交给后台工人
                await self._prefetch_images(event)
                session_future.set_result(event)
                event.stop_event()
                return

        event_key = None
        try:
            msg_id = getattr(event.message_obj, "message_id", None) or str(id(event))
            platform_key = str(event.get_platform_id() or event.get_platform_name() or "")
            event_key = (platform_key, str(event.get_session_id()), str(msg_id))
            if event_key in self.processing_events: return
            self.processing_events.add(event_key)
        except Exception: return

        try:
            message_text = extract_plain_text(event)
            if not message_text.startswith(self.prefix): return

            cleaned_text = message_text[len(self.prefix):].strip()
            if not cleaned_text: return

            if "表情统计" in cleaned_text:
                async for r in self.handle_meme_stats(event, cleaned_text): yield r
                return

            for cmd in self._sorted_cmds:
                if cmd == "表情统计": continue
                if cleaned_text.startswith(cmd):
                    arg_text = cleaned_text[len(cmd):].strip()
                    handler_or_op = self.cmd_map[cmd]

                    if isinstance(handler_or_op, str):
                        # 图片工具，是生成器，在管道内同步执行（读图不受临时文件清理影响）
                        async for r in self.handle_image_tool(event, handler_or_op, arg_text): yield r
                    elif inspect.isasyncgenfunction(handler_or_op):
                        # 生成器型处理器（如 handle_meme_search），逐条 yield 结果
                        async for r in handler_or_op(event, arg_text):
                            yield r
                    else:
                        # 协程型处理器（如 handle_random_meme）跑后台任务：先预取图片，再派发
                        await self._prefetch_images(event)
                        self._create_background_task(handler_or_op(event, arg_text))
                        event.stop_event()
                    return

            # 快捷指令匹配：先全局尝试整行 fullmatch，再尝试最长前缀 match；
            # 先做正则匹配再查禁用表，避免每条消息遍历所有快捷指令都触发数据库查询。
            group_id = event.get_group_id()
            for sc_data in self.meme_manager.shortcuts:
                if match := sc_data["pattern"].fullmatch(cleaned_text):
                    if await self.recorder.is_meme_disabled(sc_data["meme"].key, group_id):
                        continue
                    await self._prefetch_images(event)
                    self._create_background_task(self.handle_shortcut(event, sc_data["meme"], sc_data["shortcut"], match, ""))
                    event.stop_event()
                    return

            best_prefix_sc = None
            best_prefix_match = None
            for sc_data in self.meme_manager.shortcuts:
                if match := sc_data["pattern"].match(cleaned_text):
                    if match.end() <= 0:
                        continue
                    if best_prefix_match is not None and match.end() <= best_prefix_match.end():
                        continue
                    if await self.recorder.is_meme_disabled(sc_data["meme"].key, group_id):
                        continue
                    best_prefix_sc = sc_data
                    best_prefix_match = match

            if best_prefix_sc is not None and best_prefix_match is not None:
                trailing_text = cleaned_text[best_prefix_match.end():].strip()
                await self._prefetch_images(event)
                self._create_background_task(
                    self.handle_shortcut(event, best_prefix_sc["meme"], best_prefix_sc["shortcut"], best_prefix_match, trailing_text)
                )
                event.stop_event()
                return

            if keyword := self.meme_manager.find_keyword_in_text(cleaned_text, self.fuzzy_match):
                if meme_info := self.meme_manager.find_meme_by_keyword(keyword):
                    if not await self.recorder.is_meme_disabled(meme_info.key, group_id):
                        arg_text = cleaned_text[len(keyword):].strip()
                        await self._prefetch_images(event)
                        self._create_background_task(self.meme_generate_handler(event, meme_info, arg_text))
                        event.stop_event()

        finally:
            # 在 finally 块中，先检查 event_key 是否已被成功赋值
            if event_key:
                self.processing_events.discard(event_key)
