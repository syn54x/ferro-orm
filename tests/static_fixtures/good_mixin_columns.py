"""Type-checked (never executed): a column from a `pydantic.BaseModel` mixin is a constructor keyword.

test_static_contracts.py asserts this file produces no diagnostics. The
Models and fields guide teaches a `BaseModel` mixin for sharing columns
because a type checker sees its fields as the model's constructor
parameters; a plain class's fields it reports as `unknown-argument`.
"""

from datetime import UTC, datetime
from typing import assert_type

from pydantic import BaseModel

from ferro import Field, Model


class Stamped(BaseModel):
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC), index=True)


class Entry(Stamped, Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str


entry = Entry(title="x", created_at=datetime(2026, 12, 1, tzinfo=UTC))
assert_type(entry.created_at, datetime)
Entry(title="x")  # the mixin's default covers the column
