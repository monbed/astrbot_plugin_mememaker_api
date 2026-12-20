import asyncio

from astrbot.api.event import AstrMessageEvent

from ..core.permission import perm_required
from ..core.utils import get_ats
from ..external_packs import parse_github_repo

_PACK_DISABLED = "请在远程 API 服务端管理表情库。"
_RESTART_NOTE = "请重启 AstrBot 以加载变更。"


def _repo_key(value: str) -> str:
    """GitHub 仓库名不区分大小写，短名称与完整地址视为同一项。"""
    return "/".join(parse_github_repo(value)).casefold()


def _configured_key(value: str) -> str | None:
    try:
        return _repo_key(value)
    except ValueError:
        return None


class ManagementHandlers:
    """表情管理指令，事件终止和错误回执统一由权限装饰器负责。"""

    @perm_required()
    async def handle_group_admin_manager(self, event: AstrMessageEvent, arg_text: str):
        """添加、删除或查看指定群的插件管理员，允许使用平台 OpenID。"""
        args = arg_text.split()
        mentions = get_ats(event)
        usage = f"用法：{self.prefix}群管理员 添加/删除 <@用户或用户ID> [群ID] 或 {self.prefix}群管理员 查看 [群ID]"
        if not args or args[0] not in ("添加", "删除", "查看") or len(mentions) > 1:
            yield event.plain_result(usage)
            return
        action, *targets = args
        if action == "查看":
            if mentions:
                yield event.plain_result(usage)
                return
        elif mentions:
            user = mentions[0]
        elif targets:
            user = targets.pop(0)
        else:
            yield event.plain_result(usage)
            return
        if len(targets) > 1:
            yield event.plain_result(usage)
            return
        group = targets[0] if targets else event.get_group_id()
        if not group:
            yield event.plain_result("请指定群 ID 或在群内使用此指令。")
            return
        if action == "查看":
            admins = await self.recorder.list_group_admins(group)
            text = (
                f"群 {group} 的插件管理员：\n" + "\n".join(admins)
                if admins
                else f"群 {group} 尚无插件管理员。"
            )
        elif action == "添加":
            changed = await self.recorder.add_group_admin(group, user)
            text = f"群 {group}：用户 {user} {'已添加为' if changed else '已是'}插件管理员。"
        else:
            changed = await self.recorder.remove_group_admin(group, user)
            text = f"群 {group}：用户 {user} {'已移出插件管理员列表' if changed else '不是插件管理员'}。"
        yield event.plain_result(text)

    @perm_required()
    async def handle_refresh_memes(self, event: AstrMessageEvent, _: str = ""):
        """重新加载表情与快捷指令。"""
        yield event.plain_result("正在刷新表情包列表...")
        success, count, shortcuts = await self.meme_manager.refresh_memes(
            self.api_client
        )
        text = (
            f"已加载 {count} 个表情和 {shortcuts} 个快捷指令。"
            if success
            else "刷新失败，请查看后台日志。"
        )
        yield event.plain_result(text)

    async def _set_enabled(
        self, event, keyword: str, *, enabled: bool, global_scope: bool = False
    ):
        """群指令缺少群号时绝不能退化成全局操作。"""
        group = None if global_scope else event.get_group_id()
        if not global_scope and not group:
            return event.plain_result("此指令只能在群内使用。")
        if not keyword:
            return event.plain_result("请输入表情关键词。")
        meme = self.meme_manager.find_meme_by_keyword(keyword)
        # 表情库移除或加载失败后，仍允许按管理列表中的原始 key 解除已有禁用。
        if not meme and not (
            enabled and await self.recorder.is_meme_disabled(keyword, group)
        ):
            return event.plain_result(f"找不到表情“{keyword}”。")
        key = meme.key if meme else keyword
        await self.recorder.set_enabled(key, enabled=enabled, group_id=group)
        scope = "全局默认" if global_scope else "本群"
        return event.plain_result(
            f"✅ {scope}已{'启用' if enabled else '禁用'}表情“{key}”。"
        )

    @perm_required("group_memes")
    async def handle_disable_meme(self, event: AstrMessageEvent, keyword: str):
        """在本群禁用表情。"""
        yield await self._set_enabled(event, keyword, enabled=False)

    @perm_required("group_memes")
    async def handle_enable_meme(self, event: AstrMessageEvent, keyword: str):
        """在本群启用表情。"""
        yield await self._set_enabled(event, keyword, enabled=True)

    @perm_required()
    async def handle_global_disable_meme(self, event: AstrMessageEvent, keyword: str):
        """设为默认禁用，允许按群放行。"""
        yield await self._set_enabled(event, keyword, enabled=False, global_scope=True)

    @perm_required()
    async def handle_global_enable_meme(self, event: AstrMessageEvent, keyword: str):
        """恢复默认启用，不取消各群主动禁用的规则。"""
        yield await self._set_enabled(event, keyword, enabled=True, global_scope=True)

    @perm_required()
    async def handle_manager_list(self, event: AstrMessageEvent, _: str = ""):
        """查看本群和全局的启停规则。"""
        if not (group := event.get_group_id()):
            yield event.plain_result("请在群内使用此指令。")
            return
        rules = await self.recorder.get_manager_list(group)
        lines = []
        for key, scope, mode in rules:
            if scope == "global":
                label = "全局默认禁用" if mode == "white" else "全局默认启用"
            else:
                label = "本群启用" if mode == "white" else "本群禁用"
            lines.append(f"• {key} ({label})")
        yield event.plain_result(
            "\n".join(lines) or "当前没有任何全局或本群表情管理规则。"
        )

    async def _save_repos(self, repos: list[str]):
        """持锁调用。先保存副本，失败恢复原配置，成功后再发布运行时列表。"""
        if repos == self.external_repos:
            return
        key = "external_packs"
        previous = self.config.get(key)
        if previous is not None and not isinstance(previous, dict):
            raise ValueError("第三方表情包配置格式无效")
        existed = key in self.config
        updated = {**(previous or {}), "repos": list(repos)}
        self.config[key] = updated
        try:
            await self._save_plugin_config()
        except BaseException:
            if self.config.get(key) is updated:
                if existed:
                    self.config[key] = previous
                else:
                    self.config.pop(key, None)
            raise
        self.external_repos = repos

    def _pack_problem(self) -> str | None:
        if not self.pack_management_enabled:
            return _PACK_DISABLED
        if not isinstance(self.external_repos, list):
            return "仓库配置必须为列表，请先在 WebUI 中修正。"
        return None

    @perm_required("handle_pack_manager")
    async def handle_pack_list(self, event: AstrMessageEvent, _: str = ""):
        """列出托管目录、编译器版本、已配置及未配置的库。"""
        if problem := self._pack_problem():
            yield event.plain_result(problem)
            return
        manager = self.pack_manager
        async with self.pack_lock:
            state = await asyncio.to_thread(manager.load_state)
            rustc = await manager.get_host_rustc()
            repos = list(self.external_repos)
        host = manager.host
        lines = [
            f"本地已加载 {len(self.meme_manager.meme_infos)} 个表情",
            f"宿主机：{host.os_name}/{host.arch} ({host.lib_ext})，本体 rustc：{rustc or '未知'}",
            f"数据目录：{self.meme_home}",
        ]
        keys = dict.fromkeys(_configured_key(raw) for raw in repos)
        if None in keys:
            del keys[None]
            lines.append("存在无效的仓库地址，请在 WebUI 检查配置。")
        for key in dict.fromkeys([*keys, *state]):
            info = state.get(key)
            if not info:
                lines.append(f"• {key}：待下载（可发送 {self.prefix}更新表情库）")
                continue
            version = info.get("version") or "未知版本"
            library = info.get("library_file") or "未安装动态库"
            rustc = info.get("rustc_version") or "未知"
            extra = "（未在配置中）" if key not in keys else ""
            lines.append(f"• {key}{extra}：{version} | {library} | rustc {rustc}")
        if not repos and not state:
            lines.append(f"尚未配置表情库，请发送 {self.prefix}添加表情库 <仓库地址>。")
        yield event.plain_result("\n".join(lines))

    @perm_required("handle_pack_manager")
    async def handle_pack_add(self, event: AstrMessageEvent, arg_text: str):
        """保存仓库并同步，首次下载失败时可用更新指令重试。"""
        if problem := self._pack_problem():
            yield event.plain_result(problem)
            return
        if not (key := _configured_key(arg_text.strip())):
            yield event.plain_result(
                f"用法：{self.prefix}添加表情库 <GitHub 仓库地址或 owner/repo>"
            )
            return
        url = f"https://github.com/{key}"
        yield event.plain_result(f"正在同步 {key} 的动态库与素材，请稍候...")
        async with self.pack_lock:
            if not any(_configured_key(raw) == key for raw in self.external_repos):
                await self._save_repos([*self.external_repos, url])
            result = await self.pack_manager.sync_repo(url)
        lines = [f"{key} 已在配置中：{result.message}"]
        if result.status in ("installed", "updated", "pending_restart"):
            lines.append(_RESTART_NOTE)
        yield event.plain_result("\n".join(lines))

    @perm_required("handle_pack_manager")
    async def handle_pack_update(self, event: AstrMessageEvent, _: str = ""):
        """手动检查所有已配置的表情库。"""
        if problem := self._pack_problem():
            yield event.plain_result(problem)
            return
        if not self.external_repos:
            yield event.plain_result(
                f"尚未配置表情库，请发送 {self.prefix}添加表情库 <仓库地址>。"
            )
            return
        yield event.plain_result("正在检测并更新第三方表情库，请稍候...")
        async with self.pack_lock:
            results = await self.pack_manager.sync_all(
                self.external_repos, check_updates=True
            )
        lines = [f"{item.repo_key}：{item.message}" for item in results]
        if any(
            item.status in ("installed", "updated", "pending_restart")
            for item in results
        ):
            lines.append(_RESTART_NOTE)
        yield event.plain_result("\n".join(lines) or "没有可更新的表情库。")

    @perm_required("handle_pack_manager")
    async def handle_pack_remove(self, event: AstrMessageEvent, arg_text: str):
        """先移除自动同步配置，再清理托管文件；允许重试清理未配置的库。"""
        if problem := self._pack_problem():
            yield event.plain_result(problem)
            return
        if not (key := _configured_key(arg_text.strip())):
            yield event.plain_result(
                f"用法：{self.prefix}删除表情库 <GitHub 仓库地址或 owner/repo>"
            )
            return
        async with self.pack_lock:
            remaining = [
                raw for raw in self.external_repos if _configured_key(raw) != key
            ]
            changed = remaining != self.external_repos
            await self._save_repos(remaining)
            removed, message = await asyncio.to_thread(
                self.pack_manager.remove_pack, key
            )
        if removed:
            message += "\n" + _RESTART_NOTE
        elif changed:
            message = f"已从配置中移除 {key}。{message}"
        yield event.plain_result(message)
