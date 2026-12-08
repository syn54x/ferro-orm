"""A model reader's class facts as `ty` types them: every line here type-checks.

Checked by tests/test_static_contracts.py with `ty check`; never run.
"""

from typing import Any, assert_type

from ferro import Field, Model, ModelReader, Read, create_dto
from ferro.dto import DtoKind


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str


def facts(reader: type[ModelReader[Article]]) -> None:
    assert_type(reader.dto_columns, tuple[str, ...])
    assert_type(reader.dto_name, str)
    assert_type(reader.dto_kind, DtoKind)


made = create_dto(
    "ArticleRead", Article, Read(lambda article: (article.id, article.title))
)
assert_type(made, type[ModelReader[Any]])
assert_type(made.dto_columns, tuple[str, ...])
assert_type(made.dto_name, str)


async def read(reader: type[ModelReader[Article]]) -> None:
    rows = await reader.all()
    assert_type(rows, list[ModelReader[Article]])
    row = await reader.get(1)
    assert_type(row, ModelReader[Article])
