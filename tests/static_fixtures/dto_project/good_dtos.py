"""Type-checked (never executed): generated DTOs in hand-written routes' signatures.

test_static_contracts.py asserts this file produces no error under `ty` and
pyright, that the `reveal_type` of `payload.title` is `str` and that of
`update.title` is `str | None`. The read and update classes print the
`type` alias names `Title` and `Pair`, which the generated file imports from
the models module; each field reads as the type the alias names.
"""

from typing import assert_type, reveal_type

from pydantic import SecretStr

from articles_dtos import ArticleRead, ArticleUpdate, ArticleWrite


def create_article(payload: ArticleWrite) -> str:
    reveal_type(payload.title)
    assert_type(payload.token, SecretStr)
    assert_type(payload.tags, list[str])
    assert_type(payload.slug, str)
    return payload.title


def update_article(update: ArticleUpdate) -> str | None:
    reveal_type(update.title)
    assert_type(update.summary, str | None)
    assert_type(update.labels, tuple[str, str] | None)
    return update.title


def read_article(read: ArticleRead) -> int:
    assert_type(read.id, int)
    assert_type(read.heading, str)
    assert_type(read.labels, tuple[str, str])
    return read.id


create_article(ArticleWrite(title="On sorting", token=SecretStr("t")))
create_article(
    ArticleWrite(title="On sorting", token=SecretStr("t"), tags=["a"], slug="s")
)
update_article(ArticleUpdate())
update_article(ArticleUpdate(title="On sorting", summary=None, labels=("a", "b")))
read_article(ArticleRead(id=1, heading="h", labels=("a", "b")))
