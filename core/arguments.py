"""从同一份后端选项定义生成帮助文本和制作参数。"""

import math
import re
import shlex
from argparse import SUPPRESS

from ..exceptions import ArgParseError, NoExitArgumentParser
from ..models import MemeOption, OptionValue


def option_flags(option: MemeOption) -> list[str]:
    """按模板声明区分长选项和短选项，包括中文别名。"""
    spec = option.parser_flags
    flags = []
    if spec.get("long", True):
        flags.append(f"--{option.name}")
    if spec.get("short"):
        flags.append(f"-{option.name[0]}")
    flags.extend(f"--{alias}" for alias in spec.get("long_aliases", []) if alias)
    flags.extend(f"-{alias}" for alias in spec.get("short_aliases", []) if alias)
    return list(dict.fromkeys(flags))


def split_text(text: str) -> list[str]:
    """支持引号包裹多词；正文中的单个撇号不应导致制作失败。"""
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _convert(option: MemeOption, value: OptionValue) -> OptionValue:
    """快捷指令捕获的值也必须转换为后端声明的类型。"""
    try:
        if option.type == "boolean":
            return {"true": True, "false": False, "1": True, "0": False}[
                str(value).lower()
            ]
        if option.type == "string":
            if option.choices and value not in option.choices:
                raise ArgParseError(
                    f"{option.name} 可选值：{'、'.join(option.choices)}"
                )
            return str(value)
        number = int(value) if option.type == "integer" else float(value)
        if not math.isfinite(number):
            raise ValueError
    except (ValueError, KeyError, OverflowError) as exc:
        raise ArgParseError(f"{option.name} 需要 {option.type} 类型的值") from exc
    if option.minimum is not None and number < option.minimum:
        raise ArgParseError(f"{option.name} 不能小于 {option.minimum:g}")
    if option.maximum is not None and number > option.maximum:
        raise ArgParseError(f"{option.name} 不能大于 {option.maximum:g}")
    return number


def parse_arguments(
    tokens: list[str],
    options: list[MemeOption],
    presets: dict[str, OptionValue] | None = None,
) -> tuple[list[str], dict[str, OptionValue]]:
    """只识别当前模板声明的开关；优先级为显式输入 > 快捷指令 > 默认值。"""
    values = {opt.name: opt.default for opt in options if opt.default is not None}
    values.update(presets or {})
    texts = tokens
    if options and any(token.startswith("-") for token in tokens):
        parser = NoExitArgumentParser(
            add_help=False, allow_abbrev=False, argument_default=SUPPRESS
        )
        registered = set()
        for opt in options:
            flags = [flag for flag in option_flags(opt) if flag not in registered]
            if flags:
                action = "store_true" if opt.type == "boolean" else "store"
                parser.add_argument(*flags, dest=opt.name, action=action)
                registered.update(flags)
        explicit, texts = parser.parse_known_args(tokens)
        values.update(vars(explicit))
    for opt in options:
        if opt.name in values:
            values[opt.name] = _convert(opt, values[opt.name])
    return list(texts), values


def expand_shortcut(
    shortcut: dict, match: re.Match[str]
) -> tuple[list[str], list[str], dict]:
    """按名称或编号引用捕获组，不解释属性访问、格式宽度等格式化表达式。"""

    def expand(template):
        if not isinstance(template, str):
            return template

        def replace(token):
            key = token[1]
            try:
                return match.group(int(key) if key.isdecimal() else key) or ""
            except (IndexError, ValueError) as exc:
                raise ArgParseError("快捷指令引用了不存在的捕获组") from exc

        return re.sub(r"\{(\w+)\}", replace, template)

    return (
        [expand(text) for text in shortcut.get("texts", [])],
        [expand(name) for name in shortcut.get("names", [])],
        {key: expand(value) for key, value in shortcut.get("options", {}).items()},
    )
