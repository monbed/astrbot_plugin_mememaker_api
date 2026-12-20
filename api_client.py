"""meme-generator-server HTTP 客户端。"""

import asyncio
import base64
from typing import Any
from urllib.parse import quote

import aiohttp

from .client import MemeClient, normalize_payload, parse_infos
from .exceptions import APIError, backend_error
from .models import MemeInfo


def _path_segment(value: str) -> str:
    """表情名和服务端返回的图片 ID 都必须是单个路径段。"""
    if (
        not isinstance(value, str)
        or not value.strip()
        or value in (".", "..")
        or "/" in value
        or "\\" in value
    ):
        raise APIError("服务端返回了无效的表情名或图片 ID")
    return quote(value, safe="")


def _image_id(response: Any) -> str:
    if not isinstance(response, dict) or not response.get("image_id"):
        raise APIError("表情服务未返回图片 ID")
    image_id = response["image_id"]
    _path_segment(image_id)
    return image_id


class APIClient(MemeClient):
    def __init__(self, base_url: str, timeout: float):
        super().__init__(timeout)
        self.base_url = base_url.strip().rstrip("/") + "/"

    async def _request(self, method: str, endpoint: str, **kwargs) -> Any:
        """区分 HTTP 错误、业务错误和无效响应，不回显请求地址或响应正文。"""
        try:
            async with self._get_session().request(
                method, self.base_url + endpoint, **kwargs
            ) as response:
                if response.status >= 400:
                    fallback = f"表情服务请求失败（HTTP {response.status}）"
                    if response.content_type == "application/json":
                        raise backend_error(await response.json(), fallback)
                    raise APIError(fallback)
                if (
                    response.content_type.startswith("image/")
                    or response.content_type == "application/octet-stream"
                ):
                    return await response.read()
                data = await response.json()
                if isinstance(data, dict) and "code" in data and "message" in data:
                    raise backend_error(data, "表情服务返回错误")
                return data
        except TimeoutError as exc:
            raise APIError("表情服务请求超时") from exc
        except (aiohttp.ContentTypeError, ValueError) as exc:
            raise APIError("表情服务地址或响应格式有误") from exc
        except aiohttp.ClientError as exc:
            raise APIError("无法连接表情服务，请检查网络和服务地址") from exc

    async def _read_image(self, image_id: str) -> bytes:
        image = await self._request("GET", f"image/{_path_segment(image_id)}")
        if not isinstance(image, bytes) or not image:
            raise APIError("表情服务未返回有效图片")
        return image

    async def _image(self, result: Any) -> bytes:
        """兼容返回图片 ID 的标准接口和直接返回二进制的服务。"""
        if isinstance(result, bytes) and result:
            return result
        return await self._read_image(_image_id(result))

    async def get_meme_infos(self) -> list[MemeInfo]:
        data = await self._request("GET", "meme/infos")
        return await asyncio.to_thread(parse_infos, data)

    async def upload_image(self, image_bytes: bytes) -> str:
        if not image_bytes:
            raise APIError("不能上传空图片")
        payload = {
            "type": "data",
            "data": base64.b64encode(image_bytes).decode("ascii"),
        }
        return _image_id(await self._request("POST", "image/upload", json=payload))

    async def generate_meme(self, key: str, payload: dict) -> bytes:
        response = await self._request(
            "POST", f"memes/{_path_segment(key)}", json=normalize_payload(payload)
        )
        return await self._image(response)

    async def get_meme_preview(self, key: str) -> bytes:
        return await self._image(
            await self._request("GET", f"memes/{_path_segment(key)}/preview")
        )

    async def render_list_image(
        self, meme_properties: dict[str, dict[str, bool]]
    ) -> bytes:
        payload = {"meme_properties": meme_properties, "sort_by": "keywords_pinyin"}
        return await self._image(
            await self._request("POST", "tools/render_list", json=payload)
        )

    async def render_statistics(self, title: str, stats_type: str, data: list) -> bytes:
        payload = {"title": title, "statistics_type": stats_type, "data": data}
        return await self._image(
            await self._request("POST", "tools/render_statistics", json=payload)
        )

    async def search_memes(self, query: str, include_tags: bool = True) -> list[str]:
        params = {"query": query, "include_tags": str(include_tags).lower()}
        result = await self._request("GET", "meme/search", params=params)
        if not isinstance(result, list) or not all(
            isinstance(key, str) for key in result
        ):
            raise APIError("表情搜索响应格式有误")
        return result

    async def _operate(self, operation: str, image: str | list[str], **options) -> Any:
        field = "image_ids" if isinstance(image, list) else "image_id"
        response = await self._request(
            "POST",
            f"tools/image_operations/{operation}",
            json={field: image, **options},
        )
        if operation == "inspect":
            return response
        if operation != "gif_split":
            return await self._image(response)

        ids = response.get("image_ids") if isinstance(response, dict) else None
        if not isinstance(ids, list) or not ids:
            raise APIError("表情服务未返回 GIF 帧列表")
        # 相同帧共用一个 ID。下载一次，按原始顺序还原；任何帧失败都不发送残缺结果。
        for image_id in ids:
            _path_segment(image_id)
        unique_ids = dict.fromkeys(ids)
        tasks = [
            asyncio.create_task(self._read_image(image_id)) for image_id in unique_ids
        ]
        try:
            frames = dict(zip(unique_ids, await asyncio.gather(*tasks), strict=True))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return [frames[image_id] for image_id in ids]
