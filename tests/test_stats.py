"""SQLite 记录、统计指令与图表数据的离线回归测试。"""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from dateutil.tz import tzstr
from support import load_plugin_module

recorder = load_plugin_module("recorder")
stats = load_plugin_module("handlers.statistics")


class StatsQueryTests(unittest.TestCase):
    def test_command_forms_and_false_matches(self):
        parse = stats.StatisticsHandlers.parse_stats_query
        for text in (
            "我的全局本周表情统计 摸 猫",
            "全局 周 自己 表情使用统计 摸 猫",
            "表情调用统计 摸 猫 全局 我的 周",
        ):
            self.assertEqual(parse(text), stats.StatsQuery(True, True, "本周", "摸 猫"))
        self.assertEqual(
            parse("表情统计"), stats.StatsQuery(False, False, "24小时", "")
        )
        for text in ("举牌 我的表情统计", "表情统计学", "表情详情 表情调用统计"):
            self.assertIsNone(parse(text))

    def test_calendar_and_rolling_windows(self):
        now = datetime(2024, 3, 31, 13, 27, tzinfo=UTC)
        for period, size, first in (
            ("本日", 14, "03-31 00:00"),
            ("本周", 7, "03-25 00:00"),
            ("本月", 31, "03-01 00:00"),
            ("本年", 3, "01-01 00:00"),
            ("24小时", 24, "03-30 13:27"),
            ("7天", 7, "03-24 13:27"),
            ("30天", 30, "03-01 13:27"),
            ("一年", 12, "03-31 13:27"),
        ):
            with self.subTest(period=period):
                starts, _ = stats._buckets(period, now)
                self.assertEqual(len(starts), size)
                self.assertEqual(starts[0].strftime("%m-%d %H:%M"), first)
        year, _ = stats._buckets("一年", now)
        self.assertEqual([d.day for d in year[-2:]], [31, 29])

    def test_daylight_saving_days_use_elapsed_hours(self):
        eastern = tzstr("EST5EDT,M3.2.0/2,M11.1.0/2")
        for month, day, length in ((3, 10, 23), (11, 3, 25)):
            now = datetime(2024, month, day, 23, 30, tzinfo=eastern)
            starts, _ = stats._buckets("本日", now)
            self.assertEqual(len(starts), length)
            self.assertTrue(
                all(b.timestamp() - a.timestamp() == 3600 for a, b in pairwise(starts))
            )
            rolling, _ = stats._buckets("24小时", now)
            self.assertEqual(now.timestamp() - rolling[0].timestamp(), 86400)


class StatsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = recorder.StatsRecorder(":memory:")
        self.addAsyncCleanup(self.db.close)

    async def test_admins_and_group_rules_do_not_affect_private_counts(self):
        await self.db.initialize()
        await self.db.add_group_admin("a", "u")
        await self.db.set_enabled("cat", enabled=False, group_id=None)
        await self.db.set_enabled("cat", enabled=True, group_id="a")
        await self.db.set_enabled("dog", enabled=False, group_id="a")
        self.assertTrue(await self.db.is_plugin_group_admin("a", "u"))
        self.assertEqual(await self.db.get_disabled_meme_keys("a"), {"dog"})
        self.assertEqual(await self.db.get_disabled_meme_keys("b"), {"cat"})
        start = datetime.now(UTC) - timedelta(minutes=1)
        await self.db.record_usage("cat", "u", None)
        counts = await self.db.usage_counts(
            [start],
            datetime.now(UTC),
            group_id=recorder.PRIVATE_GROUP,
            user_id="u",
            meme_key=None,
        )
        self.assertEqual(counts, [("cat", 0, 1)])
        await self.db.record_usage("cat", "u", None)
        self.assertEqual(await self.db.get_recent_meme_counts(start), {"cat": 2})

    async def test_boundaries_are_utc_inclusive_and_not_double_counted(self):
        async with self.db._connection(write=True) as conn:
            await conn.executemany(
                "INSERT INTO meme_usage_logs (meme_key, user_id, group_id, timestamp) VALUES ('cat','u','g',?)",
                [
                    (f"2024-02-29 {time}",)
                    for time in (
                        "15:59:59",
                        "16:00:00",
                        "16:59:59",
                        "17:00:00",
                        "17:30:00",
                        "17:30:01",
                    )
                ],
            )
        now = datetime(2024, 3, 1, 1, 30, tzinfo=timezone(timedelta(hours=8)))
        starts, _ = stats._buckets("本日", now)
        rows = await self.db.usage_counts(
            starts, now, group_id="g", user_id="u", meme_key="cat"
        )
        self.assertCountEqual(rows, [("cat", 0, 2), ("cat", 1, 2)])

    async def test_parallel_lazy_initialization_and_reopen(self):
        await asyncio.gather(
            *(self.db.record_usage("cat", str(i), "g") for i in range(12))
        )
        start = datetime(2000, 1, 1)
        self.assertEqual(await self.db.get_recent_meme_counts(start), {"cat": 12})
        await self.db.close()
        await self.db.close()
        await self.db.initialize()
        self.assertEqual(await self.db.get_recent_meme_counts(start), {})

    async def test_scope_filters_top_n_and_timeline_totals(self):
        for row in (
            ("cat", "u", None),
            ("dog", "v", None),
            ("cat", "u", "g"),
            ("cat", "v", "g"),
            ("dog", "v", "g"),
            ("dog", "u", "other"),
        ):
            await self.db.record_usage(*row)
        plugin = stats.StatisticsHandlers()
        plugin.recorder = self.db
        plugin.stats_top_n = 1
        cat = NS(key="cat", keywords=["猫"])
        plugin.meme_manager = NS(
            meme_infos={"cat": cat}, find_meme_by_keyword={"猫": cat}.get
        )
        render = AsyncMock(return_value=b"png")
        plugin.api_client = NS(render_statistics=render)

        async def send(event, charts):
            yield charts

        plugin._send_results = send
        for group, text, total in (
            (None, "表情统计", 1),
            ("g", "表情统计", 3),
            ("g", "我的表情统计", 1),
            ("g", "我的全局表情统计", 3),
            ("g", "全局表情统计 猫", 3),
            ("g", "表情统计 不存在", 0),
        ):
            with self.subTest(group=group, text=text):
                render.reset_mock()
                event = NS(
                    get_group_id=Mock(return_value=group),
                    get_sender_id=lambda: "u",
                    plain_result=str,
                    stop_event=Mock(),
                )
                replies = [
                    r
                    async for r in plugin.handle_meme_stats(
                        event, plugin.parse_stats_query(text)
                    )
                ]
                event.stop_event.assert_called_once()
                if not total:
                    self.assertIn("找不到", replies[0])
                    render.assert_not_awaited()
                    continue
                self.assertEqual(replies[-1], [b"png"] * (1 if "猫" in text else 2))
                title, kind, timeline = render.await_args.args
                self.assertIn(f"总计: {total}", title)
                self.assertEqual(kind, "time_count")
                self.assertEqual(len(timeline), 24)
                self.assertEqual(sum(n for _, n in timeline), total)
                if text == "表情统计" and group:
                    self.assertEqual(
                        render.await_args_list[0].args[1:], ("meme_count", [("猫", 2)])
                    )
