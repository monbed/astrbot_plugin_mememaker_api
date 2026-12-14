from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..core.permission import perm_required
from ..core.utils import get_ats
from ..external_packs import parse_github_repo

class ManagementHandlers:
    """一个 Mixin 类，包含所有管理相关的指令处理器。"""

    @perm_required()
    async def handle_group_admin_manager(self, event: AstrMessageEvent, arg_text: str):
        try:
            args = arg_text.split()
            if not args or args[0] not in ["添加", "删除", "查看"]:
                yield event.plain_result(
                    f"用法: {self.prefix}群管理员 [添加/删除/查看] [@某人或用户ID] [群ID(可选)]"
                )
                return

            sub_command = args[0]

            if sub_command == "查看":
                target_group_id = args[1] if len(args) > 1 else event.get_group_id()
                if not target_group_id:
                    yield event.plain_result("请指定群ID或在群内使用此指令。")
                    return
                admins = await self.recorder.list_group_admins(target_group_id)
                if not admins:
                    yield event.plain_result(f"群 {target_group_id} 尚无自定义插件管理员。")
                else:
                    yield event.plain_result(f"群 {target_group_id} 的插件管理员有：\n" + "\n".join(admins))
                return

            # 通过 get_ats 提取目标用户（自动忽略 QQ 官方平台的唤醒 @机器人 与占位 ID），
            # 同时允许非纯数字的用户 ID / 群 ID（如 QQ 官方的 member_openid / group_openid）。
            ats = get_ats(event)
            extra_args = args[1:]
            if ats:
                target_user_id = ats[0]
                remaining_args = [a for a in extra_args if a != target_user_id]
            elif extra_args:
                target_user_id = extra_args[0]
                remaining_args = extra_args[1:]
            else:
                target_user_id = None
                remaining_args = []

            if not target_user_id:
                yield event.plain_result("请 @要操作的用户 或提供其用户 ID（QQ号 / OpenID）。")
                return

            target_group_id = remaining_args[0] if remaining_args else event.get_group_id()
            if not target_group_id:
                yield event.plain_result("请在群内使用此指令，或在最后提供群 ID。")
                return

            if sub_command == "添加":
                await self.recorder.add_group_admin(target_group_id, target_user_id)
                yield event.plain_result(f"✅ 已将用户 {target_user_id} 添加为群 {target_group_id} 的插件管理员。")
            elif sub_command == "删除":
                await self.recorder.remove_group_admin(target_group_id, target_user_id)
                yield event.plain_result(f"✅ 已移除用户 {target_user_id} 在群 {target_group_id} 的插件管理员身份。")

        except Exception as e:
            logger.error(f"管理插件管理员时出错: {e}", exc_info=True)
            yield event.plain_result("操作失败，请检查后台日志。")
        finally:
            event.stop_event()

    @perm_required()
    async def handle_refresh_memes(self, event: AstrMessageEvent, _=None):
        try:
            yield event.plain_result("正在强制刷新表情包列表...")
            success, meme_count, shortcut_count = await self.meme_manager.refresh_memes(self.api_client)
            if success:
                yield event.plain_result(f"表情包列表刷新成功！共加载 {meme_count} 个表情和 {shortcut_count} 个快捷指令。")
            else:
                yield event.plain_result("刷新失败，请查看后台日志。")
        finally:
            event.stop_event()

    @perm_required()
    async def handle_disable_meme(self, event: AstrMessageEvent, keyword: str):
        try:
            if not (group_id := event.get_group_id()):
                yield event.plain_result(
                    f"❌ 此指令不能在私聊中使用，请使用 `{self.prefix}全局禁用表情`。"
                )
                return
            if not keyword: yield event.plain_result("请输入要禁用的表情关键词。"); return
            if not (meme_info := self.meme_manager.find_meme_by_keyword(keyword)):
                yield event.plain_result(f"找不到表情“{keyword}”。"); return

            await self.recorder.set_meme_mode(meme_info.key, 'group', group_id, 'black')
            yield event.plain_result(f"✅ 已在当前群禁用表情“{meme_info.key}”。")
        except Exception as e: logger.error(f"分群禁用失败: {e}", exc_info=True); yield event.plain_result("操作失败...")
        finally: event.stop_event()

    @perm_required()
    async def handle_enable_meme(self, event: AstrMessageEvent, keyword: str):
        try:
            if not (group_id := event.get_group_id()):
                yield event.plain_result("❌ 此指令不能在私聊中使用。"); return
            if not keyword: yield event.plain_result("请输入要启用的表情关键词。"); return

            meme_info = self.meme_manager.find_meme_by_keyword(keyword)
            key_to_enable = meme_info.key if meme_info else keyword

            is_white_mode = await self.recorder.is_meme_whitelisted(key_to_enable)
            if is_white_mode:
                await self.recorder.set_meme_mode(key_to_enable, 'group', group_id, 'white')
            else:
                await self.recorder.remove_meme_rule(key_to_enable, 'group', group_id)

            yield event.plain_result(f"✅ 已在当前群启用/解除限制表情“{key_to_enable}”。")
        except Exception as e: logger.error(f"分群启用失败: {e}", exc_info=True); yield event.plain_result("操作失败...")
        finally: event.stop_event()

    @perm_required()
    async def handle_manager_list(self, event: AstrMessageEvent, _=None):
        try:
            if not (group_id := event.get_group_id()):
                yield event.plain_result("请在群内使用此指令。"); return

            rules = await self.recorder.get_manager_list(group_id)
            if not rules: yield event.plain_result("当前没有任何全局或本群表情管理规则。"); return

            rule_texts = [f"• {key} ({'全局' if scope == 'global' else '本群'} { '白名单(默认禁用)' if mode == 'white' else '黑名单(禁用)'})" for key, scope, mode in rules]
            yield event.plain_result("--- 表情管理规则 ---\n" + "\n".join(rule_texts))
        except Exception as e: logger.error(f"查看管理列表失败: {e}", exc_info=True); yield event.plain_result("操作失败...")
        finally: event.stop_event()

    @perm_required()
    async def handle_global_disable_meme(self, event: AstrMessageEvent, arg_text: str):
        try:
            if not arg_text: yield event.plain_result("请输入要设为白名单模式的表情关键词。"); return
            if not (meme_info := self.meme_manager.find_meme_by_keyword(arg_text)):
                yield event.plain_result(f"找不到表情“{arg_text}”。"); return

            await self.recorder.set_meme_mode(meme_info.key, 'global', '*', 'white')
            yield event.plain_result(f"✅ 已将表情“{meme_info.key}”设为全局白名单模式（默认禁用）。")
        except Exception as e: logger.error(f"全局禁用失败: {e}", exc_info=True); yield event.plain_result("操作失败...")
        finally: event.stop_event()

    @perm_required()
    async def handle_global_enable_meme(self, event: AstrMessageEvent, arg_text: str):
        try:
            if not arg_text: yield event.plain_result("请输入要恢复为黑名单模式的表情关键词。"); return
            meme_info = self.meme_manager.find_meme_by_keyword(arg_text)
            key_to_manage = meme_info.key if meme_info else arg_text
            await self.recorder.remove_meme_rule(key_to_manage, 'global', '*')
            yield event.plain_result(f"✅ 已将表情“{key_to_manage}”恢复为全局黑名单模式（默认启用）。")
        except Exception as e: logger.error(f"全局启用失败: {e}", exc_info=True); yield event.plain_result("操作失败...")
        finally: event.stop_event()

    @perm_required("handle_pack_manager")
    async def handle_pack_list(self, event: AstrMessageEvent, _=None):
        try:
            state = self.pack_manager.load_state()
            mode_label = "本地内置 (meme-generator Rust)" if self.backend_mode == "local" else "远程 HTTP API"
            host = self.pack_manager.host
            rustc_info = f" | 本体 rustc: {self.pack_manager.host_rustc}" if self.pack_manager.host_rustc else ""
            lines = [
                "--- 表情后端与第三方库状态 ---",
                f"运行模式：{mode_label}",
                f"宿主机环境：{host.os_name}/{host.arch} ({host.lib_ext}){rustc_info}",
                f"数据根目录：{self.meme_home}",
                f"已加载表情：{len(self.meme_manager.meme_infos)} 个",
            ]
            if not self.external_repos and not state:
                lines.append("\n尚未配置第三方表情包库。")
                lines.append(f"使用 `{self.prefix}添加表情库 <GitHub仓库地址>` 即可一键安装。")
            else:
                lines.append("\n【已配置的第三方表情库】")
                displayed = set()
                for raw in self.external_repos:
                    try:
                        owner, repo = parse_github_repo(raw)
                        key = f"{owner}/{repo}"
                    except ValueError:
                        key = raw
                    displayed.add(key)
                    info = state.get(key)
                    if info:
                        lib_file = info.get("library_file") or "未安装动态库"
                        ver = info.get("version") or "未知版本"
                        lib_rustc = info.get("rustc_version") or ""
                        rustc_tag = f" (rustc {lib_rustc})" if lib_rustc else ""
                        lines.append(f"• {key} | 版本: {ver} | 动态库: {lib_file}{rustc_tag}")
                    else:
                        lines.append(f"• {key} | 状态: 待下载（可发送 {self.prefix}更新表情库）")
                for key, info in state.items():
                    if key not in displayed:
                        lines.append(f"• {key} (已安装但未在配置列表中) | {info.get('library_file', '')}")
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            logger.error(f"查看表情库列表失败: {e}", exc_info=True)
            yield event.plain_result("查看表情库列表失败，请检查后台日志。")
        finally:
            event.stop_event()

    @perm_required("handle_pack_manager")
    async def handle_pack_add(self, event: AstrMessageEvent, arg_text: str):
        try:
            raw_repo = (arg_text or "").strip().split()[0] if (arg_text or "").strip() else ""
            if not raw_repo:
                yield event.plain_result(
                    f"用法: {self.prefix}添加表情库 <GitHub仓库地址或 owner/repo>\n"
                    f"示例: {self.prefix}添加表情库 anyliew/jj-emoji"
                )
                return
            try:
                owner, repo = parse_github_repo(raw_repo)
            except ValueError as e:
                yield event.plain_result(f"❌ {e}")
                return

            canonical_url = f"https://github.com/{owner}/{repo}"
            repo_key = f"{owner}/{repo}"

            # 自动写入插件配置列表（去重）
            packs_cfg = self.config.get("external_packs")
            if not isinstance(packs_cfg, dict):
                packs_cfg = {}
                self.config["external_packs"] = packs_cfg
            repos_list = list(packs_cfg.get("repos") or [])
            existing_keys = set()
            for item in repos_list:
                try:
                    o, r = parse_github_repo(str(item))
                    existing_keys.add(f"{o}/{r}")
                except ValueError:
                    pass
            added_to_config = False
            if repo_key not in existing_keys:
                repos_list.append(canonical_url)
                packs_cfg["repos"] = repos_list
                self.external_repos = [str(x).strip() for x in repos_list if str(x or "").strip()]
                await self._save_plugin_config()
                added_to_config = True

            yield event.plain_result(
                f"正在为 {repo_key} 下载适配当前系统（{self.pack_manager.host.os_name}/{self.pack_manager.host.arch}）的动态库与表情素材，请稍候..."
            )
            res = await self.pack_manager.sync_repo(canonical_url, force=True, check_updates=True)

            prefix_note = "已自动加入插件配置；" if added_to_config else ""
            if res.status in ("installed", "updated", "up_to_date"):
                if self.backend_mode == "local" and not getattr(self.api_client, "is_loaded", False):
                    ok, mc, sc = await self.meme_manager.refresh_memes(self.api_client)
                    tail = (
                        f"\n已立即加载，当前共 {mc} 个表情、{sc} 个快捷指令。"
                        if ok
                        else "\n请稍后重启 AstrBot 以完成加载。"
                    )
                elif self.backend_mode == "local":
                    tail = "\n⚠️ 本地 Rust 动态库仅在进程启动时加载一次，请重启 AstrBot 后即可使用新表情。"
                else:
                    tail = f"\nℹ️ 远程 API 模式下，请重启 meme-generator-rs 服务后发送 `{self.prefix}刷新表情` 生效。"
                yield event.plain_result(f"✅ {repo_key}：{prefix_note}{res.message}{tail}")
            elif res.status == "pending_restart":
                yield event.plain_result(f"✅ {repo_key}：{prefix_note}{res.message}")
            else:
                yield event.plain_result(f"⚠️ {repo_key}：{prefix_note}{res.message}")
        except Exception as e:
            logger.error(f"添加第三方表情库失败: {e}", exc_info=True)
            yield event.plain_result("添加表情库失败，请检查后台日志。")
        finally:
            event.stop_event()

    @perm_required("handle_pack_manager")
    async def handle_pack_update(self, event: AstrMessageEvent, _=None):
        try:
            if not self.external_repos:
                yield event.plain_result(
                    f"当前未配置任何第三方表情包库，可先发送 `{self.prefix}添加表情库 <仓库地址>` 或在 WebUI 中配置。"
                )
                return
            yield event.plain_result(f"正在检测并更新 {len(self.external_repos)} 个第三方表情库，请稍候...")
            results = await self.pack_manager.sync_all(self.external_repos, check_updates=True)
            status_icon = {
                "installed": "✅",
                "updated": "🆕",
                "up_to_date": "✔️",
                "pending_restart": "⏳",
                "partial": "⚠️",
                "failed": "❌",
            }
            lines = ["--- 第三方表情库更新结果 ---"]
            need_restart = False
            for item in results:
                lines.append(f"{status_icon.get(item.status, '•')} {item.repo_key}: {item.message}")
                if item.status in ("installed", "updated", "pending_restart"):
                    need_restart = True
            if need_restart:
                if self.backend_mode == "local" and getattr(self.api_client, "is_loaded", False):
                    lines.append("\n⚠️ 检测到动态库变动，请重启 AstrBot 以加载新版本表情。")
                elif self.backend_mode == "api":
                    lines.append(f"\nℹ️ 检测到动态库变动，请重启 meme-generator-rs 服务后发送 `{self.prefix}刷新表情`。")
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            logger.error(f"更新第三方表情库失败: {e}", exc_info=True)
            yield event.plain_result("更新表情库失败，请检查后台日志。")
        finally:
            event.stop_event()

    @perm_required("handle_pack_manager")
    async def handle_pack_remove(self, event: AstrMessageEvent, arg_text: str):
        try:
            target = (arg_text or "").strip().split()[0] if (arg_text or "").strip() else ""
            if not target:
                yield event.plain_result(f"用法: {self.prefix}删除表情库 <仓库地址或 owner/repo>")
                return
            try:
                owner, repo = parse_github_repo(target)
                target_key = f"{owner}/{repo}"
            except ValueError:
                target_key = target

            packs_cfg = self.config.get("external_packs")
            removed_from_cfg = False
            if isinstance(packs_cfg, dict) and isinstance(packs_cfg.get("repos"), list):
                new_repos = []
                for item in packs_cfg["repos"]:
                    item_str = str(item or "").strip()
                    try:
                        o, r = parse_github_repo(item_str)
                        item_key = f"{o}/{r}"
                    except ValueError:
                        item_key = item_str
                    if item_key == target_key:
                        removed_from_cfg = True
                    else:
                        new_repos.append(item)
                if removed_from_cfg:
                    packs_cfg["repos"] = new_repos
                    self.external_repos = [str(x).strip() for x in new_repos if str(x or "").strip()]
                    await self._save_plugin_config()

            ok, msg = self.pack_manager.remove_pack(target_key)
            if ok or removed_from_cfg:
                note = msg if ok else f"已从配置中移除 {target_key}"
                tail = "\n重启 AstrBot 后生效。" if self.backend_mode == "local" else "\n重启 meme-generator-rs 服务后生效。"
                yield event.plain_result(f"✅ {note}{tail}")
            else:
                yield event.plain_result(f"❌ {msg}")
        except Exception as e:
            logger.error(f"删除第三方表情库失败: {e}", exc_info=True)
            yield event.plain_result("删除表情库失败，请检查后台日志。")
        finally:
            event.stop_event()
