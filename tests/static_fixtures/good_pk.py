"""Type-checked (never executed): `instance.pk` reads as the key's own type, never `None`.

test_static_contracts.py asserts this file produces no error and that the
`reveal_type` of the unstated `code` key is `Any`. A checker finds the type
from a field named `id`, and otherwise from the type stated on the class,
`class Article(Model[str])`.
"""

import uuid
from datetime import UTC, datetime
from typing import assert_type, reveal_type

from pydantic import BaseModel

from ferro import Field, Model


class Account(Model):
    id: int | None = Field(default=None, primary_key=True)
    name: str


class Token(Model):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)


class Article(Model[str]):
    slug: str | None = Field(default=None, primary_key=True)
    title: str


class Sub(Article):
    extra: str = ""


class Clash(Model[str]):
    slug: str | None = Field(default=None, primary_key=True)
    id: int | None = None


class Legacy(Model):
    code: str | None = Field(default=None, primary_key=True)


class Note(Model):
    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(foreign_key=Account)


class Stamped(BaseModel):
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class Entry(Stamped, Model[str]):
    slug: str | None = Field(default=None, primary_key=True)


def describe(instance: Model) -> str:
    return type(instance).__name__


def names(models: list[type[Model]]) -> list[str]:
    return [model.__name__ for model in models]


# A bare `Model` annotation takes every model, stated or not.
describe(Article(title="t"))
names([Account, Article])

ada = Account(name="ada")
assert_type(ada.pk, int)
assert_type(Token().pk, uuid.UUID)
assert_type(Article(title="t").pk, str)
assert_type(Sub(title="t").pk, str)
assert_type(Clash().pk, str)
reveal_type(Legacy().pk)

Note(account_id=ada.pk)

entry = Entry(slug="s", created_at=datetime(2026, 12, 1, tzinfo=UTC))
assert_type(entry.pk, str)
assert_type(entry.created_at, datetime)
