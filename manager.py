"""按同一份表情快照解析快捷指令和关键词。"""

import asyncio
import re
from dataclasses import dataclass

from astrbot.api import logger

from .models import MemeInfo


@dataclass(frozen=True, slots=True)
class Trigger:
    meme: MemeInfo
    arguments: str
    shortcut: dict | None = None
    match: re.Match[str] | None = None


class MemeManager:
    def __init__(self):
        self.meme_infos: dict[str, MemeInfo] = {}
        self.keyword_map: dict[str, MemeInfo] = {}
        self.shortcuts: list[tuple[re.Pattern[str], MemeInfo, dict]] = []
        self._compact: dict[str, MemeInfo] = {}
        self._max_length = 0
        self._refresh_lock = asyncio.Lock()

    @staticmethod
    def _index(infos):
        """先建完整索引；别名不能覆盖表情自身的 key。"""
        memes = {info.key: info for info in infos if info.key.strip()}
        if not memes:
            raise ValueError("后端没有返回可用表情")
        keywords = memes.copy()
        shortcuts = []
        for info in memes.values():
            for keyword in info.keywords:
                if keyword.strip():
                    keywords.setdefault(keyword.strip(), info)
            for shortcut in info.shortcuts:
                pattern = shortcut.get("pattern")
                if not isinstance(pattern, str) or not pattern:
                    continue
                try:
                    # Rust regex 也允许 (?<name>...)，不改动前后查找断言。
                    pattern = re.sub(r"\(\?<([a-zA-Z_]\w*)>", r"(?P<\1>", pattern)
                    shortcuts.append((re.compile(pattern), info, shortcut))
                except (re.error, OverflowError, RecursionError):
                    logger.warning("跳过表情 %s 中无法编译的快捷指令", info.key)
        compact = {}
        for keyword, info in keywords.items():
            compact.setdefault("".join(keyword.split()), info)
        return memes, keywords, shortcuts, compact

    async def refresh_memes(self, api_client) -> tuple[bool, int, int]:
        """串行刷新；后端故障或空响应时继续使用上一次的快照。"""
        async with self._refresh_lock:
            try:
                infos = await api_client.get_meme_infos()
                index = await asyncio.to_thread(self._index, infos)
            except Exception:
                logger.error("刷新表情列表失败", exc_info=True)
                return False, 0, 0
            self.meme_infos, self.keyword_map, self.shortcuts, self._compact = index
            self._max_length = max(map(len, self._compact))
            return True, len(self.meme_infos), len(self.shortcuts)

    def find_meme_by_keyword(self, keyword: str) -> MemeInfo | None:
        return self.keyword_map.get(keyword)

    def _keyword(self, text: str, fuzzy: bool) -> Trigger | None:
        """记录原文结束位置，模糊匹配忽略的空白不参与正文切片。"""
        if not text:
            return None
        if not fuzzy:
            word = text.split(maxsplit=1)[0]
            if meme := self.keyword_map.get(word):
                return Trigger(meme, text[len(word) :].lstrip())
            return None
        token = ""
        best = None
        for end, char in enumerate(text, 1):
            if char.isspace():
                continue
            token += char
            if meme := self._compact.get(token):
                best = Trigger(meme, text[end:].lstrip())
            if len(token) >= self._max_length:
                break
        return best

    async def resolve(
        self, text: str, fuzzy: bool, recorder, group_id
    ) -> Trigger | None:
        """整行快捷指令优先，其次最长非空前缀，再查关键词。禁用项不截断回退。"""
        if not text:
            return None
        candidates = []
        for pattern, meme, shortcut in self.shortcuts:
            match = pattern.fullmatch(text) or pattern.match(text)
            if match and match.end():
                candidates.append(
                    Trigger(meme, text[match.end() :].lstrip(), shortcut, match)
                )
        candidates.sort(key=lambda item: item.match.end(), reverse=True)
        if keyword := self._keyword(text, fuzzy):
            candidates.append(keyword)
        disabled = set()
        for candidate in candidates:
            key = candidate.meme.key
            if key in disabled:
                continue
            if not await recorder.is_meme_disabled(key, group_id):
                return candidate
            disabled.add(key)
        return None
