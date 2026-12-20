"""验证真实 PyO3 绑定；使用空目录，不下载素材或加载用户的第三方表情库。"""

import io
import os
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from PIL import Image
from support import load_plugin_module


class NativeTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_metadata_and_images(self):
        root = Path.cwd() / f".native-{uuid4().hex}"
        root.mkdir()
        self.addCleanup(shutil.rmtree, root)
        self.enterContext(patch.dict(os.environ, MEME_HOME=str(root)))
        backend = load_plugin_module("local_client").LocalMemeClient()
        self.addAsyncCleanup(backend.close)
        infos = await backend.get_meme_infos()
        import meme_generator as mg

        self.assertEqual(
            {item.key for item in infos}, {m.info.key for m in mg.get_memes()}
        )
        self.assertTrue(any(m.params.options for m in infos))
        self.assertTrue(any(m.shortcuts for m in infos))
        ids = []
        for color in ("red", "blue"):
            buf = io.BytesIO()
            Image.new("RGB", (8, 8), color).save(buf, "PNG")
            ids.append(await backend.upload_image(buf.getvalue()))
        photo = ids[0]
        gif = await backend.upload_image(await backend.gif_merge(ids, 0.1))
        self.assertEqual((await backend.inspect_image(gif))["frame_count"], 2)
        self.assertEqual(len(await backend.gif_split(gif)), 2)
        operations = {
            "flip_horizontal": (photo,),
            "flip_vertical": (photo,),
            "grayscale": (photo,),
            "invert": (photo,),
            "rotate": (photo, 90),
            "resize": (photo, 10, None),
            "crop": (photo, 1, 1, 5, 5),
            "merge_horizontal": (ids,),
            "merge_vertical": (ids,),
            "gif_change_duration": (gif, 0.05),
            "gif_reverse": (gif,),
        }
        for name, args in operations.items():
            with self.subTest(operation=name):
                result = await getattr(backend, name)(*args)
                with Image.open(io.BytesIO(result)) as image:
                    image.verify()
