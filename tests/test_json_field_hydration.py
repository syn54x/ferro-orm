"""A JSON-family field hydrates as its declared type, not the decoded JSON (#737).

The JSON decoder produces ``dict``, ``list``, ``str``, numbers, ``bool`` and
``None``. A field declared as a nested model, ``set``, ``tuple``,
``datetime``, ``UUID`` and the like therefore needs its decoded value
validated through the field's Pydantic type adapter, the validation
``__init__`` runs (I-2). A field the decoder already produces keeps the
zero-copy path and has no converter.
"""

import json
import warnings
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

import pytest
from pydantic import AliasChoices, BaseModel, ConfigDict
from pydantic import Field as PydanticField

import ferro
from ferro import FerroField, Model
from ferro.models import _hydrated_returning
from ferro.raw import execute

pytestmark = pytest.mark.backend_matrix


class Dimensions(BaseModel):
    width_mm: int
    height_mm: int


class Tone(StrEnum):
    WARM = "warm"
    COOL = "cool"


class JShade(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    dimensions: Dimensions | None = None
    plain: Annotated[Dimensions | None, FerroField(db_type="json")] = None
    items: list[Dimensions] = []


class JRich(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    tags: set[str] = set()
    pair: tuple[int, int] = (0, 0)
    stamps: list[datetime] = []
    owners: dict[str, UUID] = {}
    prices: list[Decimal] = []
    tones: dict[str, Tone] = {}


class JNative(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    counts: dict[str, int] = {}
    names: list[str] = []
    blob: dict = {}
    loose: dict[str, Any] = {}
    seq: list[Any] = []
    letters: list[Literal["a", "b"]] = []  # a bare ``Any`` is not a column type


class JLiteral(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    tones: list[Literal[Tone.WARM]] = []


STAMP = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
OWNER = UUID("12345678-1234-5678-1234-567812345678")


def _rich() -> JRich:
    return JRich(
        id=1,
        tags={"a", "b"},
        pair=(3, 4),
        stamps=[STAMP],
        owners={"x": OWNER},
        prices=[Decimal("1.50")],
        tones={"k": Tone.WARM},
    )


def test_native_json_fields_register_no_converter():
    assert JNative._hydration_converters == {}


@pytest.mark.asyncio
async def test_nested_model_hydrates_as_the_model(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await JShade(
            id=1,
            dimensions=Dimensions(width_mm=300, height_mm=220),
            plain=Dimensions(width_mm=5, height_mm=6),
            items=[Dimensions(width_mm=1, height_mm=1)],
        ).save()
    async with ferro.engines.session():
        fetched = await JShade.get(1)
    assert isinstance(fetched.dimensions, Dimensions)
    assert fetched.dimensions == Dimensions(width_mm=300, height_mm=220)
    assert fetched.items == [Dimensions(width_mm=1, height_mm=1)]
    assert isinstance(fetched.items[0], Dimensions)
    assert fetched.plain == Dimensions(width_mm=5, height_mm=6)


@pytest.mark.asyncio
async def test_rich_types_hydrate_as_constructed(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    built = _rich()
    async with ferro.engines.session():
        await built.save()
    async with ferro.engines.session():
        fetched = await JRich.get(1)
    for name in ("tags", "pair", "stamps", "owners", "prices", "tones"):
        assert getattr(fetched, name) == getattr(built, name), name
        assert type(getattr(fetched, name)) is type(getattr(built, name)), name
    assert type(fetched.owners["x"]) is UUID
    assert type(fetched.stamps[0]) is datetime
    assert type(fetched.prices[0]) is Decimal
    assert type(fetched.tones["k"]) is Tone
    # No serializer warning: the values are the declared types.
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        fetched.model_dump_json()


@pytest.mark.asyncio
async def test_null_optional_model_stays_none(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await JShade(id=1).save()
    async with ferro.engines.session():
        fetched = await JShade.get(1)
    assert fetched.dimensions is None
    assert fetched.items == []


@pytest.mark.asyncio
async def test_native_json_values_are_unchanged(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await JNative(
            id=1,
            counts={"a": 1},
            names=["x"],
            blob={"k": [1, "v"]},
            loose={"k": [1, None]},
            seq=[1, "v"],
            letters=["a"],
        ).save()
    async with ferro.engines.session():
        fetched = await JNative.get(1)
    assert fetched.counts == {"a": 1}
    assert fetched.names == ["x"]
    assert fetched.blob == {"k": [1, "v"]}
    assert fetched.loose == {"k": [1, None]}
    assert fetched.seq == [1, "v"]
    assert fetched.letters == ["a"]


@pytest.mark.asyncio
async def test_row_projection_hydrates_declared_type(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await JShade(id=1, dimensions=Dimensions(width_mm=3, height_mm=4)).save()
        rows = await JShade.select(lambda jshade: (jshade.id, jshade.dimensions)).all()
    assert isinstance(rows[0].dimensions, Dimensions)
    assert rows[0].dimensions == Dimensions(width_mm=3, height_mm=4)


@pytest.mark.asyncio
async def test_same_session_refresh_keeps_declared_type(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        held = await JShade.create(id=1, dimensions=Dimensions(width_mm=3, height_mm=4))
        got = await JShade.get(1)
        again = await JShade.where(lambda jshade: jshade.id == 1).first()
        assert got is held is again
        assert isinstance(held.dimensions, Dimensions)
        assert held.dimensions == Dimensions(width_mm=3, height_mm=4)


def test_returning_values_take_the_json_converter():
    returned = _hydrated_returning(
        JShade, {"dimensions": {"width_mm": 1, "height_mm": 2}, "items": []}
    )
    assert returned["dimensions"] == Dimensions(width_mm=1, height_mm=2)
    assert returned["items"] == []


@pytest.mark.asyncio
async def test_rejected_document_names_json_model_and_field(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await JShade(id=1).save()
        await execute("UPDATE jshade SET dimensions = '{\"width_mm\": 1}' WHERE id = 1")
    async with ferro.engines.session():
        with pytest.raises(
            ValueError, match=r"Failed to hydrate json field JShade\.dimensions"
        ):
            await JShade.get(1)


@pytest.mark.asyncio
async def test_literal_of_an_enum_member_hydrates_as_the_member(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await JLiteral(id=1, tones=[Tone.WARM]).save()
    async with ferro.engines.session():
        fetched = await JLiteral.get(1)
    assert fetched.tones == [Tone.WARM]
    assert type(fetched.tones[0]) is Tone


# --- A nested model with aliases: stored by field name, read both ways (#1064)


class AliasShade(BaseModel):
    max_width: int = PydanticField(alias="maxWidth")


class ValidationAliasShade(BaseModel):
    max_width: int = PydanticField(validation_alias="maxWidth")


class ChoicesShade(BaseModel):
    max_width: int = PydanticField(validation_alias=AliasChoices("maxWidth", "mw"))


class ByNameShade(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    max_width: int = PydanticField(alias="maxWidth")


class SerializationAliasShade(BaseModel):
    max_width: int = PydanticField(serialization_alias="maxWidth")


class ByAliasShade(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True)
    max_width: int = PydanticField(alias="maxWidth")


class AliasHolder(BaseModel):
    shade: AliasShade


class AliasLit(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: AliasShade


class AliasLitValidation(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: ValidationAliasShade


class AliasLitChoices(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: ChoicesShade


class AliasLitList(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: list[AliasShade]


class AliasLitHolder(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: AliasHolder


class AliasLitOptional(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: AliasShade | None = None


class AliasLitByName(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: ByNameShade


class AliasLitSerialization(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: SerializationAliasShade


class AliasLitByAlias(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: ByAliasShade


class AliasLitDefault(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    shade: AliasShade = PydanticField(default_factory=lambda: AliasShade(maxWidth=3))


async def _stored_shade(model: type[Model]) -> Any:
    table = model.__name__.lower()
    rows = await ferro.fetch_all(f'SELECT shade FROM "{table}" WHERE id = 1')
    document = rows[0]["shade"]
    return json.loads(document) if isinstance(document, str) else document


async def _save_then_get(model: type[Model], shade: Any) -> tuple[Any, Any]:
    async with ferro.engines.session():
        await model(id=1, shade=shade).save()
    async with ferro.engines.session():
        return shade, (await model.get(1)).shade


@pytest.mark.parametrize(
    ("model", "shade"),
    [
        (AliasLit, AliasShade(maxWidth=3)),
        (AliasLitValidation, ValidationAliasShade(maxWidth=3)),
        (AliasLitChoices, ChoicesShade(mw=3)),
        (AliasLitList, [AliasShade(maxWidth=3), AliasShade(maxWidth=4)]),
        (AliasLitHolder, AliasHolder(shade=AliasShade(maxWidth=3))),
        (AliasLitOptional, AliasShade(maxWidth=3)),
    ],
    ids=["alias", "validation_alias", "AliasChoices", "list", "nested", "optional"],
)
@pytest.mark.asyncio
async def test_a_nested_model_with_an_alias_is_fetched_as_saved(db_url, model, shade):
    await ferro.connect(db_url, auto_migrate=True)
    saved, fetched = await _save_then_get(model, shade)
    assert fetched == saved
    assert type(fetched) is type(saved)


@pytest.mark.parametrize(
    "update",
    [
        lambda: AliasLit.where(lambda alias_lit: alias_lit.id == 1).update(
            shade=AliasShade(maxWidth=9)
        ),
        lambda: AliasLit.where(lambda alias_lit: alias_lit.id == 1).update(
            lambda alias_lit: {"shade": AliasShade(maxWidth=9)}
        ),
    ],
    ids=["keyword", "recipe"],
)
@pytest.mark.asyncio
async def test_update_stores_an_alias_model_under_field_names(db_url, update):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await AliasLit(id=1, shade=AliasShade(maxWidth=3)).save()
        await update()
        assert await _stored_shade(AliasLit) == {"max_width": 9}
    async with ferro.engines.session():
        assert (await AliasLit.get(1)).shade == AliasShade(maxWidth=9)


@pytest.mark.asyncio
async def test_serialize_by_alias_does_not_reach_the_stored_document(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await AliasLitByAlias(id=1, shade=ByAliasShade(maxWidth=3)).save()
        assert await _stored_shade(AliasLitByAlias) == {"max_width": 3}


@pytest.mark.asyncio
async def test_a_document_stored_under_an_alias_still_loads(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await AliasLit(id=1, shade=AliasShade(maxWidth=1)).save()
        await execute("UPDATE aliaslit SET shade = '{\"maxWidth\": 3}' WHERE id = 1")
    async with ferro.engines.session():
        assert (await AliasLit.get(1)).shade == AliasShade(maxWidth=3)


@pytest.mark.parametrize(
    ("model", "shade"),
    [
        (AliasLitByName, ByNameShade(max_width=3)),
        (AliasLitSerialization, SerializationAliasShade(max_width=3)),
    ],
    ids=["populate_by_name", "serialization_alias"],
)
@pytest.mark.asyncio
async def test_populate_by_name_and_a_serialization_alias_round_trip(
    db_url, model, shade
):
    await ferro.connect(db_url, auto_migrate=True)
    saved, fetched = await _save_then_get(model, shade)
    assert fetched == saved


def test_a_default_factory_alias_model_defaults_under_field_names():
    assert AliasLitDefault.__ferro_columns__["shade"].default == {"max_width": 3}


@pytest.mark.asyncio
async def test_a_document_with_neither_name_nor_alias_fails_to_hydrate(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await AliasLit(id=1, shade=AliasShade(maxWidth=1)).save()
        await execute("UPDATE aliaslit SET shade = '{\"other\": 1}' WHERE id = 1")
    async with ferro.engines.session():
        with pytest.raises(
            ValueError, match=r"Failed to hydrate json field AliasLit\.shade"
        ):
            await AliasLit.get(1)
