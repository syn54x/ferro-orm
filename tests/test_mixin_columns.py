"""A ``pydantic.BaseModel`` mixin shares columns between models, as the Models
and fields guide teaches ("Sharing columns between models"): each model gets
the mixin's columns in its own table, and the mixin gets no table.
"""

from datetime import UTC, datetime

import pytest
from pydantic import BaseModel

import ferro
from ferro import Field, Model, connect, fetch_all

pytestmark = [pytest.mark.backend_matrix, pytest.mark.asyncio]


async def _columns_by_table(db_url: str) -> dict[str, set[str]]:
    if db_url.startswith("sqlite"):
        rows = await fetch_all(
            "SELECT m.name AS table_name, p.name AS column_name"
            " FROM sqlite_master AS m JOIN pragma_table_info(m.name) AS p"
            " WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite_%'"
        )
    else:
        rows = await fetch_all(
            "SELECT table_name, column_name FROM information_schema.columns"
            " WHERE table_schema = current_schema()"
        )
    tables: dict[str, set[str]] = {}
    for row in rows:
        tables.setdefault(row["table_name"], set()).add(row["column_name"])
    return tables


async def test_a_mixin_gets_no_table(db_url):
    class Stamped(BaseModel):
        created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    class Feedback(Stamped, Model):
        id: int | None = Field(default=None, primary_key=True)
        body: str

    class Ticket(Stamped, Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str

    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        tables = await _columns_by_table(db_url)

    # Other tests' models may share this worker's registry, so read only ours.
    assert tables["feedback"] == {"created_at", "id", "body"}
    assert tables["ticket"] == {"created_at", "id", "title"}
    assert "stamped" not in tables
