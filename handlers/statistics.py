import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from dateutil.relativedelta import relativedelta
from dateutil.tz import tzlocal

from ..recorder import PRIVATE_GROUP

_PERIODS = {
    "本日": ("本日", "今日", "日"),
    "本周": ("本周", "周"),
    "本月": ("本月", "月度", "月"),
    "本年": ("本年", "年度", "年"),
    "24小时": ("24小时", "1天"),
    "7天": ("7天", "一周"),
    "30天": ("30天",),
    "一年": ("一年",),
}
_ALIASES = {alias: name for name, aliases in _PERIODS.items() for alias in aliases}
_MINE = ("我的", "自己")
_MODIFIERS = (*_MINE, "全局", *_ALIASES)
_COMMAND = re.compile(
    rf"(?P<options>(?:(?:{'|'.join(map(re.escape, _MODIFIERS))})\s*)*)"
    r"表情(?:调用|使用)?统计(?:\s+(?P<args>.+))?"
)
_OPTION = re.compile("|".join(map(re.escape, _MODIFIERS)))


@dataclass(frozen=True)
class StatsQuery:
    mine: bool
    global_scope: bool
    period: str
    keyword: str


def _buckets(period: str, now: datetime) -> tuple[list[datetime], str]:
    """自然周期按服务器时区；滚动窗口从同一时刻回推，避免月末逐月累积偏移。"""
    if period == "一年":
        return [now - relativedelta(months=n) for n in range(12, 0, -1)], "%y/%m"
    if period in ("24小时", "7天", "30天"):
        hourly = period == "24小时"
        count = {"24小时": 24, "7天": 7, "30天": 30}[period]
        step = timedelta(hours=1) if hourly else timedelta(days=1)
        utc = now.astimezone(UTC)
        return [
            (utc - step * n).astimezone(now.tzinfo) for n in range(count, 0, -1)
        ], "%H:%M" if hourly else "%m/%d"
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "本日":
        first = today.astimezone(UTC)
        current = now.astimezone(UTC)
        hours = (current - first) // timedelta(hours=1)
        return [
            (first + timedelta(hours=n)).astimezone(now.tzinfo)
            for n in range(hours + 1)
        ], "%H:%M"
    if period == "本年":
        return [
            today.replace(day=1, month=m) for m in range(1, today.month + 1)
        ], "%m月"
    offset = today.weekday() if period == "本周" else today.day - 1
    return [today - timedelta(days=n) for n in range(offset, -1, -1)], "%m/%d"


class StatisticsHandlers:
    """自然语序和参数式指令共用一个解析入口。"""

    stats_top_n = 15  # 排行图的展示行数，不影响统计总数和时间分布。

    @staticmethod
    def parse_stats_query(text: str) -> StatsQuery | None:
        """整条消息必须是统计指令，不截获制作指令里的正文。"""
        match = _COMMAND.fullmatch(text.strip())
        if not match:
            return None
        options = _OPTION.findall(match["options"])
        words = []
        for token in (match["args"] or "").split():
            if token in _MODIFIERS:
                options.append(token)
            else:
                words.append(token)
        period = next(
            (_ALIASES[o] for o in reversed(options) if o in _ALIASES), "24小时"
        )
        return StatsQuery(
            any(o in _MINE for o in options), "全局" in options, period, " ".join(words)
        )

    async def handle_meme_stats(self, event: AstrMessageEvent, query: StatsQuery):
        """生成指定范围的表情排行及时间分布。"""
        try:
            meme = None
            if query.keyword:
                meme = self.meme_manager.find_meme_by_keyword(query.keyword)
                if not meme:
                    yield event.plain_result(f"找不到表情“{query.keyword}”。")
                    return
            group = event.get_group_id()
            private = not group and not query.global_scope
            mine = private or query.mine
            scope = "全局" if query.global_scope else ("私聊" if private else "本群")
            if mine:
                scope = "我的" + scope
            now = datetime.now(tzlocal()).replace(microsecond=0)
            starts, fmt = _buckets(query.period, now)
            rows = await self.recorder.usage_counts(
                starts,
                now,
                group_id=None if query.global_scope else group or PRIVATE_GROUP,
                user_id=str(event.get_sender_id() or "") if mine else None,
                meme_key=meme.key if meme else None,
            )
            if not rows:
                yield event.plain_result("该范围内没有找到任何表情调用记录。")
                return
            counts = Counter()
            timeline = [0] * len(starts)
            for key, bucket, count in rows:
                counts[key] += count
                timeline[bucket] += count
            title = f"{scope}{query.period}表情调用统计 (总计: {counts.total()})"
            if meme:
                title = f"“{meme.key}”{title}"
            yield event.plain_result("正在生成统计图，请稍候...")
            charts = []
            if not meme:
                ranking = []
                for key, count in counts.most_common(self.stats_top_n):
                    info = self.meme_manager.meme_infos.get(key)
                    ranking.append(
                        (info.keywords[0] if info and info.keywords else key, count)
                    )
                charts.append(
                    await self.api_client.render_statistics(
                        title, "meme_count", ranking
                    )
                )
            times = [
                (start.strftime(fmt), count) for start, count in zip(starts, timeline)
            ]
            charts.append(
                await self.api_client.render_statistics(title, "time_count", times)
            )
            async for result in self._send_results(event, charts):
                yield result
        except Exception:
            logger.error("生成统计图失败", exc_info=True)
            yield event.plain_result("生成统计图失败，请检查后台日志。")
        finally:
            event.stop_event()
