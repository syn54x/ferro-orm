"""A column's type is what the field's annotation stores (#1062).

What a validator accepts (``json_schema_input_type``) and what ``Json``
parses from never change it: every declaration of a ``list[str]`` field
below is the JSON column the plain one is, and hydrates as a list (I-2).
"""

import json
import re
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

import pytest
from annotated_types import Ge
from pydantic import (
    UUID1,
    UUID3,
    UUID4,
    UUID5,
    UUID6,
    UUID7,
    UUID8,
    BaseModel,
    BeforeValidator,
    GetPydanticSchema,
    Json,
    PlainSerializer,
    PlainValidator,
    WithJsonSchema,
    WrapValidator,
    field_validator,
)
from pydantic_core import core_schema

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


class CtNested(Model):
    """The validator sits inside the union, where Pydantic leaves it."""

    id: int | None = Field(default=None, primary_key=True)
    tags: (
        Annotated[
            list[str], BeforeValidator(split, json_schema_input_type=str | list[str])
        ]
        | None
    ) = None


class CtShade(BaseModel):
    width: int


class CtJsonNullable(Model):
    id: int | None = Field(default=None, primary_key=True)
    shades: Json[list[CtShade]] | None = None


class Cents:
    """A class Pydantic has no schema for: its metadata is its definition."""

    def __init__(self, amount: int) -> None:
        self.amount = amount


CentsColumn = Annotated[
    Cents,
    PlainValidator(lambda v: v if isinstance(v, Cents) else Cents(v)),
    PlainSerializer(lambda cents: cents.amount, return_type=int),
    WithJsonSchema({"type": "integer"}),
]


class CtWallet(Model):
    id: int | None = Field(default=None, primary_key=True)
    balance: CentsColumn
    reserve: CentsColumn | None = None
    label: Annotated[Any, GetPydanticSchema(lambda _, __: core_schema.str_schema())]


class CtSeen(Model):
    id: int | None = Field(default=None, primary_key=True)
    seen: (
        Annotated[datetime, BeforeValidator(lambda v: v, json_schema_input_type=str)]
        | None
    ) = None


class CtUuid(Model):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    batch: UUID | None = None


# Pydantic's UUID version aliases, each with the version its values carry.
UUID_VERSIONS = {UUID1: 1, UUID3: 3, UUID4: 4, UUID5: 5, UUID6: 6, UUID7: 7, UUID8: 8}


def _uuid(version):
    """A random UUID of the given version."""
    digits = uuid4().hex
    return UUID(digits[:12] + str(version) + digits[13:])


def _create_table(model, backend):
    """The CREATE TABLE the planner renders for `model`, its name left out."""
    from ferro._core import _plan_from_ir
    from ferro.ir.compiler import compile_registry_schema_ir

    declared = compile_registry_schema_ir()
    table = model.__ferro_table__
    models = [m for m in declared["payload"]["models"] if m["table_name"] == table]
    target = {**declared, "payload": {**declared["payload"], "models": models}}
    empty = {**declared, "payload": {**declared["payload"], "models": []}}
    plan = json.loads(
        _plan_from_ir(
            json.dumps(empty),
            json.dumps(target),
            backend,
            json.dumps({"destructive": False}),
            True,
        )
    )
    [create] = [
        statement
        for op in plan["operations"]
        for statement in op["statements"]
        if "CREATE TABLE" in statement
    ]
    return create.replace(f'"{table}"', '"t"')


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
async def test_a_nullable_json_field_of_models_reads_back_the_models(db_url):
    assert CtJsonNullable.__ferro_columns__["shades"].logical_type == "json"
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await CtJsonNullable(id=1, shades='[{"width": 2}]').save()
        await CtJsonNullable(id=2).save()
    async with ferro.engines.session():
        assert (await CtJsonNullable.get(1)).shades == [CtShade(width=2)]
        assert (await CtJsonNullable.get(2)).shades is None


@pytest.mark.asyncio
async def test_a_validator_inside_a_union_does_not_change_the_column(db_url):
    spec = CtNested.__ferro_columns__["tags"]
    assert (spec.logical_type, spec.nullable) == ("json", True)
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await CtNested(id=1, tags="x,y").save()
    async with ferro.engines.session():
        assert (await CtNested.get(1)).tags == ["x", "y"]


@pytest.mark.asyncio
async def test_a_type_defined_by_its_metadata_keeps_the_schema_it_declares(db_url):
    """An annotation with no type of its own leaves the column to the field's
    schema, the only place that type is written."""
    columns = CtWallet.__ferro_columns__
    assert columns["balance"].logical_type == "integer"
    assert columns["reserve"].logical_type == "integer"
    assert columns["label"].logical_type == "string"
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await CtWallet(id=1, balance=Cents(250), label="main").save()
        [row] = await fetch_all('SELECT "balance", "reserve", "label" FROM "ctwallet"')
    assert (row["balance"], row["reserve"], row["label"]) == (250, None, "main")


@pytest.mark.asyncio
async def test_a_validator_inside_a_union_keeps_a_datetime_column(db_url):
    assert CtSeen.__ferro_columns__["seen"].logical_type == "datetime"
    await ferro.connect(db_url, auto_migrate=True)
    built = CtSeen(id=1, seen=datetime(2026, 3, 1, 15, 0, tzinfo=UTC))
    async with ferro.engines.session():
        await built.save()
    async with ferro.engines.session():
        assert (await CtSeen.get(1)).seen == built.seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "alias", UUID_VERSIONS, ids=lambda alias: f"UUID{UUID_VERSIONS[alias]}"
)
async def test_a_uuid_version_field_is_the_column_a_uuid_field_is(
    db_url, db_backend, alias
):
    """The version is what the field accepts; the column stores a UUID."""
    version = UUID_VERSIONS[alias]

    class CtVersioned(Model):
        id: alias = Field(default_factory=lambda: _uuid(version), primary_key=True)
        batch: alias | None = None

    columns = CtVersioned.__ferro_columns__
    assert columns["id"].logical_type == columns["batch"].logical_type == "uuid"
    assert _create_table(CtVersioned, db_backend) == _create_table(CtUuid, db_backend)
    await ferro.connect(db_url, auto_migrate=True)
    built = CtVersioned(batch=_uuid(version))
    async with ferro.engines.session():
        await built.save()
    async with ferro.engines.session():
        fetched = await CtVersioned.get(built.id)
    assert (type(fetched.id), type(fetched.batch)) == (UUID, UUID)
    assert fetched.model_dump() == built.model_dump()


@pytest.mark.asyncio
async def test_a_uuid_foreign_key_to_a_uuid_version_key_loads_and_saves(db_url):
    class CtV4Parent(Model):
        id: UUID4 = Field(default_factory=uuid4, primary_key=True)

    class CtV4Child(Model):
        id: int | None = Field(default=None, primary_key=True)
        parent_id: UUID = Field(foreign_key=CtV4Parent)

    class CtPlainParent(Model):
        id: UUID = Field(default_factory=uuid4, primary_key=True)

    class CtPlainChild(Model):
        id: int | None = Field(default=None, primary_key=True)
        parent_id: UUID4 = Field(foreign_key=CtPlainParent)

    await ferro.connect(db_url, auto_migrate=True)
    pairs = [(CtV4Parent, CtV4Child), (CtPlainParent, CtPlainChild)]
    for parent_model, child_model in pairs:
        parent = parent_model()
        async with ferro.engines.session():
            await parent.save()
            await child_model(id=1, parent_id=parent.id).save()
        async with ferro.engines.session():
            child = await child_model.get(1)
        assert (type(child.parent_id), child.parent_id) == (UUID, parent.id)


def test_text_or_a_uuid_version_is_refused_naming_the_alias_as_written():
    with pytest.raises(TypeError) as refusal:

        class CtRef(Model):
            id: int | None = Field(default=None, primary_key=True)
            ref: str | UUID4

    assert str(refusal.value) == (
        "CtRef.ref is declared str | UUID4, and str and UUID4 are stored as "
        "different column types. Declare the column as one of them, or as a "
        "type stored as JSON (a Pydantic model, a list or a dict)."
    )


def test_an_unnamed_annotated_member_is_named_by_the_type_it_stores():
    with pytest.raises(TypeError) as refusal:

        class CtCount(Model):
            id: int | None = Field(default=None, primary_key=True)
            count: str | Annotated[int, Ge(0)]

    assert str(refusal.value).startswith(
        "CtCount.count is declared str | int, and str and int are stored as "
    )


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
