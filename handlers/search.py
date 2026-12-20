import asyncio
from dataclasses import dataclass

from astrbot.api.event import AstrMessageEvent

from ..core.utils import session_key

_PAGE_SIZE = 8
_PREVIOUS = {"上一页", "上页", "上", "←", "<", "<-"}
_NEXT = {"下一页", "下页", "下", "→", ">", "->"}


@dataclass(slots=True)
class Pages:
    messages: list[str]
    timer: asyncio.TimerHandle
    index: int = 0


class SearchHandlers:
    def _expiry(self, key):
        return asyncio.get_running_loop().call_later(
            self.session_timeout, self.search_sessions.pop, key, None
        )

    def turn_page(self, key: str, text: str) -> str | None:
        """非翻页消息自然结束搜索，并继续交给正常指令处理。"""
        pages = self.search_sessions.pop(key, None)
        if not pages:
            return None
        pages.timer.cancel()
        total = len(pages.messages)
        if text in _PREVIOUS or text in _NEXT:
            pages.index = (pages.index + (1 if text in _NEXT else -1)) % total
        elif (
            text.isdecimal()
            and len(text) <= len(str(total))
            and 1 <= int(text) <= total
        ):
            pages.index = int(text) - 1
        else:
            return None
        pages.timer = self._expiry(key)
        self.search_sessions[key] = pages
        return pages.messages[pages.index]

    async def handle_meme_search(self, event: AstrMessageEvent, query: str):
        """只展示仍存在于当前索引中的结果，按用户保存多页结果。"""
        if not query:
            yield event.plain_result(
                f"请输入搜索关键词，例如：{self.prefix}表情搜索 猫"
            )
            return
        keys = await self.api_client.search_memes(query, include_tags=True)
        infos = self.meme_manager.meme_infos
        matches = [infos[k] for k in dict.fromkeys(keys) if k in infos]
        if not matches:
            yield event.plain_result("没有找到相关表情。")
            return
        lines = []
        for i, meme in enumerate(matches, 1):
            tags = f"  标签：{'、'.join(sorted(meme.tags))}" if meme.tags else ""
            lines.append(f"{i}. {meme.key} ({'/'.join(meme.keywords)}){tags}")
        total = (len(lines) + _PAGE_SIZE - 1) // _PAGE_SIZE
        messages = []
        for n in range(total):
            content = "\n".join(lines[n * _PAGE_SIZE : (n + 1) * _PAGE_SIZE])
            footer = (
                f"\n第 {n + 1}/{total} 页，{self.session_timeout} 秒内发送 <、> 或页码翻页。"
                if total > 1
                else ""
            )
            messages.append(f"与“{query}”相关的表情：\n{content}{footer}")
        if total > 1 and not self._closing:
            key = session_key(event)
            if previous := self.search_sessions.pop(key, None):
                previous.timer.cancel()
            self.search_sessions[key] = Pages(messages, self._expiry(key))
        yield event.plain_result(messages[0])
