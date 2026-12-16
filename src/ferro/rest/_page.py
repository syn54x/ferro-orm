"""The list envelope and the page cursor a list answer gives as `next_cursor`.

A page cursor is base64url of JSON holding the sort the page was made under
and its last row's position. Each position value is dumped to JSON and read
back through a Pydantic adapter of its read DTO field's type, so a datetime,
UUID or Decimal key reads back as the value it was.
"""

import base64
import binascii
import functools
import json
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python

from ferro.reader import ModelReader
from ferro.rest._problems import Problem

R = TypeVar("R")

INVALID_CURSOR = "https://ferro-orm.x54.sh/reference/problems/invalid-cursor/"
"""The type of the problem a cursor the list did not give out answers."""


class Page(BaseModel, Generic[R]):
    """One page of a list route's rows, and the cursor of the next.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Read, create_dto
        from ferro.rest import Resource

        PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
        page = await Resource(Post, read=PostCard).page({}, limit=1)
        assert [card.id for card in page.items] == [1]
        assert isinstance(page.next_cursor, str)
        ```
    """

    items: list[R]
    """The page's rows, in the list's order."""
    next_cursor: str | None
    """The page cursor of the next page, or `None` on the last page: a list route reads it back as `page[after]`, and `page` as `after`."""


def invalid_cursor() -> Problem:
    """The problem a cursor this list did not give out answers."""
    return Problem(
        INVALID_CURSOR,
        "Invalid cursor",
        422,
        "The page[after] cursor is not one this list gave out.",
    )


def encode_page_cursor(sort: tuple[str, ...], position: tuple[Any, ...]) -> str:
    """Write the page cursor of a row's position under a sort.

    `sort` holds read DTO column names in order, a leading `-` for
    descending, the primary key last.
    """
    document = {"sort": list(sort), "position": to_jsonable_python(position)}
    raw = json.dumps(document, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@functools.cache
def _adapter(reader: type[ModelReader[Any]], column: str) -> TypeAdapter[Any]:
    """The adapter that reads a position value back as the reader's field types it."""
    return TypeAdapter(reader.model_fields[column].annotation)


def decode_page_cursor(
    token: str, *, sort: tuple[str, ...], reader: type[ModelReader[Any]]
) -> tuple[Any, ...]:
    """Read a page cursor's position, typed by the reader's fields.

    Raises the invalid-cursor problem (422) for a token that does not decode,
    or whose sort is not `sort`.
    """
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        document = json.loads(raw)
        written, values = document["sort"], document["position"]
    except (binascii.Error, ValueError, TypeError, KeyError):
        raise invalid_cursor() from None
    if (
        written != list(sort)
        or not isinstance(values, list)
        or len(values) != len(sort)
    ):
        raise invalid_cursor()
    try:
        return tuple(
            _adapter(reader, name.removeprefix("-")).validate_json(json.dumps(value))
            for name, value in zip(sort, values, strict=True)
        )
    except ValidationError:
        raise invalid_cursor() from None
