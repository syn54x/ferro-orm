"""Type-checked (never executed): a generated write DTO in a hand-written route's signature.

test_static_contracts.py asserts this file produces no error and that the
`reveal_type` of `payload.title` is `str`.
"""

from typing import assert_type, reveal_type

from pydantic import SecretStr

from articles_dtos import ArticleWrite


def create_article(payload: ArticleWrite) -> str:
    reveal_type(payload.title)
    assert_type(payload.token, SecretStr)
    assert_type(payload.tags, list[str])
    assert_type(payload.slug, str)
    return payload.title


create_article(ArticleWrite(title="On sorting", token=SecretStr("t")))
create_article(
    ArticleWrite(title="On sorting", token=SecretStr("t"), tags=["a"], slug="s")
)
