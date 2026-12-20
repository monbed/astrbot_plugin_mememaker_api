from argparse import ArgumentParser


class ArgParseError(Exception):
    """参数解析错误。"""


class APIError(Exception):
    """可直接向用户展示的后端错误。"""


class NoExitArgumentParser(ArgumentParser):
    """解析失败时交由指令处理器回复，不退出进程。"""

    def error(self, message: str):
        raise ArgParseError(message)


# meme-generator-server 的 ErrorResponse.code 对应 PyO3 的同名错误对象。
_SERVER_ERRORS = {
    510: "ImageDecodeError",
    520: "ImageEncodeError",
    530: "ImageAssetMissing",
    540: "DeserializeError",
    550: "ImageNumberMismatch",
    551: "TextNumberMismatch",
    560: "TextOverLength",
    570: "MemeFeedback",
}


def backend_error(error: object, fallback: str) -> APIError:
    """只取已知业务字段，避免向聊天回显远程响应正文或本地文件路径。"""
    if isinstance(error, dict):
        code, data = error.get("code"), error.get("data")
        if not isinstance(code, int) or not isinstance(data, dict):
            return APIError(fallback)
        kind = _SERVER_ERRORS.get(code)
        get = data.get
    else:
        kind = type(error).__name__

        def get(key):
            return getattr(error, key, None)

    if kind == "MemeFeedback" and isinstance(get("feedback"), str):
        return APIError(get("feedback"))
    if kind in ("ImageNumberMismatch", "TextNumberMismatch"):
        minimum, maximum, actual = get("min"), get("max"), get("actual")
        if all(isinstance(value, int) for value in (minimum, maximum, actual)):
            label, unit = (
                ("图片", "张") if kind == "ImageNumberMismatch" else ("文字", "段")
            )
            return APIError(
                f"{label}数量不符：需要 {minimum}~{maximum} {unit}，实际提供 {actual} {unit}"
            )
    return APIError(
        {
            "ImageDecodeError": "无法读取图片，请检查图片格式",
            "ImageEncodeError": "图片编码失败",
            "ImageAssetMissing": "缺少表情素材，请检查资源是否完整",
            "DeserializeError": "表情选项格式有误",
            "TextOverLength": "输入文字过长",
        }.get(kind, fallback)
    )
