"""表情制作、图片工具及统计共用的结果发送策略。"""

import asyncio
import base64
import io
import tempfile
import zipfile
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager, contextmanager, nullcontext
from pathlib import Path
from uuid import uuid4

import astrbot.api.message_components as Comp
import filetype
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult

from ..core.utils import is_qq_official, is_qq_official_guild, prepare_reply

FORWARD_PLATFORMS = frozenset({"aiocqhttp", "satori"})
ImageResult = bytes | list[bytes]


@contextmanager
def _temporary_file(suffix: str, paths: list[str]):
    """写入前登记路径，写文件或构造组件失败时仍能清理。"""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        paths.append(tmp.name)
        yield tmp


def _archive(images: list[bytes], as_base64: bool, paths: list[str]) -> str:
    """本地发送直接写入磁盘，只有跨主机的 OneBot 上传才需要内存编码。"""
    with io.BytesIO() if as_base64 else _temporary_file(".zip", paths) as target:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for index, data in enumerate(images, 1):
                ext = filetype.guess_extension(data) or "png"
                archive.writestr(f"image_{index}.{ext}", data)
        if as_base64:
            return "base64://" + base64.b64encode(target.getbuffer()).decode("ascii")
        return target.name


def _guild_images(images: list[bytes], paths: list[str]) -> list[Comp.Image]:
    """QQ 官方频道与频道私信只接受本地图片路径。"""
    chain = []
    for data in images:
        ext = filetype.guess_extension(data) or "png"
        with _temporary_file(f".{ext}", paths) as tmp:
            tmp.write(data)
        chain.append(Comp.Image.fromFileSystem(tmp.name))
    return chain


class DeliveryHandlers:
    """根据平台能力选择直发、ZIP、合并转发或逐张回复。"""

    async def _forward_name(self, event: AstrMessageEvent) -> str:
        """获取当前账号的昵称；不跨平台实例缓存，也不借用发送者昵称。"""
        if event.get_platform_name() == "aiocqhttp":
            try:
                async with asyncio.timeout(self.timeout):
                    profile = await event.bot.get_login_info()
                if (
                    isinstance(profile, dict)
                    and isinstance(profile.get("nickname"), str)
                    and profile["nickname"].strip()
                ):
                    return profile["nickname"].strip()
            except Exception:
                logger.debug("读取机器人昵称失败，改用机器人 ID", exc_info=True)
        return str(event.get_self_id() or event.get_platform_name())

    @staticmethod
    def _cleanup_temp_files(temp_files: list[str]) -> None:
        """只删除本次发送创建的文件，兼容框架已清理的情况。"""
        for path in temp_files:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                logger.warning("清理图片临时文件失败", exc_info=True)

    def _image_chain(self, event: AstrMessageEvent, images: list[bytes]):
        """普通图片直接使用字节，只有频道文件需要保留到发送结束。"""
        if is_qq_official_guild(event):
            return self._prepared(_guild_images, images)
        return nullcontext([Comp.Image.fromBytes(data) for data in images])

    @asynccontextmanager
    async def _prepared(self, build, *args):
        """在线程中打包或写入频道图片。取消时先等写线程释放句柄。"""
        paths = []
        worker = asyncio.create_task(asyncio.to_thread(build, *args, paths))
        try:
            try:
                result = await asyncio.shield(worker)
            except asyncio.CancelledError:
                await asyncio.gather(worker, return_exceptions=True)
                raise
            yield result
        finally:
            self._cleanup_temp_files(paths)

    async def _zip_result(
        self, event: AstrMessageEvent, images: list[bytes], upload, paths
    ):
        """OneBot 需调用群文件接口；QQ 官方通过组件随当前消息被动回复。"""
        name = f"meme_images_{uuid4().hex}.zip"
        caption = f"已将 {len(images)} 张图片打包为 ZIP。"
        if upload is not None:
            await upload(group_id=int(event.get_group_id()), file=paths, name=name)
            return event.plain_result(caption)
        return event.chain_result(
            [Comp.Plain(text=caption), Comp.File(name=name, file=paths)]
        )

    async def _send_results(
        self, event: AstrMessageEvent, result_obj: ImageResult
    ) -> AsyncGenerator[MessageEventResult, None]:
        """管道内逐次交出回复，所有阈值及开关均由插件配置决定。"""
        images = [result_obj] if isinstance(result_obj, bytes) else result_obj
        if not images or not all(isinstance(data, bytes) and data for data in images):
            yield event.plain_result("图片处理失败，未收到有效图片。")
            return

        count = len(images)
        if count <= self.direct_send_threshold:
            async with self._image_chain(event, images) as chain:
                yield event.chain_result(chain)
            return

        platform = event.get_platform_name()
        if 0 < self.zip_threshold < count:
            upload = None
            if platform == "aiocqhttp" and event.get_group_id():
                upload = getattr(getattr(event, "bot", None), "upload_group_file", None)
            if callable(upload) or (
                is_qq_official(event) and not is_qq_official_guild(event)
            ):
                try:
                    as_base64 = callable(upload) and self.zip_use_base64
                    async with self._prepared(_archive, images, as_base64) as payload:
                        yield await self._zip_result(event, images, upload, payload)
                except Exception:
                    logger.error("发送图片压缩包失败", exc_info=True)
                    yield event.plain_result(
                        "压缩包发送失败，请联系管理员检查文件上传设置。"
                    )
                return
            # 不支持 ZIP 的场景（如 OneBot 私聊、QQ 官方频道）继续按普通多图策略发送。

        if self.send_forward_msg and platform in FORWARD_PLATFORMS:
            name = await self._forward_name(event)
            uin = str(event.get_self_id())
            nodes = [
                Comp.Node(name=name, uin=uin, content=[Comp.Image.fromBytes(data)])
                for data in images
            ]
            yield event.chain_result([Comp.Nodes(nodes=nodes)])
            return

        for index, data in enumerate(images):
            async with self._image_chain(event, [data]) as chain:
                if index == 0:
                    # 附在首张图上，不额外消耗 QQ 官方被动回复次数。
                    chain.insert(
                        0, Comp.Plain(text=f"处理完成，共生成 {count} 张图片：")
                    )
                yield event.chain_result(chain)

    async def _send_results_actively(
        self, event: AstrMessageEvent, result_obj: ImageResult
    ) -> None:
        """后台制作仍使用最新事件被动回复，发送失败或取消也立即关闭生成器。"""
        async with aclosing(self._send_results(event, result_obj)) as results:
            async for result in results:
                await event.send(prepare_reply(event, result))
