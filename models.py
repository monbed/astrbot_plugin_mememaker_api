"""HTTP JSON 与本地 PyO3 对象共用的表情元数据。"""

from datetime import datetime
from typing import Literal, Self

from pydantic import (
    BaseModel,
    Field,
    NonNegativeInt,
    PositiveInt,
    field_validator,
    model_validator,
)

OptionValue = bool | str | int | float


class BindingModel(BaseModel):
    """PyO3 将绑定类注册在 builtins 下，Pydantic 不会自动抽取它们的属性。"""

    @model_validator(mode="before")
    @classmethod
    def binding_fields(cls, value):
        if isinstance(value, (dict, cls)):
            return value
        return {
            key: getattr(value, key) for key in cls.model_fields if hasattr(value, key)
        }


class ParserFlags(BindingModel):
    short: bool = False
    long: bool = True
    short_aliases: list[str] = Field(default_factory=list)
    long_aliases: list[str] = Field(default_factory=list)


class MemeOption(BaseModel):
    name: str = Field(min_length=1)
    type: Literal["boolean", "string", "integer", "float"]
    default: OptionValue | None = None
    description: str | None = None
    parser_flags: dict[str, bool | list[str]] = Field(default_factory=dict)
    choices: list[str] | None = None
    minimum: float | None = Field(default=None, allow_inf_nan=False)
    maximum: float | None = Field(default=None, allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def from_binding(cls, value):
        """PyO3 用不同的类表达类型，HTTP 用 type 字段。"""
        if isinstance(value, (dict, cls)):
            return value
        kind = type(value).__name__.removesuffix("Option").lower()
        return {
            "type": kind,
            **{
                key: getattr(value, key)
                for key in cls.model_fields
                if hasattr(value, key)
            },
        }

    @field_validator("parser_flags", mode="before")
    @classmethod
    def parse_flags(cls, value):
        return ParserFlags.model_validate(value, from_attributes=True).model_dump()

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        if (
            self.minimum is not None
            and self.maximum is not None
            and self.minimum > self.maximum
        ):
            raise ValueError("选项下限不得大于上限")
        return self


class MemeParams(BindingModel):
    min_images: NonNegativeInt
    max_images: NonNegativeInt
    min_texts: NonNegativeInt
    max_texts: NonNegativeInt
    default_texts: list[str] = Field(default_factory=list)
    options: list[MemeOption] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        if self.min_images > self.max_images or self.min_texts > self.max_texts:
            raise ValueError("表情所需的图片或文字数量范围无效")
        return self


class MemeShortcut(BindingModel):
    pattern: str
    humanized: str | None = None
    names: list[str] = Field(default_factory=list)
    texts: list[str] = Field(default_factory=list)
    options: dict[str, OptionValue] = Field(default_factory=dict)


class MemeInfo(BindingModel):
    key: str
    params: MemeParams
    keywords: list[str] = Field(default_factory=list)
    shortcuts: list[dict] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    date_created: datetime

    @field_validator("shortcuts", mode="before")
    @classmethod
    def parse_shortcuts(cls, value):
        return [
            MemeShortcut.model_validate(item, from_attributes=True).model_dump()
            for item in value
        ]


class ImageInfo(BindingModel):
    width: PositiveInt
    height: PositiveInt
    is_multi_frame: bool = False
    frame_count: NonNegativeInt | None = None
    average_duration: float | None = Field(default=None, ge=0, allow_inf_nan=False)
