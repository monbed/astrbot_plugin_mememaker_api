import asyncio
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import aiohttp
from astrbot.api import logger

from .exceptions import APIError
from .models import MemeInfo, MemeOption, MemeParams

_MAX_CACHED_IMAGES = 128

_OPTION_TYPE_MAP = {
    "BooleanOption": "boolean",
    "StringOption": "string",
    "IntegerOption": "integer",
    "FloatOption": "float",
}


class LocalMemeClient:
    """本地内置后端客户端：直接调用 PyPI `meme-generator`（Rust PyO3 绑定）。

    实现与 APIClient 完全一致的异步接口，所有 Rust 计算与资源下载均放入
    `asyncio.to_thread` 执行，避免阻塞 AstrBot 事件循环。

    重要：`meme_generator` 在首次访问 `CONFIG` / `MEMES` 时会通过 Rust `LazyLock`
    一次性读取 `$MEME_HOME/config.toml` 并 `dlopen` `$MEME_HOME/libraries/` 中的动态库。
    因此本类采用延迟导入，确保在第三方表情包下载并写入 `config.toml` 之后再首次加载。
    """

    def __init__(self, timeout: int = 20):
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: Optional[aiohttp.ClientSession] = None
        self._image_cache: "OrderedDict[str, bytes]" = OrderedDict()
        self._mg: Any = None
        self._mg_tools: Any = None
        self._mg_ops: Any = None
        self._mg_resources: Any = None
        self._memes_loaded: bool = False

    @property
    def is_loaded(self) -> bool:
        """是否已经触发过 Rust 层的 LazyLock（表情注册表已固定在当前进程）。"""
        return self._memes_loaded

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            logger.info("LocalMemeClient HTTP session 已成功关闭。")
        self._image_cache.clear()

    async def _download_image(self, url: str, *, quiet: bool = False) -> Optional[bytes]:
        try:
            session = await self._get_session()
            headers = {"User-Agent": "Mozilla/5.0"}
            async with session.get(url, headers=headers) as r:
                r.raise_for_status()
                return await r.read()
        except Exception as e:
            if quiet:
                logger.debug(f"图片下载失败（将尝试备选来源）: {url} - {e}")
            else:
                logger.error(f"图片下载失败: {url} - {e}")
            return None

    def _ensure_module(self) -> Any:
        """延迟导入 `meme_generator`（Rust >= 0.2.0）。"""
        if self._mg is not None:
            return self._mg
        try:
            import meme_generator as mg
            import meme_generator.resources as mg_resources
            import meme_generator.tools as mg_tools
            import meme_generator.tools.image_operations as mg_ops
        except ImportError as exc:
            raise APIError(
                "未安装本地 meme-generator（Rust >= 0.2.0）本体，请在 AstrBot 中重载插件以自动安装，"
                "或手动执行 `pip install \"meme-generator~=0.2.0\"`，或在插件配置中切换为远程 API 模式。"
            ) from exc

        version = ""
        get_ver = getattr(mg, "get_version", None)
        if callable(get_ver):
            try:
                version = str(get_ver())
            except Exception:
                version = ""
        if not hasattr(mg_ops, "inspect"):
            raise APIError(
                f"当前安装的 meme-generator（{version or '未知版本'}）不是 Rust 0.2.x 版本，"
                "请升级为 `pip install \"meme-generator~=0.2.0\"`。"
            )

        self._mg = mg
        self._mg_tools = mg_tools
        self._mg_ops = mg_ops
        self._mg_resources = mg_resources
        logger.info(f"本地 meme-generator Rust 本体加载成功（版本: {version or 'unknown'}）。")
        return mg

    async def check_resources(self) -> None:
        """检查并自动下载内置表情所需的图片和字体资源。"""
        self._ensure_module()
        check_fn = getattr(self._mg_resources, "check_resources", None)
        if check_fn is None:
            check_fn = getattr(self._mg_resources, "check_resources_in_background", None)
        if not callable(check_fn):
            return
        logger.info("LocalMemeClient: 正在检查并补全内置表情包资源（首次启动可能需要数分钟）...")
        await asyncio.to_thread(check_fn)
        logger.info("LocalMemeClient: 内置表情包资源检查完成。")

    @staticmethod
    def _format_error(result: Any, action: str) -> str:
        cls_name = type(result).__name__
        if cls_name == "MemeFeedback" and getattr(result, "feedback", None):
            return str(result.feedback)
        if cls_name == "ImageAssetMissing" and getattr(result, "path", None):
            return f"缺少表情素材文件: {result.path}（可检查内置或第三方表情资源是否完整）"
        if cls_name == "ImageNumberMismatch":
            return f"图片数量不符：需要 {result.min}~{result.max} 张，实际提供 {result.actual} 张"
        if cls_name == "TextNumberMismatch":
            return f"文字数量不符：需要 {result.min}~{result.max} 段，实际提供 {result.actual} 段"
        if cls_name == "TextOverLength":
            return f"输入文字过长: {getattr(result, 'text', '')}"
        for attr in ("error", "feedback", "path"):
            val = getattr(result, attr, None)
            if val:
                return f"{action}失败: {val}"
        return f"{action}失败: {result!r}"

    @classmethod
    def _unwrap_bytes(cls, result: Any, action: str) -> bytes:
        if isinstance(result, (bytes, bytearray, memoryview)):
            return bytes(result)
        raise APIError(cls._format_error(result, action))

    @classmethod
    def _unwrap_bytes_list(cls, result: Any, action: str) -> List[bytes]:
        if isinstance(result, list) and all(
            isinstance(item, (bytes, bytearray, memoryview)) for item in result
        ):
            return [bytes(item) for item in result]
        raise APIError(cls._format_error(result, action))

    @staticmethod
    def _convert_option(opt: Any) -> MemeOption:
        opt_type = _OPTION_TYPE_MAP.get(type(opt).__name__, "string")
        pf = getattr(opt, "parser_flags", None)
        pf_dict: Dict[str, Any] = {}
        if pf is not None:
            pf_dict = {
                "short": bool(getattr(pf, "short", False)),
                "long": bool(getattr(pf, "long", True)),
                "short_aliases": [str(a) for a in (getattr(pf, "short_aliases", None) or [])],
                "long_aliases": [str(a) for a in (getattr(pf, "long_aliases", None) or [])],
            }
        choices = getattr(opt, "choices", None)
        return MemeOption(
            name=str(opt.name),
            type=opt_type,
            default=getattr(opt, "default", None),
            description=getattr(opt, "description", None),
            parser_flags=pf_dict,
            choices=list(choices) if choices is not None else None,
            minimum=getattr(opt, "minimum", None),
            maximum=getattr(opt, "maximum", None),
        )

    @classmethod
    def _convert_meme_info(cls, meme: Any) -> MemeInfo:
        info = meme.info
        raw_params = info.params
        params = MemeParams(
            min_images=int(raw_params.min_images),
            max_images=int(raw_params.max_images),
            min_texts=int(raw_params.min_texts),
            max_texts=int(raw_params.max_texts),
            default_texts=list(getattr(raw_params, "default_texts", None) or []),
            options=[cls._convert_option(o) for o in (getattr(raw_params, "options", None) or [])],
        )
        shortcuts: List[Dict[str, Any]] = []
        for sc in getattr(info, "shortcuts", None) or []:
            shortcuts.append(
                {
                    "pattern": str(sc.pattern),
                    "humanized": getattr(sc, "humanized", None),
                    "names": list(getattr(sc, "names", None) or []),
                    "texts": list(getattr(sc, "texts", None) or []),
                    "options": dict(getattr(sc, "options", None) or {}),
                }
            )
        date_created = getattr(info, "date_created", None) or datetime.now(timezone.utc)
        return MemeInfo(
            key=str(info.key),
            params=params,
            keywords=list(getattr(info, "keywords", None) or []),
            shortcuts=shortcuts,
            tags=list(getattr(info, "tags", None) or []),
            date_created=date_created,
        )

    def _get_cached_image(self, image_id: str) -> bytes:
        data = self._image_cache.get(image_id)
        if data is None:
            raise APIError(f"图片缓存不存在或已过期: {image_id}")
        self._image_cache.move_to_end(image_id)
        return data

    # ------------------------------------------------------------------ 统一接口（与 APIClient 对齐）

    async def get_meme_infos(self) -> List[MemeInfo]:
        mg = self._ensure_module()
        memes = await asyncio.to_thread(mg.get_memes)
        self._memes_loaded = True
        return [self._convert_meme_info(m) for m in memes]

    async def upload_image(self, image_bytes: bytes) -> str:
        image_id = uuid.uuid4().hex
        self._image_cache[image_id] = image_bytes
        while len(self._image_cache) > _MAX_CACHED_IMAGES:
            self._image_cache.popitem(last=False)
        return image_id

    async def generate_meme(self, key: str, payload: Dict) -> bytes:
        mg = self._ensure_module()
        meme = await asyncio.to_thread(mg.get_meme, key)
        if meme is None:
            raise APIError(f"未找到表情: {key}")

        images = [
            mg.Image(name=str(item.get("name", f"img{idx}")), data=self._get_cached_image(item["id"]))
            for idx, item in enumerate(payload.get("images", []))
        ]
        texts = [str(t) for t in payload.get("texts", [])]
        options = dict(payload.get("options", {}) or {})
        result = await asyncio.to_thread(meme.generate, images, texts, options)
        return self._unwrap_bytes(result, f"制作表情 {key}")

    async def get_meme_preview(self, key: str) -> bytes:
        mg = self._ensure_module()
        meme = await asyncio.to_thread(mg.get_meme, key)
        if meme is None:
            raise APIError(f"未找到表情: {key}")
        result = await asyncio.to_thread(meme.generate_preview)
        return self._unwrap_bytes(result, f"生成预览图 {key}")

    async def render_list_image(self, meme_properties: Dict[str, Dict[str, bool]]) -> bytes:
        mg = self._ensure_module()
        props_cls = self._mg_tools.MemeProperties
        props = {
            k: props_cls(
                disabled=bool(v.get("disabled", False)),
                hot=bool(v.get("hot", False)),
                new=bool(v.get("new", False)),
            )
            for k, v in meme_properties.items()
        }
        result = await asyncio.to_thread(
            self._mg_tools.render_meme_list,
            meme_properties=props,
            sort_by=mg.MemeSortBy.KeywordsPinyin,
        )
        return self._unwrap_bytes(result, "渲染表情列表")

    async def render_statistics(self, title: str, stats_type: str, data: List) -> bytes:
        self._ensure_module()
        enum_cls = self._mg_tools.MemeStatisticsType
        st = enum_cls.MemeCount if stats_type == "meme_count" else enum_cls.TimeCount
        normalized = [(str(k), int(v)) for k, v in data]
        result = await asyncio.to_thread(
            self._mg_tools.render_meme_statistics,
            title,
            st,
            normalized,
        )
        return self._unwrap_bytes(result, "渲染统计图表")

    async def search_memes(self, query: str, include_tags: bool = True) -> List[str]:
        mg = self._ensure_module()
        return list(await asyncio.to_thread(mg.search_memes, query, include_tags))

    async def inspect_image(self, image_id: str) -> Dict[str, Any]:
        self._ensure_module()
        img_bytes = self._get_cached_image(image_id)
        info = await asyncio.to_thread(self._mg_ops.inspect, img_bytes)
        if not hasattr(info, "width"):
            raise APIError(self._format_error(info, "解析图片信息"))
        return {
            "width": info.width,
            "height": info.height,
            "is_multi_frame": info.is_multi_frame,
            "frame_count": info.frame_count,
            "average_duration": info.average_duration,
        }

    async def flip_horizontal(self, image_id: str) -> bytes:
        self._ensure_module()
        res = await asyncio.to_thread(self._mg_ops.flip_horizontal, self._get_cached_image(image_id))
        return self._unwrap_bytes(res, "水平翻转")

    async def flip_vertical(self, image_id: str) -> bytes:
        self._ensure_module()
        res = await asyncio.to_thread(self._mg_ops.flip_vertical, self._get_cached_image(image_id))
        return self._unwrap_bytes(res, "竖直翻转")

    async def grayscale(self, image_id: str) -> bytes:
        self._ensure_module()
        res = await asyncio.to_thread(self._mg_ops.grayscale, self._get_cached_image(image_id))
        return self._unwrap_bytes(res, "灰度化")

    async def invert(self, image_id: str) -> bytes:
        self._ensure_module()
        res = await asyncio.to_thread(self._mg_ops.invert, self._get_cached_image(image_id))
        return self._unwrap_bytes(res, "反色")

    async def rotate(self, image_id: str, degrees: float) -> bytes:
        self._ensure_module()
        res = await asyncio.to_thread(self._mg_ops.rotate, self._get_cached_image(image_id), degrees)
        return self._unwrap_bytes(res, "旋转")

    async def resize(self, image_id: str, width: Optional[int], height: Optional[int]) -> bytes:
        self._ensure_module()
        res = await asyncio.to_thread(self._mg_ops.resize, self._get_cached_image(image_id), width, height)
        return self._unwrap_bytes(res, "缩放")

    async def crop(self, image_id: str, left: int, top: int, right: int, bottom: int) -> bytes:
        self._ensure_module()
        res = await asyncio.to_thread(
            self._mg_ops.crop, self._get_cached_image(image_id), left, top, right, bottom
        )
        return self._unwrap_bytes(res, "裁剪")

    async def merge_horizontal(self, image_ids: List[str]) -> bytes:
        self._ensure_module()
        imgs = [self._get_cached_image(i) for i in image_ids]
        res = await asyncio.to_thread(self._mg_ops.merge_horizontal, imgs)
        return self._unwrap_bytes(res, "水平拼接")

    async def merge_vertical(self, image_ids: List[str]) -> bytes:
        self._ensure_module()
        imgs = [self._get_cached_image(i) for i in image_ids]
        res = await asyncio.to_thread(self._mg_ops.merge_vertical, imgs)
        return self._unwrap_bytes(res, "竖直拼接")

    async def gif_merge(self, image_ids: List[str], duration: float) -> bytes:
        self._ensure_module()
        imgs = [self._get_cached_image(i) for i in image_ids]
        res = await asyncio.to_thread(self._mg_ops.gif_merge, imgs, duration)
        return self._unwrap_bytes(res, "GIF 合成")

    async def gif_reverse(self, image_id: str) -> bytes:
        self._ensure_module()
        res = await asyncio.to_thread(self._mg_ops.gif_reverse, self._get_cached_image(image_id))
        return self._unwrap_bytes(res, "GIF 倒放")

    async def gif_change_duration(self, image_id: str, duration: float) -> bytes:
        self._ensure_module()
        res = await asyncio.to_thread(
            self._mg_ops.gif_change_duration, self._get_cached_image(image_id), duration
        )
        return self._unwrap_bytes(res, "GIF 变速")

    async def gif_split(self, image_id: str) -> List[bytes]:
        self._ensure_module()
        res = await asyncio.to_thread(self._mg_ops.gif_split, self._get_cached_image(image_id))
        return self._unwrap_bytes_list(res, "GIF 分解")
