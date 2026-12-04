"""Models shared by the probes. `python x.py pg` runs on the throwaway Postgres database."""

import logging
import os
import sys
import tempfile
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, Base64Bytes, BaseModel, Json, field_serializer
from pydantic import Field as PField

import ferro
from ferro import Field, Forward, Model, Relation, Reverse

PG = len(sys.argv) > 1 and sys.argv[1] == "pg"
PG_URL = "postgresql://postgres:password@localhost:5432/proto_model_reader"
RUNS = Counter()


def bump(value: str) -> str:
    RUNS["after_validator"] += 1
    return value + "!"


Shout = Annotated[str, AfterValidator(bump)]


class Kind(Enum):
    NEWS = "news"
    ESSAY = "essay"


class Card(BaseModel):
    number: str
    password: str = PField(default="", exclude=True)

    @field_serializer("number")
    def mask(self, value: str) -> str:
        return "****" + value[-4:]


class Author(Model):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    email: str = "x@example.com"

    articles: Relation[list["Article"]] = Reverse("author_id")


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=5)
    views: int = 0
    rating: float = 1.5
    live: bool = True
    created: datetime
    day: date
    price: Decimal
    uid: UUID
    kind: Kind
    avatar: Base64Bytes
    tags: Json[list[str]]
    card: Card
    meta: dict
    labels: list[str]
    shout: Shout
    note: str | None = None
    author_id: int | None = Field(default=None, foreign_key=Author)

    author: Relation[Author | None] = Forward("author_id")


def article(**over):
    values = dict(
        title="short",
        views=7,
        rating=2.25,
        created=datetime(2026, 3, 1, 15, 0, tzinfo=UTC),
        day=date(2026, 3, 1),
        price=Decimal("12.50"),
        uid=UUID("12345678-1234-5678-1234-567812345678"),
        kind=Kind.ESSAY,
        avatar="aGkh",  # b"hi!"
        tags='["a", "b"]',
        card={"number": "4111111111111111", "password": "pw"},
        meta={"k": [1, {"z": None}]},
        labels=["x", "y"],
        shout="hey",
    )
    values.update(over)
    return Article(**values)


class SqlTap(logging.Handler):
    """Collect the statements Ferro logs."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def tap() -> SqlTap:
    handler = SqlTap()
    logger = logging.getLogger("ferro.sql")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    return handler


async def connect(**kwargs):
    if PG:
        url = PG_URL
    else:
        url = "sqlite:" + os.path.join(tempfile.mkdtemp(), "proto.db") + "?mode=rwc"
    await ferro.connect(url, auto_migrate=True, **kwargs)
    return "postgres" if PG else "sqlite"
