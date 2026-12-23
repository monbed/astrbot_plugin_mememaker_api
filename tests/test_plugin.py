"""穿过实际消息入口，使用内存数据库和可控的假后端。"""

import asyncio
import base64
import os
import re
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from support import SCHEMA, load_plugin_module, plugin_config
from support import components as comp

main = load_plugin_module("main")
models = load_plugin_module("models")
args = load_plugin_module("core.arguments")
settings = load_plugin_module("core.settings")
info = load_plugin_module("handlers.info")


class TextResult(str):
    def use_markdown(self, enabled):
        self.use_markdown_ = enabled
        return self


class ChainResult(list):
    def use_markdown(self, enabled):
        self.use_markdown_ = enabled
        return self


def event(text, *, sender="user", group="room", platform="bot", parts=()):
    extra = {}
    stop = Mock()
    return NS(
        event_kind="message",
        is_button_interaction=lambda: False,
        get_ui_interaction=lambda: None,
        is_stopped=lambda: stop.called,
        get_user_info=AsyncMock(return_value=None),
        get_messages=lambda: [*parts, comp.Plain(text)],
        get_sender_id=lambda: sender,
        get_sender_name=lambda: "昵称",
        get_platform_id=lambda: platform,
        get_platform_name=lambda: "qq_official",
        get_group_id=lambda: group,
        get_self_id=lambda: "self",
        message_obj=NS(),
        get_extra=extra.get,
        set_extra=extra.__setitem__,
        send=AsyncMock(),
        plain_result=TextResult,
        chain_result=ChainResult,
        stop_event=stop,
        is_admin=lambda: False,
    )


def meme(key, *, photos=0, texts=1, **kw):
    return models.MemeInfo(
        key=key,
        params={
            "min_images": photos,
            "max_images": photos,
            "min_texts": texts,
            "max_texts": texts,
        },
        date_created="2025-01-01",
        **kw,
    )


class Configuration(unittest.TestCase):
    def test_five_groups_without_hidden_options(self):
        defaults = settings.load_settings(plugin_config())
        self.assertEqual(
            {key: len(group) for key, group in defaults.items()},
            {
                "basic": 5,
                "interactive_settings": 4,
                "multi_image_options": 4,
                "external_packs": 6,
                "perms": 3,
            },
        )
        for key, group in SCHEMA.items():
            self.assertFalse(group.get("invisible"))
            self.assertEqual(
                defaults[key],
                {k: item["default"] for k, item in group["items"].items()},
            )
            for item in group["items"].values():
                self.assertFalse(item.get("invisible"))
        self.assertTrue(SCHEMA["external_packs"]["items"]["github_token"]["secret"])

    def test_api_url_is_the_only_backend_selector(self):
        self.assertEqual(
            settings.load_settings(plugin_config())["basic"]["api_url"], ""
        )
        for bad in (
            "host:80",
            "https://",
            "https://[::",
            "http://host:",
            "http://host:0",
            "http://host:65536",
            "http://host:bad",
            "https://user@host",
            "https://host/?q=x",
            "https://host/#",
            "https://two hosts",
        ):
            with self.subTest(address=bad), self.assertRaises(ValueError):
                settings.load_settings(plugin_config(basic={"api_url": bad}))
        cfg = plugin_config(basic={"api_url": " https://example.invalid/v2/ "})
        result = settings.load_settings(cfg)
        self.assertEqual(result["basic"]["api_url"], "https://example.invalid/v2/")
        self.assertEqual(cfg["basic"]["api_url"], " https://example.invalid/v2/ ")
        self.assertEqual(
            settings.load_settings(plugin_config(basic={"api_url": "   "}))["basic"][
                "api_url"
            ],
            "",
        )
        with self.assertRaises(TypeError):
            settings.load_settings(plugin_config(basic={"api_url": False}))

    def test_popularity_uses_relative_counts(self):
        popular = load_plugin_module("handlers.help")._popular_keys
        self.assertEqual(popular({}), set())
        self.assertEqual(popular({"cat": 1}), set())
        self.assertEqual(popular({"cat": 2}), {"cat"})
        self.assertEqual(popular({"cat": 8, "dog": 4, "fish": 1}), {"cat"})

    def test_numeric_bounds_and_empty_prefix(self):
        cfg = plugin_config(
            basic={"command_prefix": "", "timeout": 1},
            interactive_settings={"reprompt_threshold": 0},
            multi_image_options={"zip_threshold": 0, "direct_send_threshold": 1},
        )
        self.assertEqual(settings.load_settings(cfg), cfg)
        for group, key, value in (
            ("basic", "command_prefix", False),
            ("basic", "timeout", True),
            ("basic", "timeout", 0),
            ("interactive_settings", "timeout", 0),
            ("interactive_settings", "reprompt_threshold", -1),
            ("multi_image_options", "direct_send_threshold", 0),
            ("multi_image_options", "zip_threshold", -1),
            ("external_packs", "download_timeout", True),
            ("external_packs", "download_timeout", 0),
        ):
            with self.subTest(group=group, key=key, value=value):
                result = settings.load_settings(plugin_config(**{group: {key: value}}))
                self.assertEqual(
                    result[group][key], SCHEMA[group]["items"][key]["default"]
                )
        cfg = settings.load_settings(
            plugin_config(
                multi_image_options={"zip_threshold": "0"},
                external_packs={"auto_check_update_on_startup": "false"},
            )
        )
        self.assertEqual(cfg["multi_image_options"]["zip_threshold"], 0)
        self.assertFalse(cfg["external_packs"]["auto_check_update_on_startup"])
        with self.assertRaises(TypeError):
            settings.load_settings(plugin_config(external_packs={"meme_home": False}))

    def test_choices_bounds_and_shortcut_precedence(self):
        opt = models.MemeOption(
            name="count",
            type="integer",
            default=0,
            minimum=0,
            maximum=5,
            parser_flags={"short_aliases": ["数"]},
        )
        self.assertIn("-数", info._format_option(opt))
        self.assertIn("默认：0", info._format_option(opt))
        self.assertEqual(
            args.parse_arguments(["正文"], [opt], {"count": "2"}),
            (["正文"], {"count": 2}),
        )
        self.assertEqual(
            args.parse_arguments(["-数", "3"], [opt], {"count": 2})[1], {"count": 3}
        )
        for bad in ("-1", "6", "nan"):
            with self.assertRaises(args.ArgParseError):
                args.parse_arguments(["--count", bad], [opt])
        capture = re.fullmatch(r"(?P<user>.+)玩(.+)", "小明玩拼图")
        self.assertEqual(
            args.expand_shortcut({"names": ["{user}"], "texts": ["{2}"]}, capture),
            (["拼图"], ["小明"], {}),
        )


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = main.MemeMakerApiPlugin(
            NS(get_config=dict),
            plugin_config(
                basic={
                    "api_url": "https://example.invalid/api/",
                    "command_prefix": "/",
                    "use_sender_when_no_image": False,
                },
            ),
        )
        self.backend = NS(
            get_meme_infos=AsyncMock(
                return_value=[meme("举牌"), meme("猪"), meme("唐可可")]
            ),
            generate_meme=AsyncMock(return_value=b"output"),
            upload_image=AsyncMock(return_value="id"),
            close=AsyncMock(),
        )
        self.enterContext(
            patch.object(
                main.StarTools, "get_data_dir", return_value=Path.cwd(), create=True
            )
        )
        recorder = main.StatsRecorder
        self.enterContext(
            patch.object(
                main, "StatsRecorder", side_effect=lambda _: recorder(":memory:")
            )
        )
        self.enterContext(patch.object(main, "APIClient", return_value=self.backend))
        self.enterContext(
            patch.object(
                main,
                "ExternalPackManager",
                side_effect=AssertionError("unexpected local pack management"),
            )
        )
        await self.plugin.initialize()
        self.addAsyncCleanup(self.plugin.terminate)
        await self.plugin._startup

    async def dispatch(self, e):
        return [r async for r in self.plugin.universal_handler(e)]

    async def finish(self):
        await asyncio.wait_for(asyncio.gather(*self.plugin._background_tasks), 2)

    async def test_body_not_dispatched_again(self):
        for text, key, body in [
            ("/举牌 猪表情统计", "举牌", "猪表情统计"),
            ("/唐可 可猪", "唐可可", "猪"),
        ]:
            message = event(text)
            await self.dispatch(message)
            await self.finish()
            message.stop_event.assert_called()
            name, payload = self.backend.generate_meme.await_args.args
            self.assertEqual((name, payload["texts"]), (key, [body]))
        self.assertFalse(self.plugin.active_sessions)

    async def test_qq_replay_is_scoped_and_does_not_fill_an_active_session(self):
        first = event("/举牌")
        first.message_obj.message_id = "same-id"
        prompt = asyncio.Event()
        first.send.side_effect = lambda *_: prompt.set()
        await self.dispatch(first)
        await asyncio.wait_for(prompt.wait(), 1)
        self.assertFalse(first.send.await_args.args[0].use_markdown_)
        duplicate = event("/举牌")
        duplicate.message_obj.message_id = "same-id"
        await self.dispatch(duplicate)
        duplicate.stop_event.assert_called_once()
        self.assertTrue(next(iter(self.plugin.active_sessions.values())).empty())
        other = event("/表情帮助", platform="second")
        other.message_obj.message_id = "same-id"
        self.assertFalse((await self.dispatch(other))[0].use_markdown_)
        await self.dispatch(event("/取消"))
        await self.finish()
        self.backend.generate_meme.assert_not_awaited()

    async def test_qq_confirmed_mention_uses_member_openid_and_group_nickname(self):
        msg = event('/摸 <qqbot-at-user id="mention"/>')
        msg.get_platform_name = lambda: "qq_official_webhook"
        msg.message_obj.raw_message = NS(
            group_openid="room",
            mentions=[
                NS(
                    id="mention",
                    member_openid="member",
                    username="nickname",
                    member_nickname="名片",
                )
            ],
        )
        self.plugin.context.get_platform_inst = Mock(return_value=NS(appid="my-app"))
        image = b"GIF89a" + bytes(20)
        self.backend._download_image = AsyncMock(return_value=image)
        utils = load_plugin_module("core.utils")
        self.assertEqual(utils.extract_plain_text(msg), "/摸")
        self.assertEqual(utils.get_ats(msg), ["member"])
        self.assertEqual(
            await self.plugin._get_images_from_message(msg), [(image, "名片")]
        )
        self.assertIn(
            "/my-app/member/", self.backend._download_image.await_args.args[0]
        )
        msg.get_user_info.assert_not_awaited()
        self.plugin.context.get_platform_inst.assert_called_once_with("bot")

    async def test_qq_guild_mention_and_placeholders(self):
        msg = event(
            "/摸 <@!bot-id> <@!target> <@!fake>",
            parts=[comp.At(qq="qq_official"), comp.At(qq="all")],
        )
        msg.message_obj.raw_message = NS(
            channel_id="channel",
            mentions=[
                NS(id="bot-id", is_you=True),
                NS(id="target", username="小明", avatar="//cdn.example/avatar"),
            ],
        )
        utils = load_plugin_module("core.utils")
        self.assertEqual(utils.get_ats(msg), ["target"])
        self.assertIn("<@!fake>", utils.extract_plain_text(msg))
        self.backend._download_image = AsyncMock(return_value=b"GIF89a" + bytes(20))
        self.assertEqual(
            (await self.plugin._get_images_from_message(msg))[0][1], "小明"
        )
        self.backend._download_image.assert_awaited_once_with(
            "https://cdn.example/avatar", quiet=True
        )

    async def test_c2c_expired_avatar_falls_back_to_user_profile(self):
        msg = event("/摸", group="")
        msg.set_extra("sender_avatar", "https://cdn.example/expired")
        msg.message_obj.raw_message = NS(
            author=NS(avatar=msg.get_extra("sender_avatar"))
        )
        msg.get_user_info.return_value = {"avatar": "https://cdn.example/new"}
        image = b"GIF89a" + bytes(20)
        self.backend._download_image = AsyncMock(side_effect=[b"not an image", image])
        self.assertEqual(await self.plugin._get_avatar("user", msg), image)
        msg.get_user_info.assert_awaited_once_with("user")
        self.assertEqual(self.backend._download_image.await_count, 2)

    async def test_guild_dm_has_only_raw_mentions(self):
        msg = event("/摸 <@!target>", group="")
        msg.message_obj.raw_message = NS(
            guild_id="dm",
            raw_data={
                "mentions": [
                    {
                        "id": "target",
                        "avatar": "https://cdn.example/target",
                        "username": "甲",
                    }
                ]
            },
        )
        avatar = b"GIF89a" + bytes(20)
        self.backend._download_image = AsyncMock(return_value=avatar)
        self.assertEqual(
            await self.plugin._get_images_from_message(msg), [(avatar, "甲")]
        )
        msg.get_user_info.assert_not_awaited()

    async def test_missing_mention_does_not_use_senders_photo(self):
        self.plugin.use_sender_when_no_image = True
        self.plugin._get_avatar = AsyncMock(return_value=None)
        msg = event("/水平翻转", parts=[comp.At(qq="other")])
        self.assertIn("头像", (await self.dispatch(msg))[0])
        self.plugin._get_avatar.assert_awaited_once_with("other", msg)

    async def test_only_current_group_sender_can_supply_role(self):
        msg = event("/禁用表情 猪")
        msg.get_group = AsyncMock(return_value=None)
        payload = {
            "group_openid": "room",
            "author": {"member_openid": "user", "member_role": "admin"},
        }
        msg.message_obj.raw_message = NS(raw_data=payload)
        manager = self.plugin.permission_manager
        self.assertIsNone(await manager.perm_block(msg, "group_memes"))
        self.assertIsNotNone(await manager.perm_block(msg, "handle_pack_manager"))
        msg.get_group.assert_not_awaited()
        payload["group_openid"] = "different-room"
        self.assertIsNotNone(await manager.perm_block(msg, "group_memes"))
        payload["group_openid"] = "room"
        payload["author"]["member_openid"] = "different-user"
        self.assertIsNotNone(await manager.perm_block(msg, "group_memes"))

    async def test_outdated_config_snapshot_fails_save(self):
        self.plugin.config = NS(save_config_async=AsyncMock(return_value=False))
        with self.assertRaises(RuntimeError):
            await self.plugin._save_plugin_config()

    async def test_shortcut_priority_disabled_fallback_and_empty_match(self):
        self.backend.get_meme_infos.return_value = [
            meme("short", shortcuts=[{"pattern": "做"}]),
            meme("long", shortcuts=[{"pattern": "做图"}]),
            meme(
                "whole", shortcuts=[{"pattern": "做图(?<txt>.+)", "texts": ["{txt}"]}]
            ),
            meme("bad", shortcuts=[{"pattern": "^"}, {"pattern": "["}]),
        ]
        manager = self.plugin.meme_manager
        await manager.refresh_memes(self.backend)
        await self.dispatch(event("/做图猪"))
        await self.finish()
        self.assertEqual(self.backend.generate_meme.await_args.args[0], "whole")
        await self.plugin.recorder.set_enabled("whole", enabled=False, group_id="room")
        await self.dispatch(event("/做图猪"))
        await self.finish()
        key, payload = self.backend.generate_meme.await_args.args
        self.assertEqual((key, payload["texts"]), ("long", ["猪"]))
        other = event("/不相关")
        await self.dispatch(other)
        other.stop_event.assert_not_called()
        self.backend.get_meme_infos.return_value = []
        with self.assertLogs("mememaker.test", level="ERROR"):
            self.assertFalse((await manager.refresh_memes(self.backend))[0])
        self.assertIn("whole", manager.meme_infos)

    async def test_prefetch_and_latest_reply(self):
        self.backend.get_meme_infos.return_value = [meme("贴", photos=1)]
        await self.plugin.meme_manager.refresh_memes(self.backend)
        first = event("/贴")
        prompt = asyncio.Event()
        first.send.side_effect = lambda *_: prompt.set()
        await self.dispatch(first)
        await asyncio.wait_for(prompt.wait(), 1)
        for message in (
            event("忽略", sender="other"),
            event("忽略", platform="other"),
            event("忽略", group="other"),
        ):
            await self.dispatch(message)
            message.stop_event.assert_not_called()
        image = comp.Image(
            convert_to_base64=AsyncMock(return_value=base64.b64encode(b"temporary"))
        )
        reply = event("猪", parts=[image])
        await self.dispatch(reply)
        await self.finish()
        image.convert_to_base64.assert_awaited_once()
        self.backend.upload_image.assert_awaited_once_with(b"temporary")
        self.assertEqual(
            self.backend.generate_meme.await_args.args[1]["images"],
            [{"id": "id", "name": "昵称"}],
        )
        reply.send.assert_awaited_once()
        self.assertFalse(self.plugin.active_sessions)

    async def test_cancel_and_unload(self):
        for cancel in [True, False]:
            first = event("/举牌")
            prompt = asyncio.Event()
            first.send.side_effect = lambda *_, ready=prompt: ready.set()
            await self.dispatch(first)
            await asyncio.wait_for(prompt.wait(), 1)
            if cancel:
                await self.dispatch(event("/取消"))
                await self.finish()
            else:
                await self.plugin.terminate()
            self.assertFalse(self.plugin.active_sessions)
            self.backend.generate_meme.assert_not_awaited()

    async def test_ignore_system_and_button_events(self):
        for attr, value in (
            ("event_kind", "agent_wakeup"),
            ("is_button_interaction", lambda: True),
            ("get_ui_interaction", dict),
        ):
            e = event("/表情帮助")
            setattr(e, attr, value)
            self.assertEqual(await self.dispatch(e), [])
            e.stop_event.assert_not_called()
        self.assertIn("/旋转", (await self.dispatch(event("/表情帮助")))[0])

    async def test_search_does_not_intercept_commands(self):
        keys = [str(n) for n in range(10)]
        self.backend.get_meme_infos.return_value = [meme(k) for k in keys]
        await self.plugin.meme_manager.refresh_memes(self.backend)
        self.backend.search_memes = AsyncMock(return_value=keys)
        await self.dispatch(event("/表情搜索 猫"))
        self.assertEqual(await self.dispatch(event(">", sender="other")), [])
        self.assertIn("2/2", (await self.dispatch(event(">")))[0])
        self.assertIn("/旋转", (await self.dispatch(event("/表情帮助")))[0])
        self.assertFalse(self.plugin.search_sessions)

    async def test_plain_images_list_and_preview_keep_bytes_in_order(self):
        msg = event("")
        self.backend.render_list_image = AsyncMock(return_value=b"list")
        self.backend.get_meme_preview = AsyncMock(return_value=b"preview")
        with patch(
            "tempfile.NamedTemporaryFile", side_effect=AssertionError("unexpected file")
        ):
            replies = [
                r async for r in self.plugin._send_results(msg, [b"first", b"second"])
            ]
            self.assertEqual(
                [[image.data for image in chain] for chain in replies],
                [[b"first", b"second"]],
            )
            for command, expected in [
                ("/表情列表", b"list"),
                ("/表情详情 举牌", b"preview"),
            ]:
                result = (await self.dispatch(event(command)))[0]
                self.assertIsInstance(result[0], comp.Plain)
                self.assertEqual(result[1].data, expected)

    async def test_image_tool_units_crop_and_invalid_input(self):
        msg = event("")
        self.plugin._get_images_from_message = AsyncMock(
            return_value=[(b"png", "user")]
        )
        self.backend.inspect_image = AsyncMock(
            return_value={"width": 640, "height": 480, "average_duration": 0.08}
        )
        self.backend.crop = AsyncMock(return_value=b"out")
        self.backend.gif_change_duration = AsyncMock(return_value=b"out")
        for op, text in [("rotate", "NaN"), ("resize", "0x10"), ("gif_merge", "0")]:
            with self.assertRaises(
                (args.ArgParseError, load_plugin_module("exceptions").APIError)
            ):
                await self.plugin._run_tool(msg, op, text)
        self.backend.upload_image.assert_not_awaited()
        await self.plugin._run_tool(msg, "crop", "16:9")
        self.backend.crop.assert_awaited_once_with("id", 0, 60, 640, 420)
        for text in ("2x", "200%", "40ms", "25fps", "0.04s"):
            await self.plugin._run_tool(msg, "gif_change_duration", text)
            self.backend.gif_change_duration.assert_awaited_with("id", 0.04)

    async def test_qq_zip_and_channel_cleanup(self):
        self.plugin.direct_send_threshold = 1
        self.plugin.zip_threshold = 0
        e = event("")
        images = [b"a", b"b", b"c"]
        self.assertEqual(
            len([r async for r in self.plugin._send_results(e, images)]), 3
        )
        self.plugin.zip_threshold = 2
        self.assertEqual(
            len([r async for r in self.plugin._send_results(e, images[:2])]), 2
        )
        async for chain in self.plugin._send_results(e, images):
            self.assertIsInstance(chain[-1], comp.File)
            path = Path(chain[-1].file)
            self.assertTrue(path.is_file())
        self.assertFalse(path.exists())
        e.message_obj.raw_message = NS(channel_id="channel")
        paths = []
        async for chain in self.plugin._send_results(e, images):
            paths.append(Path(chain[-1].file))
            self.assertTrue(paths[-1].is_file())
        self.assertEqual(len(paths), 3)
        self.assertFalse(any(p.exists() for p in paths))

    async def test_forward_uses_actual_bot_name_or_id(self):
        msg = event("")
        msg.get_platform_name = lambda: "aiocqhttp"
        msg.bot = NS(get_login_info=AsyncMock(return_value={"nickname": "小助手"}))
        self.plugin.direct_send_threshold = 1
        self.plugin.zip_threshold = 0
        for expected in ("小助手", "self"):
            chains = [r async for r in self.plugin._send_results(msg, [b"A", b"B"])]
            self.assertEqual(
                [node.name for node in chains[0][0].nodes], [expected, expected]
            )
            msg.bot.get_login_info.side_effect = TimeoutError

    async def test_remote_service_never_initializes_local_packs(self):
        plugin = main.MemeMakerApiPlugin(
            self.plugin.context,
            plugin_config(
                basic={"api_url": "https://example.invalid"},
                external_packs={
                    "meme_home": False,
                    "repos": "owner/repo",
                    "github_token": 42,
                    "auto_check_update_on_startup": "false",
                },
            ),
        )
        with patch.dict(os.environ, MEME_HOME="untouched"):
            try:
                await plugin.initialize()
                await plugin._startup
                self.assertTrue(plugin._ready)
                self.assertFalse(plugin.pack_management_enabled)
                self.assertEqual(os.environ["MEME_HOME"], "untouched")
                self.assertFalse(hasattr(plugin, "pack_manager"))
            finally:
                await plugin.terminate()

    async def test_local_preflight_before_resource_and_catalog_load(self):
        plugin = main.MemeMakerApiPlugin(
            self.plugin.context,
            plugin_config(
                external_packs={
                    "auto_check_update_on_startup": False,
                    "download_timeout": 180,
                }
            ),
        )
        calls = []
        packs = NS(
            sync_all=AsyncMock(side_effect=lambda *a, **k: calls.append("packs") or []),
            close=AsyncMock(),
        )
        self.backend.check_resources = AsyncMock(
            side_effect=lambda: calls.append("resources")
        )
        self.backend.get_meme_infos.side_effect = lambda: (
            calls.append("catalog") or [meme("举牌")]
        )
        with (
            patch.object(main, "ExternalPackManager", return_value=packs) as factory,
            patch.object(main, "LocalMemeClient", return_value=self.backend),
            patch.dict(os.environ, MEME_HOME=""),
        ):
            try:
                await plugin.initialize()
                await plugin._startup
                self.assertEqual(calls, ["packs", "resources", "catalog"])
                packs.sync_all.assert_awaited_once_with([], check_updates=False)
                self.assertTrue(factory.call_args.kwargs["managed_home"])
                self.assertEqual(factory.call_args.kwargs["timeout"], 20)
                self.assertEqual(factory.call_args.kwargs["download_timeout"], 180)
            finally:
                await plugin.terminate()

    async def test_local_guard_before_registry_and_env_restore(self):
        plugin = main.MemeMakerApiPlugin(
            self.plugin.context,
            plugin_config(external_packs={"meme_home": "./local_test"}),
        )
        check = asyncio.Event()

        async def sync(*a, **kw):
            await check.wait()
            raise OSError("isolation failed")

        packs = NS(sync_all=sync, close=AsyncMock())
        self.backend.get_meme_infos.reset_mock()
        with (
            patch.object(main, "ExternalPackManager", return_value=packs),
            patch.object(main, "LocalMemeClient", return_value=self.backend),
            patch.dict(os.environ, MEME_HOME="before"),
        ):
            try:
                await plugin.initialize()
                self.assertNotEqual(os.environ["MEME_HOME"], "before")
                self.assertTrue(
                    [r async for r in plugin.universal_handler(event("-刷新表情"))]
                )
                with self.assertLogs("mememaker.test", level="ERROR"):
                    check.set()
                    await plugin._startup
                self.assertFalse(plugin._ready)
                self.backend.get_meme_infos.assert_not_awaited()
            finally:
                await plugin.terminate()
            self.assertEqual(os.environ["MEME_HOME"], "before")
