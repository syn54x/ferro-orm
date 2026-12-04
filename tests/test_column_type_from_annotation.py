"""A column's type is what the field's annotation stores (#1062).

What a validator accepts (``json_schema_input_type``) and what ``Json``
parses from never change it: every declaration of a ``list[str]`` field
below is the JSON column the plain one is, and hydrates as a list (I-2).
"""

import json
import re
from typing import Annotated, Any

import pytest
from pydantic import (
    BeforeValidator,
    Json,
    PlainValidator,
    WrapValidator,
    field_validator,
)

import ferro
from ferro import Field, Model
from ferro.raw import fetch_all

pytestmark = pytest.mark.backend_matrix


def split(value):
    return value.split(",") if isinstance(value, str) else value


def wrap(value, handler):
    return handler(split(value))


class CtControl(Model):
    id: int | None = Field(default=None, primary_key=True)
    tags: Annotated[list[str], BeforeValidator(split)] = []


class CtBefore(Model):
    id: int | None = Field(default=None, primary_key=True)
    tags: Annotated[
        list[str], BeforeValidator(split, json_schema_input_type=str | list[str])
    ] = []


class CtPlain(Model):
    id: int | None = Field(default=None, primary_key=True)
    tags: Annotated[
        list[str], PlainValidator(split, json_schema_input_type=str | list[str])
    ] = []


class CtWrap(Model):
    id: int | None = Field(default=None, primary_key=True)
    tags: Annotated[
        list[str], WrapValidator(wrap, json_schema_input_type=str | list[str])
    ] = []


class CtDecorated(Model):
    id: int | None = Field(default=None, primary_key=True)
    tags: list[str] = []

    @field_validator("tags", mode="before", json_schema_input_type=str | list[str])
    @classmethod
    def _split(cls, value):
        return split(value)


class CtJson(Model):
    id: int | None = Field(default=None, primary_key=True)
    tags: Json[list[str]] = []


class CtPlainNoInput(Model):
    id: int | None = Field(default=None, primary_key=True)
    tags: Annotated[list[str], PlainValidator(split)] = []


class CtNullable(Model):
    id: int | None = Field(default=None, primary_key=True)
    tags: Annotated[
        list[str] | None,
        BeforeValidator(split, json_schema_input_type=str | list[str] | None),
    ] = None


OTHERS = [CtBefore, CtPlain, CtWrap, CtDecorated, CtJson, CtPlainNoInput]
ALL = [CtControl, *OTHERS]


def _built(model):
    return model(tags='["x"]') if model is CtJson else model(tags=["x"])


@pytest.mark.parametrize("model", OTHERS, ids=lambda model: model.__name__)
def test_a_field_has_the_column_spec_of_its_annotation(model):
    spec = model.__ferro_columns__["tags"]
    assert spec.logical_type == "json"
    # `json_adapter` is left out of a spec's equality.
    assert spec == CtControl.__ferro_columns__["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ALL, ids=lambda model: model.__name__)
async def test_a_list_field_is_a_json_column_and_hydrates_as_a_list(
    db_url, db_backend, model
):
    await ferro.connect(db_url, auto_migrate=True)
    built = _built(model)
    async with ferro.engines.session():
        await built.save()
        if db_backend == "postgres":
            [row] = await fetch_all(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                f"AND table_name = '{model.__ferro_table__}' AND column_name = 'tags'"
            )
            assert row["data_type"] == "jsonb"
    async with ferro.engines.session():
        fetched = await model.get(built.id)
    assert fetched.tags == ["x"]
    assert type(fetched.tags) is list
    assert fetched.tags == built.tags


@pytest.mark.asyncio
async def test_a_nullable_list_field_round_trips_none_and_a_list(db_url):
    spec = CtNullable.__ferro_columns__["tags"]
    assert (spec.logical_type, spec.nullable) == ("json", True)
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await CtNullable(id=1, tags=None).save()
        await CtNullable(id=2, tags=["x"]).save()
    async with ferro.engines.session():
        assert (await CtNullable.get(1)).tags is None
        assert (await CtNullable.get(2)).tags == ["x"]


@pytest.mark.asyncio
async def test_alembic_gives_every_declaration_one_type(
    db_url, db_backend, postgres_base_url, db_schema_name
):
    from ferro.migrations import get_metadata

    tables = get_metadata().tables
    types = {repr(tables[model.__ferro_table__].c.tags.type) for model in ALL}
    assert len(types) == 1, types
    if db_backend != "postgres":
        return
    from tests._alembic_harness import autogen_upgrade_code

    await ferro.connect(db_url, auto_migrate=True)
    ferro.reset_engine()
    code = autogen_upgrade_code(postgres_base_url, db_schema_name)
    assert "pass" in code and "op." not in code, code


def test_the_plan_declares_tags_with_one_type(db_backend):
    from ferro._core import _plan_from_ir
    from ferro.ir.compiler import compile_registry_schema_ir

    declared = compile_registry_schema_ir()
    names = {model.__ferro_table__ for model in ALL}
    models = [m for m in declared["payload"]["models"] if m["table_name"] in names]
    target = {**declared, "payload": {**declared["payload"], "models": models}}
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
    creates = [
        statement
        for op in plan["operations"]
        for statement in op["statements"]
        if "CREATE TABLE" in statement
    ]
    assert len(creates) == len(ALL)
    types = {re.search(r'"tags" (\w+)', create).group(1) for create in creates}
    assert len(types) == 1, types


@pytest.mark.asyncio
async def test_a_field_with_no_type_of_its_own_is_still_refused(db_url):
    class CtLoose(Model):
        id: int | None = Field(default=None, primary_key=True)
        payload: Any

    with pytest.raises(Exception, match="column 'payload'.*unknown logical_type"):
        await ferro.connect(db_url, auto_migrate=True)
