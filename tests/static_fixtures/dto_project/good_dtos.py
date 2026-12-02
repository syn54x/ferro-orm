"""Type-checked (never executed): generated write and update DTOs in hand-written routes' signatures.

test_static_contracts.py asserts this file produces no error, that the
`reveal_type` of `payload.title` is `str` and that of `update.title` is
`str | None`.
"""

from typing import assert_type, reveal_type

from pydantic import SecretStr

from articles_dtos import ArticleUpdate, ArticleWrite


def create_article(payload: ArticleWrite) -> str:
    reveal_type(payload.title)
    assert_type(payload.token, SecretStr)
    assert_type(payload.tags, list[str])
    assert_type(payload.slug, str)
    return payload.title


def update_article(update: ArticleUpdate) -> str | None:
    reveal_type(update.title)
    assert_type(update.summary, str | None)
    return update.title


create_article(ArticleWrite(title="On sorting", token=SecretStr("t")))
create_article(
    ArticleWrite(title="On sorting", token=SecretStr("t"), tags=["a"], slug="s")
)
update_article(ArticleUpdate())
update_article(ArticleUpdate(title="On sorting", summary=None))
