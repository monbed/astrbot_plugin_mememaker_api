from datetime import UTC, datetime, timedelta

import astrbot.api.message_components as Comp
from astrbot.api.event import AstrMessageEvent

_NEW_WINDOW = timedelta(weeks=1)
_POPULAR_WINDOW = timedelta(days=30)


def _popular_keys(counts: dict[str, int]) -> set[str]:
    """只标记被重复使用、且次数高于活跃模板平均值的表情。"""
    if not counts:
        return set()
    average = sum(counts.values()) / len(counts)
    return {
        key
        for key, count in counts.items()
        if count > 1 and (len(counts) == 1 or count > average)
    }


class HelpHandlers:
    async def handle_meme_list(self, event: AstrMessageEvent, _=""):
        """整张列表只查询一次热门计数和一次禁用规则。"""
        if not self.meme_manager.meme_infos:
            yield event.plain_result(
                f"还没有可用表情，请联系管理员发送 {self.prefix}刷新表情。"
            )
            return
        now = datetime.now(UTC)
        counts = await self.recorder.get_recent_meme_counts(now - _POPULAR_WINDOW)
        popular = _popular_keys(
            {
                key: value
                for key, value in counts.items()
                if key in self.meme_manager.meme_infos
            }
        )
        disabled = await self.recorder.get_disabled_meme_keys(event.get_group_id())
        recent = now - _NEW_WINDOW
        properties = {}
        for key, info in self.meme_manager.meme_infos.items():
            created = info.date_created
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            properties[key] = {
                "new": recent < created <= now,
                "hot": key in popular,
                "disabled": key in disabled,
            }
        data = await self.api_client.render_list_image(properties)
        p = self.prefix
        tip = (
            f"{p}关键词 [图/文字] [--选项]\n{p}表情详情 <关键词> | {p}表情搜索 <关键词>"
        )
        async with self._image_chain(event, [data]) as images:
            yield event.chain_result([Comp.Plain(text=tip), *images])

    async def handle_meme_help(self, event: AstrMessageEvent, _=""):
        """帮助中的前缀和图片指令与实际分发共用来源。"""
        p = self.prefix
        tools = "、".join(p + name for name in self.tools)
        lines = [
            "【表情制作】",
            f"{p}<关键词> [图片/文字/@用户] [选项]",
            f"{p}随机表情 [图片/文字]",
            f"{p}表情列表 | {p}表情详情 <关键词> | {p}表情搜索 <关键词>",
            f"{p}[我的/全局][时间段]表情统计 [关键词]",
        ]
        if self.interactive_enabled:
            lines.append(f"补充素材时可发送 {p}取消。")
        lines.extend(
            (
                "【图片工具】",
                tools,
                "【管理指令】",
                f"{p}刷新表情 | {p}管理列表 | {p}群管理员 添加/删除/查看",
                f"{p}启用表情 / {p}禁用表情 <关键词>",
                f"{p}全局启用表情 / {p}全局禁用表情 <关键词>",
            )
        )
        if self.pack_management_enabled:
            lines.extend(
                (
                    f"{p}表情库列表 | {p}更新表情库",
                    f"{p}添加表情库 / {p}删除表情库 <仓库地址>",
                )
            )
        yield event.plain_result("\n".join(lines))
