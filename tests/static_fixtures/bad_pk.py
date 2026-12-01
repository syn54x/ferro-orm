"""Type-checked (never executed): a `str` key is no `int` foreign-key value.

test_static_contracts.py asserts this file produces exactly one
`invalid-argument-type`, on the last line.
"""

from ferro import Field, Model


class Account(Model):
    id: int | None = Field(default=None, primary_key=True)


class Article(Model[str]):
    slug: str | None = Field(default=None, primary_key=True)


class Note(Model):
    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(foreign_key=Account)


article = Article(slug="s")
Note(account_id=article.pk)
