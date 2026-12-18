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
from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
)
from pydantic import Field as PydanticField

import ferro
from ferro import DataError, FerroField, Field, Model
from ferro.models import _hydrated_returning
from ferro.raw import execute, fetch_all, fetch_one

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


class JCat(BaseModel):
    kind: Literal["cat"] = "cat"
    lives: int = 9


class JDog(BaseModel):
    kind: Literal["dog"] = "dog"
    good: bool = True


class JOwner(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    pet: JCat | JDog = Field(discriminator="kind")


class JOwnerAnnotated(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    pet: Annotated[JCat | JDog, Field(discriminator="kind")]


class JOwnerNullable(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    pet: JCat | JDog | None = Field(default=None, discriminator="kind")


class JOwnerNested(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    pet: Annotated[JCat | JDog, Field(discriminator="kind")] | None = None


class JPetScalarFirst(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    pet: int | JCat


class JPetModelFirst(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    pet: JCat | int


class JPetNullable(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    pet: int | JCat | None = None


class JNote(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    note: str | list[str]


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [JOwner, JOwnerAnnotated, JOwnerNullable, JOwnerNested],
    ids=["assignment", "annotated", "nullable", "nested-in-optional"],
)
async def test_a_discriminated_union_column_hydrates_as_the_saved_class(db_url, model):
    assert model.__ferro_columns__["pet"].logical_type == "json"
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await model(id=1, pet=JDog()).save()
        await model(id=2, pet=JCat(lives=3)).save()
    async with ferro.engines.session():
        dog_owner = await model.get(1)
        cat_owner = await model.get(2)
    assert type(dog_owner.pet) is JDog
    assert dog_owner.pet == JDog()
    assert type(cat_owner.pet) is JCat
    assert cat_owner.pet == JCat(lives=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [JOwnerNullable, JOwnerNested])
async def test_a_nullable_discriminated_union_column_reads_back_none(db_url, model):
    assert model.__ferro_columns__["pet"].nullable
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await model(id=1, pet=None).save()
    async with ferro.engines.session():
        assert (await model.get(1)).pet is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [JPetScalarFirst, JPetModelFirst, JPetNullable],
    ids=["scalar-first", "model-first", "nullable"],
)
async def test_a_union_with_a_json_member_is_a_json_column(db_url, model):
    spec = model.__ferro_columns__["pet"]
    assert spec.logical_type == "json"
    assert spec.nullable is (model is JPetNullable)
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await model(id=1, pet=JCat(lives=3)).save()
        await model(id=2, pet=3).save()
    async with ferro.engines.session():
        cat_owner = await model.get(1)
        number_owner = await model.get(2)
    assert type(cat_owner.pet) is JCat
    assert cat_owner.pet == JCat(lives=3)
    assert type(number_owner.pet) is int
    assert number_owner.pet == 3


@pytest.mark.asyncio
async def test_a_union_of_a_string_and_a_list_reads_back_each_as_saved(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await JNote(id=1, note=["a"]).save()
        await JNote(id=2, note="abc").save()
    async with ferro.engines.session():
        assert (await JNote.get(1)).note == ["a"]
        assert (await JNote.get(2)).note == "abc"


@pytest.mark.parametrize(
    ("declared", "written", "differing"),
    [
        (float | int, "float | int", "float and int"),
        (int | float, "int | float", "int and float"),
        (str | int, "str | int", "str and int"),
        (int | str, "int | str", "int and str"),
        (bool | int, "bool | int", "bool and int"),
        (datetime | str, "datetime | str", "datetime and str"),
        (int | Any, "int | Any", "int and Any"),
        (str | int | None, "str | int | None", "str and int"),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_a_union_of_differently_stored_scalars_is_refused(declared, written, differing):
    with pytest.raises(TypeError) as refusal:
        type(Model)(
            "JReading",
            (Model,),
            {
                "__annotations__": {"id": int | None, "value": declared},
                "id": Field(default=None, primary_key=True),
                "__module__": __name__,
            },
        )
    assert str(refusal.value) == (
        f"JReading.value is declared {written}, and {differing} are stored as "
        "different column types. Declare the column as one of them, or as a "
        "type stored as JSON (a Pydantic model, a list or a dict)."
    )


def test_a_union_of_members_stored_alike_is_one_column():
    class JSameKind(Model):
        id: Annotated[int | None, FerroField(primary_key=True)] = None
        level: Literal["low"] | Literal["high"] | None = None
        name: str | Tone = "x"

    assert JSameKind.__ferro_columns__["level"].logical_type == "string"
    assert JSameKind.__ferro_columns__["name"].logical_type == "string"


class JLo(BaseModel):
    x: int


class JHi(BaseModel):
    x: int


class JLoFirst(Model):
    id: int | None = Field(default=None, primary_key=True)
    pet: JLo | JHi


class JHiFirst(Model):
    id: int | None = Field(default=None, primary_key=True)
    pet: JHi | JLo


@pytest.mark.asyncio
async def test_a_union_column_hydrates_in_its_own_member_order(db_url):
    """`JLo | JHi == JHi | JLo`, so nothing keyed on the annotation may be
    shared between the two fields: each reads a row as its first match, and
    a save that would read back as the other class is refused."""
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(DataError, match="JLoFirst.pet would not read back"):
            await JLoFirst(id=1, pet=JHi(x=1)).save()
        await JHiFirst(id=1, pet=JHi(x=1)).save()
    async with ferro.engines.session():
        assert type((await JHiFirst.get(1)).pet) is JHi


class JListLoFirst(Model):
    id: int | None = Field(default=None, primary_key=True)
    pets: list[JLo | JHi] = Field(default=[], max_length=3)


class JListHiFirst(Model):
    id: int | None = Field(default=None, primary_key=True)
    pets: list[JHi | JLo] = Field(default=[], max_length=3)


class JGrown(Model):
    id: int | None = Field(default=None, primary_key=True)
    pets: Annotated[list[JLo], AfterValidator(lambda pets: [*pets, JLo(x=0)])] = []
    few: list[JLo] = Field(default=[], max_length=1)


@pytest.mark.asyncio
async def test_a_constrained_union_list_hydrates_in_its_own_member_order(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(DataError, match="JListLoFirst.pets would not read back"):
            await JListLoFirst(id=1, pets=[JHi(x=1)]).save()
        await JListHiFirst(id=1, pets=[JHi(x=1)]).save()
    async with ferro.engines.session():
        assert type((await JListHiFirst.get(1)).pets[0]) is JHi


@pytest.mark.asyncio
async def test_a_fetch_runs_no_validator_or_constraint_on_the_stored_value(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await JGrown(id=1, pets=[JLo(x=1)]).save()
        await execute("""UPDATE jgrown SET few = '[{"x": 1}, {"x": 2}]' WHERE id = 1""")
    async with ferro.engines.session():
        fetched = await JGrown.get(1)
    assert fetched.pets == [JLo(x=1), JLo(x=0)]
    assert fetched.few == [JLo(x=1), JLo(x=2)]


def _same(value):
    return value


def _also_same(value):
    # A second function: Python itself returns one `Annotated[...]` object for
    # two written with members and metadata that compare equal.
    return value


class JNullableLoFirst(Model):
    id: int | None = Field(default=None, primary_key=True)
    pets: list[JLo | JHi] | None = None
    more: Annotated[list[JLo | JHi], BeforeValidator(_same)] | None = None


class JNullableHiFirst(Model):
    id: int | None = Field(default=None, primary_key=True)
    pets: list[JHi | JLo] | None = None
    more: Annotated[list[JHi | JLo], BeforeValidator(_also_same)] | None = None


@pytest.mark.asyncio
async def test_a_nullable_union_list_hydrates_in_its_own_member_order(db_url):
    """Python 3.13 caches `Union[...]` on members that compare equal, so a
    union Ferro rebuilt that way took the member order of an earlier model."""
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(DataError, match="JNullableLoFirst.pets would not read"):
            await JNullableLoFirst(id=1, pets=[JHi(x=1)], more=[JHi(x=1)]).save()
        await JNullableHiFirst(id=1, pets=[JHi(x=1)], more=[JHi(x=1)]).save()
    async with ferro.engines.session():
        hi = await JNullableHiFirst.get(1)
    assert (type(hi.pets[0]), type(hi.more[0])) == (JHi, JHi)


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


BIG = 12345678901234567890123  # past 64 bits, not a power of two


class JBigBox(BaseModel):
    big: int


class JDoc(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    data: dict[str, Any] = {}


class JBoxed(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    box: JBigBox


# Documents another client wrote; a read gives what `json.loads` gives for the
# text the database stored.
STORED_DOCUMENTS = {
    "big": '{"big": %d}' % BIG,
    "neg": '{"neg": %d}' % -BIG,
    "edge": '{"edge": %d}' % (2**64),
    "huge": '{"huge": %d}' % (10**308),
    "floats": '{"f": [1.7976931348623157e308, 5e-324, 2.2250738585072014e-308, 0.1]}',
    "nest": '{"nest": [[1, [2, [3]]], {"a": []}]}',
    "text": '{"s": "naïve – 日本"}',
}


async def _stored_text(db_url: str, written: str) -> str:
    """Return the text the database stored for `written`; Postgres reprints jsonb."""
    if "postgres" not in db_url:
        return written
    row = await fetch_one('SELECT "data"::text AS "data" FROM "jdoc"')
    assert row is not None
    return row["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("written", STORED_DOCUMENTS.values(), ids=STORED_DOCUMENTS)
async def test_a_json_document_reads_back_as_json_loads_reads_its_stored_text(
    db_url, written
):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await execute(f'INSERT INTO "jdoc" ("id", "data") VALUES (1, \'{written}\')')
        expected = json.loads(await _stored_text(db_url, written))
        native = (await JDoc.get(1)).data
        raw = (await fetch_all('SELECT "data" FROM "jdoc"'))[0]["data"]
    # repr tells an int from the float that compares equal to it
    assert repr(native) == repr(expected)
    assert isinstance(raw, str)
    assert repr(json.loads(raw)) == repr(expected)


@pytest.mark.asyncio
async def test_a_nested_model_reads_an_integer_past_64_bits_exactly(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        document = STORED_DOCUMENTS["big"]
        await execute(f'INSERT INTO "jboxed" ("id", "box") VALUES (1, \'{document}\')')
        fetched = await JBoxed.get(1)
    assert type(fetched.box.big) is int
    assert fetched.box.big == BIG
