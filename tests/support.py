"""在独立的模块名下加载插件，离线测试不启动 AstrBot 或连接平台。"""

import importlib
import json
import logging
import sys
from copy import deepcopy
from pathlib import Path
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))


class TestConfig(dict):
    schema = SCHEMA


def plugin_config(**groups):
    """模拟 AstrBot 按插件 schema 补齐默认值，每个实例独立持有仓库列表。"""
    config = {
        name: {key: deepcopy(item["default"]) for key, item in group["items"].items()}
        for name, group in SCHEMA.items()
    }
    for name, options in groups.items():
        config[name].update(options)
    return TestConfig(config)


class Star:
    def __init__(self, context):
        self.context = context


class Component(SimpleNamespace):
    def __init__(self, text="", **kwargs):
        super().__init__(text=text, **kwargs)


class Image(Component):
    @classmethod
    def fromBytes(cls, data):
        return cls(data=data)

    @classmethod
    def fromFileSystem(cls, path):
        return cls(file=path)


class MessageChain:
    def __init__(self, chain=None):
        self.chain = chain or []

    def message(self, text):
        self.chain.append(components.Plain(text))
        return self


def _module(name, **attributes):
    module = ModuleType(name)
    vars(module).update(attributes)
    return module


components = _module("astrbot.api.message_components", Image=Image)
for name in ("Plain", "At", "AtAll", "Reply", "Node", "Nodes", "File", "Face"):
    setattr(components, name, type(name, (Component,), {}))

filters = _module(
    "astrbot.api.event.filter",
    EventMessageType=SimpleNamespace(ALL=object()),
    event_message_type=lambda *args, **kwargs: lambda handler: handler,
)
events = _module(
    "astrbot.api.event",
    filter=filters,
    AstrMessageEvent=object,
    MessageChain=MessageChain,
    MessageEventResult=MessageChain,
)
star = _module(
    "astrbot.api.star", Star=Star, Context=object, StarTools=SimpleNamespace()
)
api = _module(
    "astrbot.api",
    logger=logging.getLogger("mememaker.test"),
    AstrBotConfig=dict,
    message_components=components,
    event=events,
    star=star,
)
framework = (_module("astrbot", api=api), api, events, filters, components, star)
package = _module("_mememaker_test", __path__=[str(ROOT)])
sys.modules[package.__name__] = package


def load_plugin_module(name):
    """只在导入时模拟框架；保留插件模块以便不同测试共享同一套类型。"""
    saved = {m.__name__: sys.modules.get(m.__name__) for m in framework}
    try:
        sys.modules.update({m.__name__: m for m in framework})
        return importlib.import_module(f"{package.__name__}.{name}")
    finally:
        for key, previous in saved.items():
            if previous is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = previous
