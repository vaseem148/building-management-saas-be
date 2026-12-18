"""Base Pydantic model for the public API: camelCase JSON, snake_case Python."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel


class ApiModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
        serialize_by_alias=True,
    )


class Page[T](ApiModel):
    items: list[T]
    total: int
    page: int
    page_size: int


class Message(ApiModel):
    message: str
