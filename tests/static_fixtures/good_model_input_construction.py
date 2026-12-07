"""PROTOTYPE (Epic #1074): a declared write DTO constructed by keyword, typed.

Checked by tests/test_model_input_class.py with `ty check`; never run.
"""

from typing import Any, assert_type

from ferro import Field, Model
from ferro.model_input import ModelInput


class TcArticle(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    owner_id: int = 0


class TcArticleCreate(ModelInput[TcArticle]):
    title: str
    body: str


body = TcArticleCreate(title="Hi", body="b")
assert_type(body, TcArticleCreate)
assert_type(body.create_instance(owner_id=1), TcArticle)
assert_type(TcArticleCreate.dto_columns, tuple[str, ...])
values: dict[str, Any] = {"title": "Hi"}  # a body bound from a mapping
TcArticleCreate(**values)
