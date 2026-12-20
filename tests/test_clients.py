"""双后端契约测试；不联网，不加载本机表情库。"""

import asyncio
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from support import load_plugin_module

local = load_plugin_module("local_client")
http = load_plugin_module("api_client")
client = load_plugin_module("client")
APIError = local.APIError


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.local = local.LocalMemeClient()
        self.api = http.APIClient("https://example.invalid/path", 20)
        self.addAsyncCleanup(self.local.close)
        self.addAsyncCleanup(self.api.close)
        self.ops = NS(ImageInfo=NS)
        self.mg = NS(get_memes=Mock(), tools=NS(image_operations=self.ops))
        self.enterContext(patch.dict("sys.modules", meme_generator=self.mg))

    async def test_metadata_and_options(self):
        class IntegerOption:
            name = "count"
            default = 0
            minimum = 0
            maximum = 2
            parser_flags = NS(short=True, long=False, long_aliases=["数量"])

        params = NS(
            min_images=0,
            max_images=1,
            min_texts=0,
            max_texts=0,
            options=[IntegerOption()],
        )
        info = NS(
            key="demo",
            params=params,
            tags={"标签"},
            date_created="2026-01-01T00:00:00Z",
            shortcuts=[NS(pattern="demo", options={"count": 0})],
        )
        self.mg.get_memes.return_value = [NS(info=info)]
        infos = await self.local.get_meme_infos()
        option = infos[0].params.options[0]
        self.assertEqual(
            (option.type, option.default, option.maximum), ("integer", 0, 2)
        )
        self.assertFalse(option.parser_flags["long"])
        self.assertEqual(infos[0].shortcuts[0]["options"], {"count": 0})
        self.api._request = AsyncMock(
            return_value=[{}, infos[0].model_dump(mode="json")]
        )
        self.assertEqual(await self.api.get_meme_infos(), infos)
        with self.assertRaises(APIError):
            client.parse_infos([{"params": None}])

    async def test_generation_does_not_evict_inflight_images(self):
        self.mg.Image = NS
        meme = Mock()
        meme.generate.return_value = b"result"
        self.mg.get_meme = Mock(return_value=meme)
        image = await self.local.upload_image(b"first")
        for _ in range(256):
            await self.local.upload_image(b"other")
        payload = {
            "images": [{"name": "photo", "id": image}],
            "options": {"a": None, "b": False, "c": 0},
        }
        self.assertEqual(await self.local.generate_meme("example", payload), b"result")
        meme.generate.assert_called_once_with(
            [NS(name="photo", data=b"first")], [], {"b": False, "c": 0}
        )
        self.assertIn("a", payload["options"])
        meme.generate.return_value = type(
            "ImageNumberMismatch", (), {"min": 2, "max": 3, "actual": 1}
        )()
        with self.assertRaisesRegex(APIError, "图片数量不符"):
            await self.local.generate_meme("example", payload)

    async def test_all_operations_on_both_backends(self):
        local_id = await self.local.upload_image(b"input")
        operations = {
            "flip_horizontal": {},
            "flip_vertical": {},
            "grayscale": {},
            "invert": {},
            "rotate": {"degrees": 90},
            "resize": {"width": 1, "height": None},
            "crop": {"left": 0, "top": 0, "right": 1, "bottom": 2},
            "merge_horizontal": {},
            "merge_vertical": {},
            "gif_merge": {"duration": 0.1},
            "gif_reverse": {},
            "gif_change_duration": {"duration": 0.2},
            "gif_split": {},
        }
        for operation, options in operations.items():
            with self.subTest(operation=operation):
                many = operation in {"gif_merge", "merge_horizontal", "merge_vertical"}
                split = operation == "gif_split"
                expected = [b"first", b"second", b"first"] if split else b"result"
                fn = Mock(return_value=expected)
                setattr(self.ops, operation, fn)
                args = [local_id] * 3 if many else local_id
                self.assertEqual(
                    await getattr(self.local, operation)(args, **options), expected
                )
                fn.assert_called_once_with(
                    [b"input"] * 3 if many else b"input", **options
                )
                response = (
                    {"image_ids": ["first", "second", "first"]}
                    if split
                    else {"image_id": "result"}
                )
                self.api._request = AsyncMock(return_value=response)
                self.api._read_image = AsyncMock(side_effect=lambda key: key.encode())
                args = ["a"] * 3 if many else "a"
                self.assertEqual(
                    await getattr(self.api, operation)(args, **options), expected
                )
                payload = {"image_ids" if many else "image_id": args, **options}
                self.api._request.assert_awaited_once_with(
                    "POST", f"tools/image_operations/{operation}", json=payload
                )
                self.assertEqual(self.api._read_image.await_count, 2 if split else 1)

    async def test_inspect_and_invalid_operations(self):
        self.ops.inspect = Mock(return_value=NS(width=12, height=24))
        image = await self.local.upload_image(b"photo")
        self.assertEqual((await self.local.inspect_image(image))["width"], 12)
        self.api._request = AsyncMock(return_value={"width": 0})
        with self.assertRaises(APIError):
            await self.api.inspect_image("id")
        for fn, args in [
            ("resize", (None, None)),
            ("rotate", (float("nan"),)),
            ("crop", (0, 0, 0, 0)),
            ("gif_change_duration", (0,)),
        ]:
            with self.assertRaises(APIError):
                await getattr(self.local, fn)(image, *args)

    async def test_http_errors(self):
        response = NS(
            status=500,
            content_type="application/json",
            json=AsyncMock(
                return_value={"code": 570, "data": {"feedback": "请换一张图"}}
            ),
        )
        session = Mock(closed=False, close=AsyncMock())
        session.request.return_value = AsyncMock(
            __aenter__=AsyncMock(return_value=response)
        )
        self.api._session = session
        with self.assertRaisesRegex(APIError, "请换一张图"):
            await self.api.get_meme_preview("key")
        session.request.assert_called_once_with(
            "GET", "https://example.invalid/path/memes/key/preview"
        )
        response.status = 200
        response.json.return_value = {"image_id": "../invalid"}
        with self.assertRaises(APIError):
            await self.api.upload_image(b"test")
        response.json.side_effect = TimeoutError
        with self.assertRaisesRegex(APIError, "超时"):
            await self.api.search_memes("test")

    async def test_timeout_and_close(self):
        started, release = threading.Event(), threading.Event()

        def blocking(*args):
            started.set()
            release.wait(timeout=2)
            return []

        self.mg.search_memes = blocking
        backend = local.LocalMemeClient(timeout=0.05)
        try:
            with self.assertRaisesRegex(APIError, "超时"):
                await backend.search_memes("example")
            self.assertTrue(started.is_set())
            closing = asyncio.create_task(backend.close())
            await asyncio.sleep(0)
            self.assertFalse(closing.done())
        finally:
            release.set()
            await backend.close()
        await closing
        with self.assertRaises(APIError):
            await backend.upload_image(b"photo")
