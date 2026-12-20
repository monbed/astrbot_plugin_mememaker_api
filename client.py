"""两个后端共用的图片操作参数、校验和 HTTP 会话。"""

import math
from abc import ABC, abstractmethod
from typing import Any

import aiohttp
from astrbot.api import logger
from pydantic import ValidationError

from .exceptions import APIError
from .models import ImageInfo, MemeInfo

MIN_FRAME_SECONDS = 0.02  # GIF 变速上限 50 fps，合成只需正间隔。
SIZE_ERROR = "缩放尺寸必须为正数，例如 100x200、100x 或 x200。"


def check_number(value: float, label: str, *, positive: bool = False) -> None:
    """指令上传前和直接调用客户端时共用数值约束。"""
    if not math.isfinite(value):
        raise APIError(f"{label}必须为有限数值。")
    if positive and value <= 0:
        raise APIError(f"{label}必须为正数。")


def check_duration(seconds: float, *, change: bool = False) -> None:
    """校验换算后的 GIF 帧间隔。"""
    if change and (not math.isfinite(seconds) or seconds < MIN_FRAME_SECONDS):
        raise APIError(f"帧间隔必须为有效数值，且不小于 {MIN_FRAME_SECONDS} 秒。")
    check_number(seconds, "帧间隔", positive=True)


def check_size(width: int | None, height: int | None, *, ratio: bool = False) -> None:
    """缩放可省略一个维度；显式给出的尺寸必须为正。"""
    sizes = [n for n in (width, height) if n is not None]
    if not sizes or any(type(n) is not int or n <= 0 for n in sizes):
        raise APIError("裁剪比例必须为正数。" if ratio else SIZE_ERROR)


def check_crop(
    left: int, top: int, right: int, bottom: int, *, image_info=None
) -> None:
    """工具读过原图时同时检查坐标上界；客户端直接调用不发额外请求。"""
    valid = 0 <= left < right and 0 <= top < bottom
    if image_info is not None:
        if not valid or right > image_info["width"] or bottom > image_info["height"]:
            raise APIError(
                f"裁剪区域不能为空且必须在原图 {image_info['width']}x{image_info['height']} 范围内。"
            )
    elif not valid:
        raise APIError("裁剪范围无效")


def parse_infos(items: list) -> list[MemeInfo]:
    """单个扩展的元数据异常不应使整个表情列表失效。"""
    if not isinstance(items, list):
        raise APIError("表情列表响应格式有误")
    infos = []
    for index, item in enumerate(items, 1):
        try:
            info = MemeInfo.model_validate(item, from_attributes=True)
            if not info.key.strip():
                raise ValueError("表情名为空")
            infos.append(info)
        except ValueError:
            logger.warning("已跳过格式错误的表情信息（第 %d 项）", index)
    if not infos:
        raise APIError("未取得有效表情列表，请检查后端及素材配置")
    return infos


def normalize_payload(payload: dict) -> dict:
    """Rust 的 OptionValue 不接受 null，保留显式的 false、0 与空串。"""
    return {
        "texts": payload.get("texts", []),
        "images": payload.get("images", []),
        "options": {
            key: value
            for key, value in (payload.get("options") or {}).items()
            if value is not None
        },
    }


class MemeClient(ABC):
    """工具只在此处定义参数；具体后端负责将图片 ID 转成请求或字节。"""

    def __init__(self, timeout: float):
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    def _ensure_open(self) -> None:
        if self._closed:
            raise APIError("表情服务已关闭")

    def _get_session(self) -> aiohttp.ClientSession:
        self._ensure_open()
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        """停止接受新请求，防止卸载期间重建 HTTP 会话。"""
        self._closed = True
        if self._session is not None:
            await self._session.close()

    async def _download_image(self, url: str, *, quiet: bool = False) -> bytes | None:
        """头像下载可以失败并换源；日志不记录含临时凭据的 URL。"""
        try:
            async with self._get_session().get(url) as response:
                response.raise_for_status()
                return await response.read() or None
        except (aiohttp.ClientError, TimeoutError, ValueError, APIError) as exc:
            log = logger.debug if quiet else logger.warning
            log("图片下载失败：%s", type(exc).__name__)
            return None

    @abstractmethod
    async def _operate(self, operation: str, image: str | list[str], **options) -> Any:
        """传入单张或多张图片，返回图片、帧列表或图片信息。"""

    async def inspect_image(self, image_id: str) -> dict:
        result = await self._operate("inspect", image_id)
        try:
            return ImageInfo.model_validate(result, from_attributes=True).model_dump()
        except ValidationError as exc:
            raise APIError("无法解析图片信息") from exc

    async def flip_horizontal(self, image_id: str) -> bytes:
        return await self._operate("flip_horizontal", image_id)

    async def flip_vertical(self, image_id: str) -> bytes:
        return await self._operate("flip_vertical", image_id)

    async def grayscale(self, image_id: str) -> bytes:
        return await self._operate("grayscale", image_id)

    async def invert(self, image_id: str) -> bytes:
        return await self._operate("invert", image_id)

    async def rotate(self, image_id: str, degrees: float) -> bytes:
        check_number(degrees, "旋转角度")
        return await self._operate("rotate", image_id, degrees=degrees)

    async def resize(
        self, image_id: str, width: int | None, height: int | None
    ) -> bytes:
        check_size(width, height)
        return await self._operate("resize", image_id, width=width, height=height)

    async def crop(
        self,
        image_id: str,
        left: int,
        top: int,
        right: int,
        bottom: int,
    ) -> bytes:
        check_crop(left, top, right, bottom)
        return await self._operate(
            "crop", image_id, left=left, top=top, right=right, bottom=bottom
        )

    async def merge_horizontal(self, image_ids: list[str]) -> bytes:
        return await self._operate("merge_horizontal", image_ids)

    async def merge_vertical(self, image_ids: list[str]) -> bytes:
        return await self._operate("merge_vertical", image_ids)

    async def gif_merge(self, image_ids: list[str], duration: float) -> bytes:
        check_duration(duration)
        return await self._operate("gif_merge", image_ids, duration=duration)

    async def gif_reverse(self, image_id: str) -> bytes:
        return await self._operate("gif_reverse", image_id)

    async def gif_change_duration(self, image_id: str, duration: float) -> bytes:
        check_duration(duration)
        return await self._operate("gif_change_duration", image_id, duration=duration)

    async def gif_split(self, image_id: str) -> list[bytes]:
        return await self._operate("gif_split", image_id)
