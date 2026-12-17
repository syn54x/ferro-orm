"""A nested value is stored as held, or the write is refused (#1067).

`save()` stores a JSON column as Pydantic's dump of it, and a fetch validates
that dump. A write whose dump would not read back equal to the value held is
refused with a `DataError` naming the fix; a serializer leaves the stored form
only through Ferro's wrapper with `skip_on_save=True`.
"""

import enum
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import pydantic
import pytest
from pydantic import BaseModel, PrivateAttr, SecretStr, SerializationInfo

import ferro
from ferro import Field, Model
from ferro.raw import execute

pytestmark = pytest.mark.backend_matrix

NUMBER = "4111111111111111"


def _mask(number: str) -> str:
    return "****" + number[-4:]


class SfMaskedCard(BaseModel):
    number: str

    @pydantic.field_serializer("number")
    def mask(self, number: str) -> str:
        return _mask(number)


class SfLamp(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = ""
    card: SfMaskedCard | None = None


class SfExcludedCard(BaseModel):
    number: str
    password: str = pydantic.Field(default="", exclude=True)


class SfVault(Model):
    id: int | None = Field(default=None, primary_key=True)
    card: SfExcludedCard


class SfLogin(BaseModel):
    user: str
    token: SecretStr


class SfDoor(Model):
    id: int | None = Field(default=None, primary_key=True)
    login: SfLogin


class SfFieldCard(BaseModel):
    number: str

    @ferro.field_serializer("number", skip_on_save=True)
    def mask(self, number: str) -> str:
        return _mask(number)


class SfPoint(BaseModel):
    x: int
    y: int

    @ferro.model_serializer(skip_on_save=True)
    def as_text(self) -> str:
        return f"{self.x},{self.y}"


class SfPlainCard(BaseModel):
    number: Annotated[str, ferro.PlainSerializer(_mask, skip_on_save=True)]


class SfWrapCard(BaseModel):
    number: Annotated[
        str,
        ferro.WrapSerializer(
            lambda number, handler: _mask(handler(number)), skip_on_save=True
        ),
    ]


class SfSkipped(Model):
    id: int | None = Field(default=None, primary_key=True)
    by_field: SfFieldCard
    by_model: SfPoint
    by_plain: SfPlainCard
    by_wrap: SfWrapCard


class SfWallet(Model):
    id: int | None = Field(default=None, primary_key=True)
    cards: list[SfFieldCard] = []
    named: dict[str, SfFieldCard] = {}
    meta: dict = {}


class SfStamp(BaseModel):
    at: datetime

    @ferro.field_serializer("at", skip_on_save=True)
    def day_first(self, at: datetime) -> str:
        return at.strftime("%d/%m/%Y")


class SfStamped(Model):
    id: int | None = Field(default=None, primary_key=True)
    stamp: SfStamp


class SfOwn(Model):
    id: int | None = Field(default=None, primary_key=True)
    number: str

    @ferro.field_serializer("number", skip_on_save=True)
    def mask(self, number: str) -> str:
        return _mask(number)


async def _rows(model: type[Model]) -> list[dict[str, Any]]:
    table = model.__name__.lower()
    rows = await ferro.fetch_all(f'SELECT * FROM "{table}" ORDER BY id')
    return [
        {
            name: json.loads(value)
            if isinstance(value, str) and value[:1] in "[{"
            else value
            for name, value in dict(row).items()
        }
        for row in rows
    ]


@pytest.mark.asyncio
async def test_a_nested_serializer_that_changes_the_value_refuses_the_save(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(ferro.DataError) as refused:
            await SfLamp(id=1, card=SfMaskedCard(number=NUMBER)).save()
        assert await _rows(SfLamp) == []
    message = str(refused.value)
    assert "SfLamp.card would not read back as it was saved" in message
    assert (
        "number in the stored JSON does not read back as the value the "
        "instance holds." in message
    )
    assert "skip_on_save=True" in message


@pytest.mark.parametrize(
    "write",
    [
        lambda: SfLamp.bulk_create(
            [SfLamp(id=2), SfLamp(id=3, card=SfMaskedCard(number=NUMBER))]
        ),
        lambda: SfLamp.where(lambda sf_lamp: sf_lamp.id == 1).update(
            card=SfMaskedCard(number=NUMBER)
        ),
        lambda: SfLamp.where(lambda sf_lamp: sf_lamp.id == 1).update(
            lambda sf_lamp: {"card": SfMaskedCard(number=NUMBER)}
        ),
    ],
    ids=["bulk_create", "update-keyword", "update-recipe"],
)
@pytest.mark.asyncio
async def test_every_write_refuses_a_changed_nested_value(db_url, write):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await SfLamp(id=1, title="kept").save()
        with pytest.raises(ferro.DataError, match=r"SfLamp\.card.*skip_on_save=True"):
            await write()
        assert await _rows(SfLamp) == [{"id": 1, "title": "kept", "card": None}]


@pytest.mark.parametrize(
    ("instance", "named", "fix"),
    [
        (
            lambda: SfVault(id=1, card=SfExcludedCard(number="1", password="pw")),
            "SfVault.card",
            "take exclude=True off",
        ),
        (
            lambda: SfDoor(id=1, login=SfLogin(user="amy", token="s3cret")),
            "SfDoor.login",
            "declare the secret as a column of its own on SfDoor",
        ),
    ],
    ids=["exclude", "secret"],
)
@pytest.mark.asyncio
async def test_a_field_with_no_stored_form_refuses_the_save(
    db_url, instance, named, fix
):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(ferro.DataError) as refused:
            await instance().save()
    message = str(refused.value)
    assert message.startswith(f"{named} would not read back as it was saved")
    assert fix in message
    assert "s3cret" not in message


@pytest.mark.asyncio
async def test_an_excluded_field_at_its_default_saves(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await SfVault(id=1, card=SfExcludedCard(number="1")).save()
    async with ferro.engines.session():
        assert (await SfVault.get(1)).card == SfExcludedCard(number="1")


@pytest.mark.asyncio
async def test_each_wrapper_with_skip_on_save_stores_the_value_held(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    saved = SfSkipped(
        id=1,
        by_field=SfFieldCard(number=NUMBER),
        by_model=SfPoint(x=1, y=2),
        by_plain=SfPlainCard(number=NUMBER),
        by_wrap=SfWrapCard(number=NUMBER),
    )
    async with ferro.engines.session():
        await saved.save()
    async with ferro.engines.session():
        fetched = await SfSkipped.get(1)
    for name in ("by_field", "by_model", "by_plain", "by_wrap"):
        assert getattr(fetched, name) == getattr(saved, name), name
    assert saved.model_dump() == {
        "id": 1,
        "by_field": {"number": "****1111"},
        "by_model": "1,2",
        "by_plain": {"number": "****1111"},
        "by_wrap": {"number": "****1111"},
    }


@pytest.mark.asyncio
async def test_skip_on_save_reaches_every_item_of_a_list_and_a_dict(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    card, other = SfFieldCard(number=NUMBER), SfFieldCard(number="5500000000000004")
    async with ferro.engines.session():
        await SfWallet(id=1, cards=[card], named={"main": card}).save()
        await SfWallet.where(lambda sf_wallet: sf_wallet.id == 1).update(
            cards=[card, other]
        )
        assert await _rows(SfWallet) == [
            {
                "id": 1,
                "cards": [{"number": NUMBER}, {"number": other.number}],
                "named": {"main": {"number": NUMBER}},
                "meta": {},
            }
        ]
    async with ferro.engines.session():
        fetched = await SfWallet.get(1)
    assert fetched.cards == [card, other]
    assert fetched.named == {"main": card}


def _info_free(number: str) -> str:
    return _mask(number)


def _with_info(number: str, info: SerializationInfo) -> str:
    return f"{info.mode}:{_mask(number)}"


def _wrap_info_free(number: str, handler: Any) -> str:
    return _mask(handler(number))


def _wrap_with_info(number: str, handler: Any, info: SerializationInfo) -> str:
    return f"{info.mode}:{_mask(handler(number))}"


def _field_form(module: Any, function: Any) -> type[BaseModel]:
    takes_info = function is _with_info

    class Form(BaseModel):
        number: str

        if takes_info:

            @module.field_serializer("number")
            def mask(self, number: str, info: SerializationInfo) -> str:
                return function(number, info)

        else:

            @module.field_serializer("number")
            def mask(self, number: str) -> str:
                return function(number)

    return Form


def _model_form(module: Any, function: Any) -> type[BaseModel]:
    takes_info = function is _with_info

    class Form(BaseModel):
        number: str

        if takes_info:

            @module.model_serializer
            def mask(self, info: SerializationInfo) -> dict[str, str]:
                return {"number": function(self.number, info)}

        else:

            @module.model_serializer
            def mask(self) -> dict[str, str]:
                return {"number": function(self.number)}

    return Form


def _plain_form(module: Any, function: Any) -> type[BaseModel]:
    class Form(BaseModel):
        number: Annotated[str, module.PlainSerializer(function)]

    return Form


def _wrap_form(module: Any, function: Any) -> type[BaseModel]:
    wrapped = _wrap_with_info if function is _with_info else _wrap_info_free

    class Form(BaseModel):
        number: Annotated[str, module.WrapSerializer(wrapped)]

    return Form


@pytest.mark.parametrize(
    "form",
    [_field_form, _model_form, _plain_form, _wrap_form],
    ids=["field_serializer", "model_serializer", "PlainSerializer", "WrapSerializer"],
)
@pytest.mark.parametrize("function", [_info_free, _with_info], ids=["plain", "info"])
def test_a_wrapper_without_skip_on_save_dumps_as_pydantics_own(form, function):
    ours = form(ferro, function)(number=NUMBER)
    theirs = form(pydantic, function)(number=NUMBER)
    assert ours.model_dump() == theirs.model_dump()
    assert ours.model_dump(mode="json") == theirs.model_dump(mode="json")
    assert ours.model_dump()["number"].endswith("****1111")


@pytest.mark.asyncio
async def test_a_skipped_datetime_serializer_stores_the_iso_text(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    at = datetime(2026, 3, 1, 15, 0)
    saved = SfStamped(id=1, stamp=SfStamp(at=at))
    assert saved.model_dump(mode="json")["stamp"] == {"at": "01/03/2026"}
    async with ferro.engines.session():
        await saved.save()
        assert (await _rows(SfStamped))[0]["stamp"] == {"at": "2026-03-01T15:00:00"}
    async with ferro.engines.session():
        assert (await SfStamped.get(1)).stamp.at == at


@pytest.mark.asyncio
async def test_a_write_that_changes_nothing_is_not_refused(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await execute(
            "INSERT INTO sflamp (id, title, card) "
            "VALUES (1, 'old', '{\"number\": \"1\"}')"
        )
        await SfWallet(id=1).save()
    async with ferro.engines.session():
        lamp = await SfLamp.get(1)
        assert lamp.card == SfMaskedCard(number="1")
        lamp.title = "new"
        await lamp.save(only={"title"})
        # The field validates the dict into the masked card, as save() holds it.
        with pytest.raises(ferro.DataError, match="number in"):
            await SfLamp.where(lambda sf_lamp: sf_lamp.id == 1).update(
                card={"number": NUMBER}
            )
        await SfWallet.where(lambda sf_wallet: sf_wallet.id == 1).update(meta={"a": 1})
        assert await _rows(SfLamp) == [
            {"id": 1, "title": "new", "card": {"number": "1"}}
        ]
        assert (await _rows(SfWallet))[0]["meta"] == {"a": 1}
    async with ferro.engines.session():
        lamp = await SfLamp.get(1)
        lamp.card = {"number": "2"}  # ty: ignore[invalid-assignment]
        with pytest.warns(UserWarning, match="serializ"):
            await lamp.save()
        assert (await _rows(SfLamp))[0]["card"] == {"number": "2"}


@pytest.mark.asyncio
async def test_skip_on_save_works_on_a_ferro_models_own_field(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        own = SfOwn(id=1, number=NUMBER)
        await own.save()
        assert await _rows(SfOwn) == [{"id": 1, "number": NUMBER}]
    assert own.model_dump() == {"id": 1, "number": "****1111"}


class SfSeenCard(BaseModel):
    number: str
    _seen: float = PrivateAttr(default=0.0)


class SfBrittle(BaseModel):
    number: str

    @pydantic.field_validator("number", mode="before")
    @classmethod
    def first_of_pair(cls, number: Any) -> str:
        return number["first"] if isinstance(number, dict) else {}[number]


class SfPicky(BaseModel):
    number: str

    @pydantic.field_validator("number")
    @classmethod
    def tag_once(cls, number: str) -> str:
        if number.startswith("tagged:"):
            raise ValueError(f"{number} is already tagged")
        return f"tagged:{number}"


class SfShelf(Model):
    id: int | None = Field(default=None, primary_key=True)
    ids: set[UUID] = set()
    pair: tuple[date, date] | None = None
    names: list[str] = []
    card: SfSeenCard | None = None
    brittle: SfBrittle | None = None
    picky: SfPicky | None = None


ONE = UUID("00000000-0000-0000-0000-000000000001")
DAYS = [date(2026, 1, 1), date(2026, 1, 2)]


@pytest.mark.asyncio
async def test_a_value_in_another_container_than_declared_is_stored(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        shelf = await SfShelf.create(id=1)
        shelf.ids, shelf.pair, shelf.names = [ONE], DAYS, ("a", "b")  # ty: ignore[invalid-assignment]
        await shelf.save()
        await SfShelf.where(lambda sf_shelf: sf_shelf.id == 1).update(
            ids=[ONE], pair=DAYS, names=("a", "b")
        )
    async with ferro.engines.session():
        fetched = await SfShelf.get(1)
        assert (fetched.ids, fetched.pair, fetched.names) == (
            {ONE},
            tuple(DAYS),
            ["a", "b"],
        )


@pytest.mark.asyncio
async def test_a_private_attribute_is_no_part_of_the_stored_form(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    card = SfSeenCard(number="1")
    card._seen = 3.5
    async with ferro.engines.session():
        await SfShelf(id=1, card=card).save()
    async with ferro.engines.session():
        assert (await SfShelf.get(1)).card == SfSeenCard(number="1")


@pytest.mark.asyncio
async def test_a_value_given_as_another_type_names_the_declared_type(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        shelf = await SfShelf.create(id=1)
        shelf.pair = ("2026-01-01", date(2026, 1, 2))  # ty: ignore[invalid-assignment]
        with pytest.raises(ferro.DataError) as raised:
            await shelf.save()
    assert (
        "SfShelf.pair would not read back as it was saved: [0] in the stored "
        "JSON does not read back as the value the instance holds. If it was "
        "given as a str where the field declares a date, give it as a date. "
        "If a serializer" in str(raised.value)
    )


@pytest.mark.asyncio
async def test_a_read_back_that_raises_is_refused_naming_the_column(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(ferro.DataError) as raised:
            await SfShelf(id=1, brittle=SfBrittle(number={"first": NUMBER})).save()  # ty: ignore[invalid-argument-type]
    assert str(raised.value).startswith(
        "SfShelf.brittle would not read back as it was saved: reading the "
        "stored JSON back raised KeyError. If a serializer"
    )


@pytest.mark.parametrize(
    ("write", "names"),
    [
        (lambda: SfLamp(id=1, card=SfMaskedCard(number=NUMBER)).save(), "number in"),
        (
            lambda: SfLamp.where(lambda sf_lamp: sf_lamp.id == 1).update(
                card=SfMaskedCard(number=NUMBER)
            ),
            "number in",
        ),
        (
            lambda: SfVault(
                id=1, card=SfExcludedCard(number="1", password=NUMBER)
            ).save(),
            "password is declared exclude=True",
        ),
        (
            lambda: SfShelf(id=1, brittle=SfBrittle(number={"first": NUMBER})).save(),  # ty: ignore[invalid-argument-type]
            "raised KeyError",
        ),
        (
            lambda: SfShelf(id=1, picky=SfPicky(number=NUMBER)).save(),
            "does not validate at number (value_error)",
        ),
        (
            lambda: SfShelf(
                id=1, card=SfSeenCard.model_construct(number=float("nan"))
            ).save(),
            "does not validate at number (string_type)",
        ),
    ],
    ids=["save", "update", "exclude", "raises", "rejects", "nan"],
)
@pytest.mark.asyncio
async def test_no_refusal_prints_a_value(db_url, write, names):
    """A masked field is one its owner marked sensitive, and errors reach logs."""
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(ferro.DataError) as refused:
            await write()
    message = str(refused.value)
    assert names in message
    for value in (NUMBER, NUMBER[-4:], "nan"):
        assert value not in message


@pytest.mark.asyncio
async def test_update_refuses_a_wrong_typed_item_as_the_constructor_does(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(pydantic.ValidationError) as refused:
            await SfShelf.where(lambda sf_shelf: sf_shelf.id == 1).update(
                pair=(NUMBER, date(2026, 1, 2))
            )
    with pytest.raises(pydantic.ValidationError) as built:
        SfShelf(id=1, pair=(NUMBER, date(2026, 1, 2)))  # ty: ignore[invalid-argument-type]
    located = [(error["loc"], error["type"]) for error in refused.value.errors()]
    assert located == [(("pair", 0), "date_from_datetime_parsing")]
    assert located == [(error["loc"], error["type"]) for error in built.value.errors()]


def test_the_type_hint_takes_the_article_of_a_capitalised_name():
    from ferro._bind_payload import _a

    assert (_a(1), _a(""), _a(Exception())) == ("an int", "a str", "an Exception")


def test_one_module_owns_the_save_marker():
    for name in (
        "field_serializer",
        "model_serializer",
        "PlainSerializer",
        "WrapSerializer",
    ):
        assert name in ferro.__all__
        assert getattr(ferro, name).__module__ == "ferro.serializers"
    source = Path(ferro.__file__).parent
    naming = {
        path.name
        for path in source.rglob("*.py")
        if re.search(r"\bSAVING\b", path.read_text())
    }
    assert naming == {"_stored_json.py", "serializers.py"}


# A nested strict field is stored as JSON text and read back as JSON (#1107).
class _SsEnum(enum.Enum):
    RED = "red"


class _SsStrictModel(BaseModel):
    model_config = pydantic.ConfigDict(strict=True)
    issued: datetime


def _strict(kind: Any) -> type[BaseModel]:
    class Nested(BaseModel):
        value: kind = pydantic.Field(strict=True)

    return Nested


_STRICT_SHAPES = {
    "datetime": (_strict(datetime), {"value": datetime(2026, 12, 7, 10, 0)}),
    "date": (_strict(date), {"value": date(2026, 12, 7)}),
    "timedelta": (_strict(timedelta), {"value": timedelta(seconds=90)}),
    "uuid": (_strict(UUID), {"value": UUID(int=7)}),
    "bytes": (_strict(bytes), {"value": b"abc"}),
    "enum": (_strict(_SsEnum), {"value": _SsEnum.RED}),
    "decimal": (_strict(Decimal), {"value": Decimal("1.5")}),
    "tuple": (_strict(tuple[int, int]), {"value": (1, 2)}),
    "set": (_strict(set[int]), {"value": {1, 2}}),
    "strict_model": (_SsStrictModel, {"issued": datetime(2026, 12, 7, 10, 0)}),
}


@pytest.mark.parametrize("shape", list(_STRICT_SHAPES))
@pytest.mark.asyncio
async def test_a_nested_strict_field_saves_and_fetches_as_saved(db_url, shape):
    nested, values = _STRICT_SHAPES[shape]

    class SsWallet(Model):
        __tablename__ = f"ss_wallet_{shape}"
        id: int | None = Field(default=None, primary_key=True)
        card: nested  # ty: ignore[invalid-type-form]

    held = nested(**values)
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await SsWallet(id=1, card=held).save()
    async with ferro.engines.session():
        assert (await SsWallet.get(1)).card == held


class SsStrictRow(Model):
    id: int | None = Field(default=None, primary_key=True)
    card: _STRICT_SHAPES["datetime"][0]  # ty: ignore[invalid-type-form]


@pytest.mark.asyncio
async def test_a_row_holding_a_strict_datetime_as_json_is_fetched(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await execute(
            "INSERT INTO ssstrictrow (id, card) "
            'VALUES (1, \'{"value": "2026-12-07T10:00:00"}\')'
        )
    async with ferro.engines.session():
        assert (await SsStrictRow.get(1)).card.value == datetime(2026, 12, 7, 10, 0)
