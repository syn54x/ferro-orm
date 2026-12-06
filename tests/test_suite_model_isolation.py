"""A test's database holds its own module's models and no other test module's.

Run with all of ``tests`` collected: an xdist worker imports every test
module, and that is when another module's models could reach this one.
"""

import sqlite3

import pytest

from ferro import Field, Model, connect, reset_engine
from ferro.registry import REGISTRY
from tests.conftest import _connect_postgres_admin
from tests.test_secret_fields import SFSerialized

pytestmark = [pytest.mark.backend_matrix, pytest.mark.asyncio]


class SuiteIsolationLamp(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str


def table_names(db_url, postgres_base_url, db_schema_name) -> list[str]:
    """The tables of the test's database, read from its catalog."""
    if db_schema_name is None:
        path = db_url.removeprefix("sqlite:").split("?")[0]
        with sqlite3.connect(path) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
    else:
        with _connect_postgres_admin(postgres_base_url) as conn:
            rows = conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = %s",
                (db_schema_name,),
            ).fetchall()
    return sorted(name for (name,) in rows)


async def test_a_test_database_holds_only_its_own_modules_models(
    db_url, postgres_base_url, db_schema_name
):
    await connect(db_url, auto_migrate=True)
    reset_engine()

    assert table_names(db_url, postgres_base_url, db_schema_name) == [
        SFSerialized.__name__.lower(),
        "suiteisolationlamp",
    ]


async def test_a_model_declared_in_the_test_gets_its_table_too(
    db_url, postgres_base_url, db_schema_name
):
    class SuiteIsolationShade(Model):
        id: int | None = Field(default=None, primary_key=True)
        width: int

    await connect(db_url, auto_migrate=True)
    reset_engine()

    assert table_names(db_url, postgres_base_url, db_schema_name) == [
        "sfserialized",
        "suiteisolationlamp",
        "suiteisolationshade",
    ]


async def test_another_modules_models_are_registered_only_when_imported(db_url):
    from_secret_fields = [
        identity
        for identity in REGISTRY.models()
        if identity.startswith("tests.test_secret_fields.")
    ]

    assert from_secret_fields == ["tests.test_secret_fields.SFSerialized"]
