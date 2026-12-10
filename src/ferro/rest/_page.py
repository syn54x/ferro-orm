"""Prototype (#1150): the generic Page and the opaque page cursor."""

import base64
import json
from typing import Any

from pydantic import BaseModel, TypeAdapter
from pydantic_core import to_jsonable_python


class InvalidCursor(Exception):
    """A page cursor that cannot be read, or was made under another sort."""


class Page[R](BaseModel):
    items: list[R]
    next_cursor: str | None


def encode_page_cursor(sort: tuple[str, ...], position: tuple[Any, ...]) -> str:
    raw = json.dumps({"sort": list(sort), "after": to_jsonable_python(list(position))})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_page_cursor(token: str, *, sort: tuple[str, ...], reader: Any) -> tuple[Any, ...]:
    try:
        data = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        made_under, after = tuple(data["sort"]), data["after"]
    except (ValueError, TypeError, KeyError) as error:
        raise InvalidCursor("unreadable page cursor") from error
    if made_under != sort or len(after) != len(sort):
        raise InvalidCursor("page cursor made under another sort")
    fields = reader.model_fields
    return tuple(
        TypeAdapter(fields[key.lstrip("-")].annotation).validate_python(value)
        for key, value in zip(sort, after)
    )
