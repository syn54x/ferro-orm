"""An aliased field's column is named after the field, never the alias (#1056).

An alias is what Pydantic means by one: the constructor keyword and the key
of ``model_dump(by_alias=True)``. The column, the write, the query and the
hydrated instance all use the field name.
"""

import json

import pytest
from pydantic import ConfigDict, ValidationError
from pydantic.alias_generators import to_camel

import ferro
from ferro import Field, Model, UniqueViolationError
from ferro.raw import fetch_all

pytestmark = pytest.mark.backend_matrix


class AfAlias(Model):
    id: int | None = Field(default=None, primary_key=True)
    token: str = Field(alias="tok")


class AfValidationAlias(Model):
    id: int | None = Field(default=None, primary_key=True)
    token: str = Field(validation_alias="tok")


class AfSerializationAlias(Model):
    id: int | None = Field(default=None, primary_key=True)
    token: str = Field(serialization_alias="tok")


class AfCamel(Model):
    model_config = ConfigDict(alias_generator=to_camel)

    id: int | None = Field(default=None, primary_key=True)
    full_name: str


class AfAccount(Model):
    id: int | None = Field(default=None, primary_key=True)
    token: str = Field(alias="tok", unique=True)


async def _live_columns(table: str, backend: str) -> set[str]:
    if backend == "sqlite":
        return {row["name"] for row in await fetch_all(f'PRAGMA table_info("{table}")')}
    rows = await fetch_all(
        "SELECT column_name FROM information_schema.columns "
        f"WHERE table_schema = current_schema() AND table_name = '{table}'"
    )
    return {row["column_name"] for row in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "field", "built_with"),
    [
        (AfAlias, "token", {"tok": "abc"}),
        (AfValidationAlias, "token", {"tok": "abc"}),
        (AfSerializationAlias, "token", {"token": "abc"}),
        (AfCamel, "full_name", {"fullName": "abc"}),
    ],
    ids=["alias", "validation-alias", "serialization-alias", "alias-generator"],
)
async def test_an_aliased_field_saves_fetches_and_filters_by_its_field_name(
    db_url, db_backend, model, field, built_with
):
    assert list(model.__ferro_columns__) == ["id", field]
    await ferro.connect(db_url, auto_migrate=True)
    built = model(**built_with)
    async with ferro.engines.session():
        await built.save()
        assert await _live_columns(model.__ferro_table__, db_backend) == {"id", field}
    async with ferro.engines.session():
        fetched = await model.get(built.id)
        filtered = await model.where(lambda row: getattr(row, field) == "abc").all()
    assert fetched == built
    assert filtered == [built]
    assert list(fetched.model_dump()) == ["id", field]


@pytest.mark.asyncio
async def test_an_aliased_field_keeps_its_unique_constraint(db_url):
    assert AfAccount.__ferro_columns__["token"].unique
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await AfAccount(tok="abc").save()
        with pytest.raises(UniqueViolationError):
            await AfAccount(tok="abc").save()


def test_the_alias_stays_what_pydantic_means_by_it():
    account = AfAccount(tok="abc")
    with pytest.raises(ValidationError):
        AfAccount(token="abc")
    assert account.model_dump(by_alias=True) == {"id": None, "tok": "abc"}


@pytest.mark.asyncio
async def test_alembic_metadata_names_the_column_after_the_field(
    db_url, db_backend, postgres_base_url, db_schema_name
):
    from ferro.migrations import get_metadata

    table = get_metadata().tables["afaccount"]
    assert [column.name for column in table.columns] == ["id", "token"]
    if db_backend != "postgres":
        return
    from tests._alembic_harness import autogen_upgrade_code

    await ferro.connect(db_url, auto_migrate=True)
    ferro.reset_engine()
    code = autogen_upgrade_code(postgres_base_url, db_schema_name)
    assert "pass" in code and "op." not in code, code


def test_the_plan_creates_the_field_named_column(db_backend):
    from ferro._core import _plan_from_ir
    from ferro.ir.compiler import compile_registry_schema_ir

    declared = compile_registry_schema_ir()
    account = [
        model
        for model in declared["payload"]["models"]
        if model["table_name"] == "afaccount"
    ]
    target = {**declared, "payload": {**declared["payload"], "models": account}}
    empty = {**declared, "payload": {**declared["payload"], "models": []}}
    plan = json.loads(
        _plan_from_ir(
            json.dumps(empty),
            json.dumps(target),
            db_backend,
            json.dumps({"destructive": False}),
            True,
        )
    )
    statements = [s for op in plan["operations"] for s in op["statements"]]
    create = next(s for s in statements if "TABLE" in s and '"afaccount" (' in s)
    assert '"token"' in create
    assert not any('"tok"' in statement for statement in statements)
