"""图片工具参数解析及调用；消息读图、结果发送分别复用制作与发送处理器。"""

import re
from contextlib import aclosing

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..client import SIZE_ERROR, check_crop, check_duration, check_number, check_size
from ..core.utils import AVATAR_MISSING
from ..exceptions import APIError, ArgParseError

SINGLE_TOOLS = {
    "flip_horizontal",
    "flip_vertical",
    "grayscale",
    "invert",
    "gif_reverse",
    "gif_split",
    "resize",
    "rotate",
    "crop",
    "gif_change_duration",
}
MULTI_TOOLS = {"merge_horizontal", "merge_vertical", "gif_merge"}
DEFAULT_FRAME_SECONDS = 0.1


def _number(text: str, label: str) -> float:
    """将输入格式错误转换为面向用户的提示。"""
    try:
        return float(text)
    except ValueError:
        raise ArgParseError(f"{label}应为数字。") from None


class ToolHandlers:
    """用白名单将图片工具指令映射到两个后端共有的接口。"""

    async def handle_image_tool(
        self, event: AstrMessageEvent, operation: str, arg_text: str
    ):
        """验证参数、读取原图并在指令管道中发送处理结果。"""
        try:
            result = await self._run_tool(event, operation, arg_text.strip())
            async with aclosing(self._send_results(event, result)) as replies:
                async for reply in replies:
                    yield reply
        except (APIError, ArgParseError) as exc:
            yield event.plain_result(f"操作失败：{exc}")
        except Exception:
            logger.error("图片操作 %s 失败", operation, exc_info=True)
            yield event.plain_result("图片处理失败，请稍后重试。")
        finally:
            event.stop_event()

    async def _run_tool(self, event: AstrMessageEvent, operation: str, text: str):
        """无需原图的参数先解析，避免无效指令触发下载和上传。"""
        if operation not in SINGLE_TOOLS and operation not in MULTI_TOOLS:
            raise ArgParseError("未知的图片工具。")
        args = ()
        if operation == "rotate":
            degrees = _number(text, "旋转角度") if text else 90.0
            check_number(degrees, "旋转角度")
            args = (degrees,)
        elif operation == "resize":
            args = self._parse_resize_args(text)
        elif operation == "crop":
            return await self._crop(event, text)
        elif operation == "gif_merge":
            seconds = _number(text, "帧间隔") if text else DEFAULT_FRAME_SECONDS
            check_duration(seconds)
            args = (seconds,)
        elif operation == "gif_change_duration":
            return await self._change_duration(event, text)
        elif text:
            raise ArgParseError("该工具无需文字参数，请直接提供图片。")

        multiple = operation in MULTI_TOOLS
        ids = await self._get_images_for_tool(event, min_images=2 if multiple else 1)
        return await getattr(self.api_client, operation)(
            ids if multiple else ids[0], *args
        )

    async def _get_images_for_tool(
        self, event: AstrMessageEvent, min_images: int = 1
    ) -> list[str]:
        """单图工具只上传首图，拼接和合成保留全部素材及其原始顺序。"""
        images = [
            data for data, _ in await self._get_images_from_message(event) if data
        ]
        if len(images) < min_images and event.get_extra(AVATAR_MISSING):
            raise ArgParseError("无法获取被提及用户的头像，请直接发送图片。")
        if len(images) < min_images and self.use_sender_when_no_image:
            avatar = await self._get_avatar(event.get_sender_id(), event=event)
            if avatar:
                images.insert(0, avatar)
        if len(images) < min_images:
            raise ArgParseError(f"图片数量不足，此操作至少需要 {min_images} 张图片。")
        if min_images == 1:
            images = images[:1]
        return [await self.api_client.upload_image(image) for image in images]

    @staticmethod
    def _parse_resize_args(text: str) -> tuple[int | None, int | None]:
        """保留省略的维度，缩放时由后端按比例补齐。"""
        match = re.fullmatch(
            r"(\d{1,4})?\s*(?:[*xX×,，]|\s)\s*(\d{1,4})?", text.strip()
        )
        if not match:
            raise ArgParseError(SIZE_ERROR)
        width, height = (int(x) if x else None for x in match.groups())
        check_size(width, height)
        return width, height

    async def _crop(self, event: AstrMessageEvent, text: str) -> bytes:
        """坐标直接传给客户端；中心尺寸和宽高比需先读取原图换算。"""
        if re.fullmatch(r"\d{1,4}(?:(?:\s*[,，]\s*|\s+)\d{1,4}){3}", text):
            box = tuple(map(int, re.split(r"[,，\s]+", text)))
            (image,) = await self._get_images_for_tool(event)
            check_crop(*box, image_info=await self.api_client.inspect_image(image))
            return await self.api_client.crop(image, *box)

        ratio = re.fullmatch(r"(\d{1,4})\s*[:：比]\s*(\d{1,4})", text)
        if ratio:
            width, height = map(int, ratio.groups())
            check_size(width, height, ratio=True)
        else:
            width, height = self._parse_resize_args(text)
            if width is None or height is None:
                raise ArgParseError(
                    "裁剪请指定坐标、完整尺寸或比例，例如 0,0,100,100、100x100 或 16:9。"
                )
        (image,) = await self._get_images_for_tool(event)
        info = await self.api_client.inspect_image(image)
        img_w, img_h = info["width"], info["height"]
        if ratio:
            width, height = (
                min(img_w, img_h * width // height),
                min(img_h, img_w * height // width),
            )
        left, top = (img_w - width) // 2, (img_h - height) // 2
        box = left, top, left + width, top + height
        check_crop(*box, image_info=info)
        return await self.api_client.crop(image, *box)

    async def _change_duration(self, event: AstrMessageEvent, text: str) -> bytes:
        """只有相对变速需要读取原图帧间隔。"""
        match = re.fullmatch(
            r"(\d+(?:\.\d+)?|\.\d+)\s*(fps|ms|s|x|倍速?|%)", text.strip(), re.IGNORECASE
        )
        if not match:
            raise ArgParseError(
                "变速格式不正确，请使用 0.5x、50%、20fps、50ms 或 0.05s。"
            )
        value = float(match[1])
        check_number(value, "变速参数", positive=True)
        unit = match[2].lower()
        if unit == "fps":
            seconds = 1 / value
        elif unit in {"ms", "s"}:
            seconds = value / 1000 if unit == "ms" else value
        else:
            (image,) = await self._get_images_for_tool(event)
            info = await self.api_client.inspect_image(image)
            average = info.get("average_duration") or DEFAULT_FRAME_SECONDS
            seconds = average * (100 if unit == "%" else 1) / value
            check_duration(seconds, change=True)
            return await self.api_client.gif_change_duration(image, seconds)
        check_duration(seconds, change=True)
        (image,) = await self._get_images_for_tool(event)
        return await self.api_client.gif_change_duration(image, seconds)
