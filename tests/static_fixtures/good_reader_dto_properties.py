"""PROTOTYPE proof (#1098): `ty` types a reader's metaclass properties."""

from typing import assert_type

from ferro import Field, Model
from ferro.reader import ModelReader


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str


class ArticleRead(ModelReader, of=Article):
    id: int
    title: str


assert_type(ArticleRead.dto_columns, tuple[str, ...])
assert_type(ArticleRead.dto_name, str)
