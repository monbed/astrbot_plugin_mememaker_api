"""从一次触发到生成结果始终使用同一个任务，续接消息只传递给当前会话。"""

import asyncio
import base64
import random
from dataclasses import dataclass
from urllib.parse import quote

import astrbot.api.message_components as Comp
import filetype
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..core.arguments import expand_shortcut, parse_arguments, split_text
from ..core.utils import (
    AVATAR_MISSING,
    extract_plain_text,
    is_ignored_at,
    is_qq_official,
    is_qq_official_guild,
    matches_mention,
    mention_target,
    message_parts,
    prepare_reply,
    qq_mentions,
    session_key,
)
from ..exceptions import APIError, ArgParseError
from ..models import MemeInfo, MemeParams

PREFETCHED_IMAGES_EXTRA_KEY = "mememaker_prefetched_images"
Photo = tuple[bytes, str]


@dataclass(slots=True)
class Materials:
    params: MemeParams
    texts: list[str]
    photos: list[Photo]

    def missing(self) -> str:
        """提示只包含仍未满足的最小数量。"""
        needs = []
        if (n := self.params.min_images - len(self.photos)) > 0:
            needs.append(f"{n}张图片")
        if (n := self.params.min_texts - len(self.texts)) > 0:
            needs.append(f"{n}段文字")
        return "、".join(needs)

    def add(self, texts, photos) -> bool:
        """只收集仍然缺少的类型，保留图片和名字的对应关系。"""
        before = len(self.texts), len(self.photos)
        if len(self.texts) < self.params.min_texts:
            self.texts.extend(texts[: self.params.max_texts - len(self.texts)])
        if len(self.photos) < self.params.min_images:
            self.photos.extend(photos[: self.params.max_images - len(self.photos)])
        return before != (len(self.texts), len(self.photos))


def _sender(event) -> str:
    return event.get_sender_name() or str(event.get_sender_id())


async def _reply(event: AstrMessageEvent, text: str):
    """使用当前事件被动回复，避免 QQ 将提示中的参数和用户输入当成 Markdown。"""
    await event.send(prepare_reply(event, event.plain_result(text)))


class GenerationHandlers:
    async def _avatar_sources(self, uid: str, event: AstrMessageEvent):
        """按需读取头像来源。只有前一个来源无效时，才查询用户资料或构造后备地址。"""
        if not is_qq_official(event):
            if event.get_platform_name() == "aiocqhttp" and uid.isdecimal():
                yield f"https://q4.qlogo.cn/g?b=qq&nk={uid}&s=640"
            return
        raw = getattr(event.message_obj, "raw_message", None)
        guild = is_qq_official_guild(event)
        if uid == event.get_sender_id():
            yield event.get_extra("sender_avatar")
            yield getattr(getattr(raw, "author", None), "avatar", None)
            if not guild and not event.get_group_id():
                # get_user_info 接收 C2C user_openid，不能向它传群成员或频道 ID。
                info = await event.get_user_info(uid)
                if info:
                    yield info.get("avatar")
        for mention in qq_mentions(event):
            if matches_mention(mention, uid):
                yield getattr(mention, "avatar", None)
        if guild:
            return
        platform = self.context.get_platform_inst(event.get_platform_id())
        appid = getattr(platform, "appid", None)
        if appid:
            yield f"https://thirdqq.qlogo.cn/qqapp/{quote(str(appid), safe='')}/{quote(uid, safe='')}/640"

    async def _get_avatar(self, user_id: str, event: AstrMessageEvent) -> bytes | None:
        uid = str(user_id or "").strip()
        if not uid:
            return None
        seen = set()
        async for url in self._avatar_sources(uid, event):
            if not isinstance(url, str):
                continue
            url = url.strip()
            if url.startswith("//"):
                url = "https:" + url
            if not url.startswith(("https://", "http://")) or url in seen:
                continue
            seen.add(url)
            data = await self.api_client._download_image(url, quiet=True)
            if data and filetype.is_image(data):
                return data
        return None

    async def _get_images_from_message(self, event: AstrMessageEvent) -> list[Photo]:
        """引用图优先；使用框架识别本地路径、URL、Base64，不重复读取已清理的临时文件。"""
        cached = event.get_extra(PREFETCHED_IMAGES_EXTRA_KEY)
        if cached is not None:
            return list(cached)
        photos = []
        parts = message_parts(event)
        sources = [
            (part.chain, getattr(part, "sender_nickname", None) or _sender(event))
            for part in parts
            if isinstance(part, Comp.Reply) and getattr(part, "chain", None)
        ]
        sources.append((parts, _sender(event)))
        for chain, name in sources:
            for part in chain:
                if isinstance(part, Comp.Image):
                    try:
                        encoded = await part.convert_to_base64()
                        data = await asyncio.to_thread(base64.b64decode, encoded)
                    except (
                        OSError,
                        TypeError,
                        ValueError,
                        RuntimeError,
                        AttributeError,
                    ):
                        logger.warning("读取消息图片失败，尝试使用原始网络地址")
                        url = getattr(part, "url", "") or getattr(part, "file", "")
                        data = (
                            await self.api_client._download_image(url)
                            if isinstance(url, str)
                            and url.startswith(("http://", "https://"))
                            else None
                        )
                    if data:
                        photos.append((data, name))
                elif isinstance(part, Comp.At) and not is_ignored_at(event, part):
                    uid, nickname = mention_target(event, part)
                    if data := await self._get_avatar(uid, event):
                        photos.append((data, nickname))
                    elif is_qq_official(event):
                        # 显式 @ 失败不能悄悄换成发送者自己的头像。
                        event.set_extra(AVATAR_MISSING, True)
        return photos

    async def _prompt(self, event, text, recalls):
        """仅需撤回时走 OneBot 原生发送，其他场景全部被动回复。"""
        bot = getattr(event, "bot", None)
        if self.recall_enabled and event.get_platform_name() == "aiocqhttp" and bot:
            if group := event.get_group_id():
                sent = await bot.send_group_msg(group_id=int(group), message=text)
            else:
                sent = await bot.send_private_msg(
                    user_id=int(event.get_sender_id()), message=text
                )
            if sent and sent.get("message_id") is not None:
                recalls.append((bot, sent["message_id"]))
        else:
            await _reply(event, text)

    async def _collect(self, event, key, inputs, recalls):
        """先登记队列再发送提示，避免快速回复落在两个 Future 的间隙。"""
        need = inputs.missing()
        if not need:
            return event
        if not self.interactive_enabled:
            await _reply(event, f"参数不足，还需要{need}。")
            return None
        queue = asyncio.Queue(
            maxsize=inputs.params.max_images + inputs.params.max_texts
        )
        self.active_sessions[key] = queue
        cancel = f"{self.prefix}取消"
        await self._prompt(
            event,
            f"参数不足，请继续发送{need}。{self.session_timeout}秒内无操作将自动取消，也可发送“{cancel}”。",
            recalls,
        )
        invalid = 0
        while need:
            try:
                event = await asyncio.wait_for(
                    queue.get(), timeout=self.session_timeout
                )
            except TimeoutError:
                await _reply(event, "等待超时，已取消制作。")
                return None
            text = extract_plain_text(event)
            if text == cancel:
                await _reply(event, "已取消制作。")
                return None
            added = inputs.add(
                split_text(text), await self._get_images_from_message(event)
            )
            invalid = 0 if added else invalid + 1
            need = inputs.missing()
            if need and (
                added
                or (self.reprompt_threshold > 0 and invalid >= self.reprompt_threshold)
            ):
                await self._prompt(
                    event, f"还需要{need}。发送“{cancel}”可取消制作。", recalls
                )
                invalid = 0
        return event

    async def handle_shortcut(self, event, meme, shortcut, match, trailing_text=""):
        """快捷指令只展开模板，尾部正文与普通指令走同一条制作路径。"""
        try:
            texts, names, options = expand_shortcut(shortcut, match)
        except ArgParseError as exc:
            await _reply(event, str(exc))
            return
        await self.meme_generate_handler(
            event,
            meme,
            trailing_text,
            initial_texts=texts,
            shortcut_names=names,
            initial_options=options,
        )

    async def handle_random_meme(self, event, arg_text: str):
        """仅从当前素材可以制作的表情中选择，不伪造占位文字。"""
        photos = await self._get_images_from_message(event)
        if not photos and event.get_extra(AVATAR_MISSING):
            await _reply(event, "无法获取被提及用户的头像，请直接发送图片。")
            return
        texts = split_text(arg_text)
        disabled = await self.recorder.get_disabled_meme_keys(event.get_group_id())
        choices = []
        for meme in self.meme_manager.meme_infos.values():
            p = meme.params
            if meme.key in disabled or not p.min_images <= len(photos) <= p.max_images:
                continue
            if p.min_texts <= len(texts or p.default_texts) <= p.max_texts:
                choices.append(meme)
        if not choices:
            await _reply(event, "没有适合这些素材的表情，请换一组图片或文字。")
            return
        await self.meme_generate_handler(event, random.choice(choices), arg_text)

    async def meme_generate_handler(
        self,
        event: AstrMessageEvent,
        meme_info: MemeInfo,
        text: str,
        *,
        initial_texts=None,
        shortcut_names=None,
        initial_options=None,
    ):
        """同一用户同一会话最多制作一张；结束或取消时释放占用并清理提示。"""
        key = session_key(event)
        if key in self.active_sessions:
            await _reply(event, "上一个表情还在制作中，请稍候。")
            return
        self.active_sessions[key] = None
        recalls = []
        try:
            p = meme_info.params
            parsed, options = parse_arguments(
                split_text(text), p.options, initial_options
            )
            texts = [*(initial_texts or []), *parsed] or list(p.default_texts)
            photos = await self._get_images_from_message(event)
            names = shortcut_names or []
            for name in names[len(photos) : p.max_images]:
                if name.isdecimal() and (avatar := await self._get_avatar(name, event)):
                    photos.append((avatar, name))
            if (
                self.use_sender_when_no_image
                and len(photos) < p.min_images
                and not event.get_extra(AVATAR_MISSING)
                and (avatar := await self._get_avatar(event.get_sender_id(), event))
            ):
                photos.insert(0, (avatar, _sender(event)))
            if len(photos) > p.max_images or len(texts) > p.max_texts:
                raise ArgParseError(
                    f"该表情最多接受{p.max_images}张图片、{p.max_texts}段文字。含空格的文字可用引号括起。"
                )
            inputs = Materials(p, texts, photos)
            latest = await self._collect(event, key, inputs, recalls)
            if latest is None:
                return
            event = latest
            self.active_sessions[key] = None
            images = []
            for index, (data, sender) in enumerate(photos):
                name = names[index] if index < len(names) and names[index] else sender
                images.append(
                    {"id": await self.api_client.upload_image(data), "name": name}
                )
            result = await self.api_client.generate_meme(
                meme_info.key, {"texts": texts, "options": options, "images": images}
            )
            await self._send_results_actively(event, result)
            await self.recorder.record_usage(
                meme_info.key, event.get_sender_id(), event.get_group_id()
            )
        except (APIError, ArgParseError) as exc:
            await _reply(event, f"制作失败：{exc}")
        except Exception:
            logger.error("表情制作失败", exc_info=True)
            await _reply(event, "表情制作失败，请检查素材后重试。")
        finally:
            self.active_sessions.pop(key, None)
            for bot, message_id in recalls:
                try:
                    await bot.delete_msg(message_id=message_id)
                except Exception:
                    logger.warning("撤回制作提示失败", exc_info=True)
