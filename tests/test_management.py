"""管理命令的鉴权、启停规则和配置落盘；不连接真实平台或仓库。"""

import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from support import components, load_plugin_module, plugin_config

recorder = load_plugin_module("recorder")
permission = load_plugin_module("core.permission")
management = load_plugin_module("handlers.management")


def event(uid="root", group="g", *, admin=False, mentions=()):
    return NS(
        get_sender_id=lambda: uid,
        get_group_id=lambda: group,
        get_self_id=lambda: "bot",
        get_platform_name=lambda: "qq_official",
        get_group=AsyncMock(return_value=None),
        get_messages=lambda: [components.At(qq=target) for target in mentions],
        is_admin=lambda: admin,
        plain_result=str,
        stop_event=Mock(),
    )


class ManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = recorder.StatsRecorder(":memory:")
        self.addAsyncCleanup(self.db.close)
        self.plugin = management.ManagementHandlers()
        self.plugin.prefix = "/"
        self.plugin.recorder = self.db
        self.plugin.permission_manager = permission.PermissionManager(
            ["root"], plugin_config()["perms"], self.db
        )
        self.plugin.meme_manager = NS(find_meme_by_keyword={"猫": NS(key="cat")}.get)

    async def run_command(self, handler, message, args=""):
        replies = [reply async for reply in handler(message, args)]
        message.stop_event.assert_called_once()
        return replies[-1]

    async def test_superuser_only_and_invalid_permission_values(self):
        restricted = (
            "handle_pack_manager",
            "handle_global_disable_meme",
            "handle_group_admin_manager",
            "unknown",
        )
        config = dict.fromkeys(restricted, "管理员")
        config["group_memes"] = "成员"
        manager = permission.PermissionManager([123], config, self.db)
        owner = event("owner")
        owner.get_group.return_value = NS(group_owner="owner")
        for key in config:
            self.assertIsNotNone(await manager.perm_block(owner, key))
            self.assertIsNone(await manager.perm_block(event("123", None), key))
            self.assertIsNone(
                await manager.perm_block(event("other", None, admin=True), key)
            )
            self.assertIsNotNone(await manager.perm_block(event("", admin=True), key))
        owner.get_group.assert_not_awaited()
        for perms in ({}, {"group_memes": ["管理员"]}, None):
            manager = permission.PermissionManager([], perms, self.db)
            self.assertIsNotNone(await manager.perm_block(owner, "group_memes"))
        owner.get_group.assert_not_awaited()
        self.assertIsNotNone(
            await self.plugin.permission_manager.perm_block(event("123"), "unknown")
        )
        self.assertIn(
            "超管",
            await self.run_command(self.plugin.handle_pack_add, owner, "owner/repo"),
        )

    async def test_native_roles_and_manual_grants_are_scoped(self):
        manager = permission.PermissionManager(
            [], plugin_config(perms={"handle_refresh_memes": "群主"})["perms"], self.db
        )
        user = event("42", "100")
        user.get_platform_name = lambda: "aiocqhttp"
        lookup = AsyncMock(return_value={"role": "admin"})
        user.bot = NS(get_group_member_info=lookup)
        self.assertIsNone(await manager.perm_block(user, "group_memes"))
        lookup.assert_awaited_once_with(group_id=100, user_id=42, no_cache=True)
        self.assertIsNotNone(await manager.perm_block(user, "handle_refresh_memes"))
        owner = event("42")
        owner.get_group.return_value = NS(group_owner=42)
        self.assertIsNone(await manager.perm_block(owner, "handle_refresh_memes"))
        owner.get_group.return_value = NS(group_admins=[42])
        self.assertIsNone(await manager.perm_block(owner, "group_memes"))
        await self.db.add_group_admin("100", "42")
        lookup.side_effect = OSError("offline")
        with self.assertLogs(permission.logger, "WARNING"):
            self.assertIsNone(await manager.perm_block(user, "group_memes"))
            self.assertIsNotNone(await manager.perm_block(user, "handle_refresh_memes"))
        for group in ("other", None):
            self.assertIsNotNone(
                await manager.perm_block(event("42", group), "group_memes")
            )

    async def test_admin_mentions_and_explicit_openids(self):
        command = self.plugin.handle_group_admin_manager
        await self.run_command(
            command, event(mentions=("bot", "member_id")), "添加 group_id"
        )
        self.assertEqual(await self.db.list_group_admins("group_id"), ["member_id"])
        self.assertIn(
            "已是", await self.run_command(command, event(), "添加 member_id group_id")
        )
        self.assertIn(
            "member_id",
            await self.run_command(command, event(group=None), "查看 group_id"),
        )
        self.assertIn(
            "用法", await self.run_command(command, event(mentions=("a", "b")), "添加")
        )
        await self.run_command(command, event(), "删除 member_id group_id")
        self.assertEqual(await self.db.list_group_admins("group_id"), [])

    async def test_group_actions_share_one_permission(self):
        self.plugin.permission_manager = permission.PermissionManager(
            [], plugin_config(perms={"group_memes": "群主"})["perms"], self.db
        )
        admin = event("admin")
        admin.get_group.return_value = NS(group_admins=["admin"])
        for handler in (
            self.plugin.handle_enable_meme,
            self.plugin.handle_disable_meme,
        ):
            admin.stop_event.reset_mock()
            self.assertIn("权限不足", await self.run_command(handler, admin, "猫"))

    async def test_group_overrides_and_global_resets(self):
        p = self.plugin
        await self.run_command(p.handle_disable_meme, event(group=None), "猫")
        await self.run_command(p.handle_disable_meme, event("member"), "猫")
        self.assertFalse(await self.db.is_meme_disabled("cat", "g"))
        await self.run_command(p.handle_disable_meme, event(group="other"), "猫")
        await self.run_command(p.handle_global_disable_meme, event(), "猫")
        await self.run_command(p.handle_enable_meme, event(), "猫")
        self.assertTrue(await self.db.is_meme_disabled("cat", None))
        self.assertFalse(await self.db.is_meme_disabled("cat", "g"))
        self.assertIn(
            "本群启用", await self.run_command(p.handle_manager_list, event())
        )
        await self.run_command(p.handle_global_enable_meme, event(), "猫")
        self.assertEqual(await self.db.get_manager_list("g"), [])
        self.assertTrue(await self.db.is_meme_disabled("cat", "other"))
        await self.run_command(p.handle_global_disable_meme, event(), "猫")
        self.assertTrue(await self.db.is_meme_disabled("cat", "g"))

    async def test_can_clear_old_rules_after_meme_removed(self):
        await self.db.set_enabled("old", enabled=False, group_id="g")
        await self.db.set_enabled("old", enabled=False, group_id=None)
        await self.run_command(self.plugin.handle_global_enable_meme, event(), "old")
        await self.run_command(self.plugin.handle_enable_meme, event(), "old")
        self.assertEqual(await self.db.get_manager_list("g"), [])
        self.assertIn(
            "找不到",
            await self.run_command(self.plugin.handle_enable_meme, event(), "missing"),
        )

    def configure_packs(self):
        p = self.plugin
        p.pack_management_enabled = True
        p.pack_lock = asyncio.Lock()
        p.external_repos = ["Org/Existing"]
        p.config = plugin_config(
            external_packs={
                "repos": p.external_repos.copy(),
                "auto_check_update_on_startup": False,
            }
        )
        p._save_plugin_config = AsyncMock()
        p.pack_manager = NS(
            sync_repo=AsyncMock(return_value=NS(status="installed", message="ok")),
            remove_pack=Mock(return_value=(True, "removed")),
        )
        return p

    async def test_repo_deduplication_and_persistence(self):
        p = self.configure_packs()
        initial = p.config["external_packs"].copy()
        await self.run_command(
            p.handle_pack_add, event(), "https://github.com/org/existing"
        )
        p._save_plugin_config.assert_not_awaited()
        await self.run_command(p.handle_pack_add, event(), "Org/New")
        self.assertEqual(
            p.external_repos, ["Org/Existing", "https://github.com/org/new"]
        )
        await self.run_command(p.handle_pack_remove, event(), "ORG/EXISTING")
        self.assertEqual(p.external_repos, ["https://github.com/org/new"])
        self.assertEqual(
            p.config["external_packs"],
            {**initial, "repos": p.external_repos},
        )
        self.assertEqual(p._save_plugin_config.await_count, 2)
        p.pack_manager.remove_pack.assert_called_once_with("org/existing")

    async def test_failed_save_restores_settings_without_pack_io(self):
        p = self.configure_packs()
        original = p.config["external_packs"]
        p._save_plugin_config.side_effect = OSError("offline")
        with self.assertLogs(permission.logger, "ERROR"):
            for command, arg in (
                (p.handle_pack_add, "org/new"),
                (p.handle_pack_remove, "org/existing"),
            ):
                self.assertIn("失败", await self.run_command(command, event(), arg))
                self.assertIs(p.config["external_packs"], original)
                self.assertEqual(p.external_repos, ["Org/Existing"])
        p.pack_manager.sync_repo.assert_not_awaited()
        p.pack_manager.remove_pack.assert_not_called()

    async def test_cancelled_save_restores_absent_key_and_releases_lock(self):
        p = self.configure_packs()
        p.config = {}
        p.external_repos = []
        p._save_plugin_config.side_effect = asyncio.CancelledError
        message = event()
        with self.assertRaises(asyncio.CancelledError):
            await self.run_command(p.handle_pack_add, message, "org/new")
        message.stop_event.assert_called_once()
        self.assertEqual(p.config, {})
        self.assertEqual(p.external_repos, [])
        self.assertFalse(p.pack_lock.locked())
        p.pack_manager.sync_repo.assert_not_awaited()
