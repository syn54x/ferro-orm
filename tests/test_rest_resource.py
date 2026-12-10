"""Proof prototype for #1150: the page cursor seam.

Claim: a page cursor is opaque to the client and carries the sort order it was
made under, so `Resource.page` hands the next page from it, and a cursor read
under a different sort is refused as an invalid cursor. The far side (#1151's
sort parsing) is stubbed by passing the sort tuple straight to the decoder.
"""

import datetime
from typing import Any

import pytest

import ferro
import ferro.rest as rest
from ferro import Field, Model, Read

pytestmark = pytest.mark.backend_matrix


def _piece(name: str) -> Any:
    found = getattr(rest, name, None)
    assert found is not None, f"ferro.rest has no {name}: the page cursor seam is missing"
    return found


def _models() -> Any:
    class CursorArticle(Model):
        __ferro_dtos__ = {
            "CursorArticleCard": Read(
                lambda cursor_article: (
                    cursor_article.id,
                    cursor_article.title,
                    cursor_article.published_at,
                )
            ),
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str
        published_at: datetime.datetime

    return CursorArticle


@pytest.mark.asyncio
async def test_a_page_cursor_hands_the_next_page_and_carries_its_sort(db_url):
    Resource = _piece("Resource")
    InvalidCursor = _piece("InvalidCursor")
    decode = _piece("decode_page_cursor")
    encode = _piece("encode_page_cursor")

    CursorArticle = _models()
    card = CursorArticle.dtos()["CursorArticleCard"]
    at = datetime.datetime(2026, 3, 1, 15, 0, tzinfo=datetime.UTC)
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        for title in ("one", "two", "three"):
            await CursorArticle(title=title, published_at=at).save()
        articles = Resource(CursorArticle, read=card)

        first = await articles.page({}, limit=2)
        second = await articles.page({}, limit=2, cursor=first.next_cursor)

    assert [row.id for row in first.items] == [1, 2]
    assert isinstance(first.next_cursor, str)
    assert [row.id for row in second.items] == [3]
    assert second.next_cursor is None

    # The cursor carries its sort: read under another one, it is refused.
    with pytest.raises(InvalidCursor):
        decode(first.next_cursor, sort=("-title", "id"), reader=card)
    with pytest.raises(InvalidCursor):
        decode("not a cursor", sort=("id",), reader=card)

    # A typed position (#1151 sorts by any read DTO column) reads back typed.
    token = encode(("published_at", "id"), (at, 2))
    assert decode(token, sort=("published_at", "id"), reader=card) == (at, 2)
