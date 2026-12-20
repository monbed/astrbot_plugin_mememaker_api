"""按需加载 Rust 本体；在启动阶段同步完表情库之前不得导入本体。"""

import asyncio
import importlib
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from astrbot.api import logger

from .client import MemeClient, normalize_payload, parse_infos
from .exceptions import APIError, backend_error
from .models import MemeInfo


class _LocalImage(str):
    """本地 ID 持有对应字节，随请求释放，无需跨会话共用有淘汰风险的缓存。"""

    data: bytes

    def __new__(cls, data: bytes):
        image = super().__new__(cls, uuid4().hex)
        image.data = data
        return image


def _image_data(image_id: str) -> bytes:
    if not isinstance(image_id, _LocalImage):
        raise APIError("本地图片已失效，请重新发送")
    return image_id.data


def _image_result(result: Any) -> bytes:
    if isinstance(result, bytes) and result:
        return result
    raise backend_error(result, "本地表情服务未返回有效图片")


def _get_meme(mg, key: str):
    meme = mg.get_meme(key)
    if meme is None:
        raise APIError(f"未找到表情：{key}")
    return meme


class LocalMemeClient(MemeClient):
    """通过 PyO3 调用 meme-generator；所有绑定对象均在线程内创建和使用。"""

    def __init__(self, timeout: float = 20):
        super().__init__(timeout)
        self._workers: set[asyncio.Task] = set()

    @staticmethod
    def _invoke(fn: Callable):
        try:
            mg = importlib.import_module("meme_generator")
            if not hasattr(mg, "get_memes") or not hasattr(mg, "tools"):
                raise ImportError("不兼容的 meme-generator 绑定")
            return fn(mg)
        except ImportError as exc:
            raise APIError(
                "无法加载本地 meme-generator，请检查插件依赖或改用远程 API 模式"
            ) from exc
        except APIError:
            raise
        except BaseException as exc:
            # PyO3 的 PanicException 直接继承 BaseException，而非 Exception。
            if (
                not isinstance(exc, Exception)
                and type(exc).__module__ != "pyo3_runtime"
            ):
                raise
            logger.error("本地表情服务调用失败", exc_info=True)
            raise APIError("本地表情服务调用失败，请检查参数和素材") from exc

    def _finished(self, task: asyncio.Task) -> None:
        self._workers.discard(task)
        if not task.cancelled():
            # 调用者超时或被取消后，仍需取走线程稍后抛出的异常。
            task.exception()

    async def _run(self, fn: Callable, *, resources: bool = False) -> Any:
        self._ensure_open()
        task = asyncio.create_task(asyncio.to_thread(self._invoke, fn))
        self._workers.add(task)
        task.add_done_callback(self._finished)
        try:
            # 首次资源补全可能需数分钟；不能超时后让注册表抢先加载。
            async with asyncio.timeout(None if resources else self._timeout.total):
                return await asyncio.shield(task)
        except TimeoutError as exc:
            raise APIError("本地表情处理超时") from exc

    async def close(self) -> None:
        """原生计算无法强制取消，卸载时等待其结束，避免与下一次初始化交叠。"""
        await super().close()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)

    async def check_resources(self) -> None:
        await self._run(lambda mg: mg.resources.check_resources(), resources=True)

    async def get_meme_infos(self) -> list[MemeInfo]:
        return await self._run(lambda mg: parse_infos([m.info for m in mg.get_memes()]))

    async def upload_image(self, image_bytes: bytes) -> str:
        self._ensure_open()
        if not image_bytes:
            raise APIError("不能上传空图片")
        return _LocalImage(image_bytes)

    async def generate_meme(self, key: str, payload: dict) -> bytes:
        params = normalize_payload(payload)

        def generate(mg):
            meme = _get_meme(mg, key)
            images = [
                mg.Image(name=item["name"], data=_image_data(item["id"]))
                for item in params["images"]
            ]
            return _image_result(
                meme.generate(images, params["texts"], params["options"])
            )

        return await self._run(generate)

    async def get_meme_preview(self, key: str) -> bytes:
        return await self._run(
            lambda mg: _image_result(_get_meme(mg, key).generate_preview())
        )

    async def render_list_image(
        self, meme_properties: dict[str, dict[str, bool]]
    ) -> bytes:
        def render(mg):
            props = {
                key: mg.tools.MemeProperties(**flags)
                for key, flags in meme_properties.items()
            }
            return _image_result(mg.tools.render_meme_list(meme_properties=props))

        return await self._run(render)

    async def render_statistics(self, title: str, stats_type: str, data: list) -> bytes:
        def render(mg):
            kinds = mg.tools.MemeStatisticsType
            kind = {"meme_count": kinds.MemeCount, "time_count": kinds.TimeCount}.get(
                stats_type
            )
            if kind is None:
                raise APIError("不支持的统计类型")
            return _image_result(mg.tools.render_meme_statistics(title, kind, data))

        return await self._run(render)

    async def search_memes(self, query: str, include_tags: bool = True) -> list[str]:
        return await self._run(lambda mg: mg.search_memes(query, include_tags))

    async def _operate(self, operation: str, image: str | list[str], **options) -> Any:
        def operate(mg):
            fn = getattr(mg.tools.image_operations, operation)
            raw = (
                [_image_data(item) for item in image]
                if isinstance(image, list)
                else _image_data(image)
            )
            result = fn(raw, **options)
            if operation == "inspect":
                if not isinstance(result, mg.tools.image_operations.ImageInfo):
                    raise backend_error(result, "无法解析图片信息")
                return result
            if operation == "gif_split":
                if not isinstance(result, list) or not result:
                    raise backend_error(result, "未取得 GIF 帧")
                return [_image_result(frame) for frame in result]
            return _image_result(result)

        return await self._run(operate)
