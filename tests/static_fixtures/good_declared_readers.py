"""PROTOTYPE proof (#1100): a declared reader is a real type to `ty`."""

from typing import assert_type

from ferro import Field, Model
from ferro.reader import ModelReader


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=80)
    body: str


class ArticleRead(ModelReader[Article]):
    id: int
    title: str


assert_type(ArticleRead.dto_columns, tuple[str, ...])


async def reads() -> list[ArticleRead]:
    rows = await ArticleRead.all()
    assert_type(rows, list[ArticleRead])
    assert_type(rows[0].id, int)
    assert_type(rows[0].title, str)
    first = await ArticleRead.where(lambda article: article.body == "x").first()
    assert_type(first, ArticleRead | None)
    # a filter on a column the reader does not list
    return await ArticleRead.where(lambda article: article.body == "x").all()
