"""A declared update DTO, built by keyword: every line here type-checks.

Its constructor is untyped, `(**values: Any)`, since a partial body is the
usual one. Checked by tests/test_static_contracts.py with `ty check`; never run.
"""

from typing import Literal, assert_type

from ferro import Field, Model, ModelUpdate


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    summary: str | None = None


class ArticleEdit(ModelUpdate[Article]):
    title: str
    summary: str | None


row = Article(id=1, title="Notes")
ArticleEdit(summary=None)
ArticleEdit()
assert_type(ArticleEdit(title="x"), ArticleEdit)
body = ArticleEdit(title="x")
assert_type(body.update_instance(row), frozenset[str])
assert_type(ArticleEdit.dto_columns, tuple[str, ...])
assert_type(ArticleEdit.dto_kind, Literal["write", "update"])
assert_type(ArticleEdit.dto_model, type[Model])
