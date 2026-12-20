"""AstrBot 负责补齐分组和默认值，插件只处理业务约束和手工编辑的标量。"""

from sys import maxsize
from urllib.parse import urlsplit


def _api_url(value: str) -> str:
    """地址留空使用本地；不把无效的远程配置静默改成本地运行。"""
    if not isinstance(value, str):
        raise TypeError("basic.api_url 必须是字符串")
    address = value.strip()
    if not address:
        return ""
    try:
        url = urlsplit(address)
        if (
            url.scheme in ("http", "https")
            and url.hostname
            and url.username is None
            and url.port != 0
            and not url.netloc.endswith(":")
            and not any(c in "?#\\" or c.isspace() or ord(c) < 32 for c in address)
        ):
            return address
    except ValueError:
        pass  # 错误里不要回显带有凭据的地址。
    raise ValueError("请填写不含用户信息、查询参数和片段的 HTTP(S) 表情服务地址")


def load_settings(config) -> dict:
    """复用框架已加载的 schema，不再读盘或递归补齐整份配置。"""
    settings = {group: dict(config[group]) for group in config.schema}
    basic = settings["basic"]
    basic["api_url"] = _api_url(basic["api_url"])
    for group, values in settings.items():
        if group == "external_packs" and basic["api_url"]:
            continue
        for key, value in values.items():
            default = config.schema[group]["items"][key]["default"]
            if type(default) is bool:
                if isinstance(value, str):
                    value = {"true": True, "false": False}.get(value.strip().lower())
                values[key] = value if isinstance(value, bool) else default
            elif type(default) is int:
                minimum = 0 if key in ("zip_threshold", "reprompt_threshold") else 1
                if isinstance(value, str):
                    try:
                        value = int(value.strip())
                    except ValueError:
                        value = default
                values[key] = (
                    value
                    if type(value) is int and minimum <= value <= maxsize
                    else default
                )
            elif key == "command_prefix" and not isinstance(value, str):
                values[key] = default
            elif group == "external_packs" and isinstance(default, str):
                if key == "meme_home" and not isinstance(value, str):
                    raise TypeError("external_packs.meme_home 必须是字符串")
                values[key] = value.strip() if isinstance(value, str) else default
    return settings
