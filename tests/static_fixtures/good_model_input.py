"""A declared write DTO, built by keyword: every line here type-checks.

Checked by tests/test_static_contracts.py with `ty check`; never run.
"""

from typing import Any, Literal, assert_type

from ferro import Field, Model, ModelInput


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=80)
    body: str = ""
    owner_id: int = 0


class ArticleDraft(ModelInput[Article]):
    title: str
    body: str


body = ArticleDraft(title="Hi", body="b")
assert_type(body, ArticleDraft)
assert_type(body.create_instance(owner_id=1), Article)
assert_type(body.as_builtins(), dict[str, Any])
assert_type(ArticleDraft.dto_columns, tuple[str, ...])
assert_type(ArticleDraft.dto_name, str)
assert_type(ArticleDraft.dto_kind, Literal["write", "update"])
assert_type(ArticleDraft.dto_model, type[Model])
values: dict[str, Any] = {"title": "Hi"}  # a body bound from a mapping
assert_type(ArticleDraft(**values), ArticleDraft)
# The known limit: the editor types a field read as its annotation, and only
# the run time refuses it.
assert_type(body.title, str)
