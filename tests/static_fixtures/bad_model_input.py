"""Constructions and reads the editor flags on a declared write DTO.

Checked by tests/test_static_contracts.py with `ty check`; never run.
"""

from ferro import Field, Model, ModelInput


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""


class ArticleDraft(ModelInput[Article]):
    title: str
    body: str


ArticleDraft(title=5, body="b")  # line 20: invalid-argument-type
ArticleDraft(titel="x", body="b")  # line 21: unknown-argument, missing title
ArticleDraft(title="x")  # line 22: missing body, a declared key left out
ArticleDraft(title="x", body="b").nope  # line 23: unresolved-attribute
