import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..core.arguments import option_flags
from ..models import MemeInfo, MemeOption


def _format_option(option: MemeOption) -> str:
    """解析和帮助使用同一组别名，零与 False 也要展示。"""
    flags = "/".join(option_flags(option)) or option.name
    if option.type != "boolean":
        flags += f" <{option.type}>"
    details = [option.description] if option.description else []
    if option.choices:
        details.append(f"可选：{'、'.join(option.choices)}")
    if option.minimum is not None:
        details.append(f"最小：{option.minimum:g}")
    if option.maximum is not None:
        details.append(f"最大：{option.maximum:g}")
    if option.default is not None:
        details.append(f"默认：{option.default}")
    return " | ".join([flags, *details])


def _range(low: int, high: int) -> str:
    return str(low) if low == high else f"{low} ~ {high}"


def describe(meme: MemeInfo) -> str:
    """生成不依赖预览图的表情说明。"""
    p = meme.params
    lines = [f"表情名：{meme.key}", f"关键词：{'、'.join(meme.keywords)}"]
    if meme.shortcuts:
        shortcuts = [s.get("humanized") or s["pattern"] for s in meme.shortcuts]
        lines.append("快捷指令：" + "、".join(shortcuts))
    if meme.tags:
        lines.append("标签：" + "、".join(sorted(meme.tags)))
    lines.append(f"需要图片数：{_range(p.min_images, p.max_images)}")
    lines.append(f"需要文字数：{_range(p.min_texts, p.max_texts)}")
    if p.default_texts:
        lines.append("默认文字：" + "、".join(p.default_texts))
    if p.options:
        lines.append("可选参数：")
        lines.extend(map(_format_option, p.options))
    return "\n".join(lines)


class InfoHandlers:
    async def handle_meme_info(self, event: AstrMessageEvent, keyword: str):
        """预览失败时仍返回完整用法。"""
        if not keyword:
            yield event.plain_result(f"请提供关键词，如：{self.prefix}表情详情 摸")
            return
        meme = self.meme_manager.find_meme_by_keyword(keyword)
        if not meme:
            yield event.plain_result(f"未找到“{keyword}”相关表情。")
            return
        text = describe(meme)
        try:
            preview = await self.api_client.get_meme_preview(meme.key)
        except Exception:
            logger.warning("获取表情预览失败", exc_info=True)
            yield event.plain_result(text + "\n预览图暂不可用。")
            return
        async with self._image_chain(event, [preview]) as images:
            yield event.chain_result([Comp.Plain(text=text), *images])
