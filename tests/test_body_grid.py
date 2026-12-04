"""`from_dto` and `patch` read a body by the values it holds, and rebuild the model's row.

Each case is one column type and what a client sends for it, with the model
as the oracle: the row `from_dto` builds, and the value `patch` leaves, must
equal what `Row(v=<client input>)` holds, in memory. Every case runs with
the body built by `model_validate` and by `model_validate_json`. A case the
model and the DTO cannot carry is refused, naming its fix, and never crashes.

The stored row is out of scope here: `save()` writes a nested model as its
dump (#1067), and the fetches #1062, #1064 and #1065 own differ with no DTO
involved. `tests/test_patch_grid.py` pins those fetches.
"""

import copy
import dataclasses
import enum
import json
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, NamedTuple, TypedDict
from uuid import UUID

import pytest
from pydantic import (
    AfterValidator,
    Base64Bytes,
    Base64Str,
    BaseModel,
    BeforeValidator,
    Json,
    PlainSerializer,
    SecretStr,
    ValidationError,
    create_model,
    field_serializer,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    model_validator,
)
from pydantic import Field as PydanticField
from pydantic_core import core_schema

from ferro import Field, Model, Update, Write, clear_registry, reset_engine
from ferro.dto import column, config, update_column
from ferro.registry import REGISTRY


@pytest.fixture(autouse=True)
def _empty_registry():
    reset()
    yield
    reset()


def reset() -> None:
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()


class Card(BaseModel):
    """A one-way serializer and an excluded field: its dump is not its value."""

    number: str
    password: str = PydanticField(default="", exclude=True)

    @field_serializer("number")
    def mask(self, number: str) -> str:
        return "****" + number[-4:]


class Shade(BaseModel):
    max_width: int = PydanticField(alias="maxWidth")


class Split(BaseModel):
    """Read from one key and sent as another."""

    max_width: int = PydanticField(
        validation_alias="inWidth", serialization_alias="outWidth"
    )


class Reshaped(BaseModel):
    """Takes `{"w": 3}` and holds `width`: its fields are not its input."""

    width: int

    @model_validator(mode="before")
    @classmethod
    def from_w(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return {"width": data["w"]}
        return data


class Login(BaseModel):
    user: str
    token: SecretStr


class Tabby(BaseModel):
    kind: Literal["cat"] = "cat"


class Hound(BaseModel):
    kind: Literal["dog"] = "dog"


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


@dataclasses.dataclass
class Packet:
    blob: Base64Bytes


class Parcel(TypedDict):
    blob: Base64Bytes


class Pair(NamedTuple):
    blob: Base64Bytes


type B64 = Base64Bytes


class Counter(BaseModel):
    n: int


@dataclasses.dataclass
class Tally:
    n: int


def bump(counter: Any) -> Any:
    """A validator that changes its input in place and returns it."""
    counter.n += 1
    return counter


class Ticker:
    """A type whose own core schema bumps the value it is handed in place."""

    def __init__(self, n: int) -> None:
        self.n = n

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Ticker) and other.n == self.n

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        def take(value: Any) -> "Ticker":
            return bump(value if isinstance(value, Ticker) else cls(value["n"]))

        return core_schema.no_info_plain_validator_function(
            take,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda ticker: {"n": ticker.n}
            ),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> dict[str, Any]:
        return {"type": "object", "properties": {"n": {"type": "integer"}}}


def bang(value: str) -> str:
    return value + "!"


def append_x(items: list[str]) -> list[str]:
    """Makes the list one longer on each run."""
    return [*items, "x"]


def add_key(counts: dict[str, int]) -> dict[str, int]:
    """Adds one key on each run."""
    return {**counts, f"k{len(counts)}": 0}


def split_tolerant(value: Any) -> Any:
    return value.split(",") if isinstance(value, str) else value


def split_strict(value: Any) -> Any:
    return value.split(",")


def unhex(value: Any) -> bytes:
    """Hex text in, as `str` or as the `bytes` of that text."""
    return bytes.fromhex(value.decode() if isinstance(value, bytes) else value)


HexStrict = Annotated[bytes, BeforeValidator(bytes.fromhex), PlainSerializer(bytes.hex)]
HexLoose = Annotated[bytes, BeforeValidator(unhex), PlainSerializer(bytes.hex)]

CARD = {"number": "4111111111111111", "password": "pw"}
CARD2 = {"number": "5500000000000004", "password": "pw2"}
PET = {"discriminator": "kind"}

CASES: dict[str, tuple[Any, Any, Any, dict[str, Any]]] = {
    "card, a masking serializer and an excluded field": (Card, CARD, CARD2, {}),
    "list of cards": (list[Card], [CARD], [CARD2, CARD], {}),
    "dict of cards": (dict[str, Card], {"a": CARD}, {"b": CARD2}, {}),
    "card or none, a card": (Card | None, CARD, CARD2, {}),
    "card or none, null": (Card | None, CARD, None, {}),
    "card or int, a card": (Card | int, 7, CARD2, {}),
    "card or int, an int": (Card | int, CARD, 7, {}),
    "json list": (Json[list[str]], '["a"]', '["x", "y"]', {}),
    "json card": (Json[Card], json.dumps(CARD), json.dumps(CARD2), {}),
    "base64 bytes": (Base64Bytes, "aGk=", "eW8=", {}),
    "base64 bytes that are valid base64": (Base64Bytes, "YUdraA==", "YUdraA==", {}),
    "base64 str": (Base64Str, "aGk=", "YUdraA==", {}),
    "nested field alias": (Shade, {"maxWidth": 3}, {"maxWidth": 5}, {}),
    "nested split aliases": (Split, {"inWidth": 3}, {"inWidth": 5}, {}),
    "discriminated union, no tag": (Tabby | Hound, {}, {}, PET),
    "discriminated union, a tag": (
        Tabby | Hound,
        {"kind": "dog"},
        {"kind": "cat"},
        PET,
    ),
    "a validator that changes its own output": (
        Annotated[str, AfterValidator(bang)],
        "hi",
        "yo",
        {},
    ),
    "a split that passes a list through": (
        Annotated[list[str], BeforeValidator(split_tolerant)],
        "a,b",
        "c,d",
        {},
    ),
    "a split that takes str only": (
        Annotated[list[str], BeforeValidator(split_strict)],
        "a,b",
        "c,d",
        {},
    ),
    "hex type, str only": (HexStrict, "dead", "beef", {}),
    "hex type, also hex bytes ('dead')": (HexLoose, "dead", "beef", {}),
    "hex type, also hex bytes ('61626364')": (HexLoose, "61626364", "61626364", {}),
    "secret str": (SecretStr, "s3cret", "other", {}),
    "aware datetime": (
        datetime,
        "2026-03-01T15:00:00+02:00",
        "2026-04-01T09:30:00Z",
        {},
    ),
    "uuid": (
        UUID,
        "12345678-1234-5678-1234-567812345678",
        "87654321-4321-8765-4321-876543218765",
        {},
    ),
    "decimal": (Decimal, "1.10", "2.50", {}),
    "enum": (Color, "red", "blue", {}),
    "list of base64": (list[Base64Bytes], ["YUdraA==", "aGk="], ["eW8="], {}),
    "dict of json": (dict[str, Json[list[int]]], {"k": "[1, 2]"}, {"j": "[3]"}, {}),
    "json or none, a value": (Json[list[str]] | None, '["a"]', '["b"]', {}),
    "json or none, null": (Json[list[str]] | None, '["a"]', None, {}),
    "base64 or int, bytes": (Base64Bytes | int, 7, "YUdraA==", {}),
    "base64 or int, an int": (Base64Bytes | int, "aGk=", 7, {}),
    "base64 or bytes": (Base64Bytes | bytes, "YUdraA==", "aGk=", {}),
    "alias over base64": (B64, "YUdraA==", "aGk=", {}),
    "list of an alias over base64": (list[B64], ["YUdraA=="], ["aGk="], {}),
    "dataclass holding base64": (Packet, {"blob": "YUdraA=="}, {"blob": "aGk="}, {}),
    "typed dict holding base64": (Parcel, {"blob": "YUdraA=="}, {"blob": "aGk="}, {}),
    "named tuple holding base64": (Pair, ["YUdraA=="], ["aGk="], {}),
    "json of an aliased model": (Json[Shade], '{"maxWidth": 3}', '{"maxWidth": 5}', {}),
    "json of a model holding a secret": (
        Json[Login],
        '{"user": "amy", "token": "t0ken"}',
        '{"user": "bo", "token": "t1"}',
        {},
    ),
    "json list of base64": (Json[list[Base64Bytes]], '["YUdraA=="]', '["aGk="]', {}),
    "json card or none": (Json[Card] | None, json.dumps(CARD), json.dumps(CARD2), {}),
    "json of split aliases": (Json[Split], '{"inWidth": 3}', '{"inWidth": 5}', {}),
    "sequence of base64": (Sequence[Base64Bytes], ["YUdraA=="], ["aGk="], {}),
    "json of a reshaping model": (Json[Reshaped], '{"w": 3}', '{"w": 5}', {}),
    "a reshaping model, outside json": (Reshaped, {"w": 3}, {"w": 5}, {}),
    "a list of values a validator changes": (
        list[Annotated[str, AfterValidator(bang)]],
        ["hi"],
        ["yo"],
        {},
    ),
    "a counter a validator bumps in place": (
        Annotated[Counter, AfterValidator(bump)],
        {"n": 0},
        {"n": 5},
        {},
    ),
    "a list of counters a validator bumps in place": (
        list[Annotated[Counter, AfterValidator(bump)]],
        [{"n": 0}],
        [{"n": 5}],
        {},
    ),
    "a dataclass a validator bumps in place": (
        Annotated[Tally, AfterValidator(bump)],
        {"n": 0},
        {"n": 5},
        {},
    ),
    "a type whose own schema bumps in place": (Ticker, {"n": 0}, {"n": 5}, {}),
    "a validator that appends to its list": (
        Annotated[list[str], AfterValidator(append_x)],
        ["a"],
        ["b"],
        {},
    ),
    "a validator that adds a key to its dict": (
        Annotated[dict[str, int], AfterValidator(add_key)],
        {"a": 1},
        {"b": 2},
        {},
    ),
}
"""id: (the column's type, a client's input to create, a client's input to change it to, Field() arguments)."""

REFUSED = {
    # The model refuses the input too.
    "discriminated union, no tag",
    # A validator that does not return its own output unchanged.
    "a validator that changes its own output",
    "a split that takes str only",
    "hex type, str only",
    "hex type, also hex bytes ('dead')",
    "hex type, also hex bytes ('61626364')",
    "a list of values a validator changes",
    # A validator that changes its input in place.
    "a counter a validator bumps in place",
    "a list of counters a validator bumps in place",
    "a dataclass a validator bumps in place",
    "a type whose own schema bumps in place",
    # A validator that makes its list longer or adds a dict key.
    "a validator that appends to its list",
    "a validator that adds a key to its dict",
    # The reader cannot tell which input made the value.
    "base64 or bytes",
    # The reader walks no such container.
    "sequence of base64",
    # Inside Json[...], a model whose input is not its fields.
    "json of a reshaping model",
}
"""Every case refused with a fix; every other case builds the model's row."""

FIXES = (
    "Make the validator",
    "declare",
    "Declare",
    "hold the model",
    "Give ",
)
"""The start of a fix, one of which every reader refusal names."""


def declare(annotation: Any, field: dict[str, Any]):
    class Row(Model):
        __ferro_dtos__ = {
            "RowWrite": Write(lambda row: (row.v,)),
            "RowUpdate": Update(lambda row: (row.v,)),
        }

        id: int | None = Field(default=None, primary_key=True)
        v: annotation = Field(**field)  # ty: ignore[invalid-type-form]
        other: str = "kept"

    def dto(name: str, kind: str, col: Any):
        # As `ferro dto sync` writes it, the checked type taken by reference.
        made = create_model(
            name,
            __config__=config(Row, kind=kind, extra="forbid"),
            v=(Any, col(Row, "v")),
        )
        made.__ferro_dto__ = (Row, name)
        return made

    return (
        Row,
        dto("RowWrite", "write", column),
        dto("RowUpdate", "update", update_column),
    )


def validated(dto: type[BaseModel], client: dict[str, Any], how: str) -> BaseModel:
    if how == "python":
        return dto.model_validate(client)
    return dto.model_validate_json(json.dumps(client))


def outcome(case: str, how: str, op: str) -> tuple[str, str]:
    """One cell: ("ok" | "refused", detail), or a failure naming what went wrong."""
    annotation, create, change, field = CASES[case]
    Row, RowWrite, RowUpdate = declare(annotation, field)
    sent = create if op == "from_dto" else change
    try:
        oracle = Row(id=1, v=sent)
    except ValidationError:
        oracle = None
    try:
        body = validated(RowWrite if op == "from_dto" else RowUpdate, {"v": sent}, how)
    except ValidationError as error:
        assert oracle is None, f"the DTO refuses what the model takes: {error}"
        return "refused", str(error)
    before = copy.deepcopy(body)
    try:
        if op == "from_dto":
            row = Row.from_dto(body)
        else:
            try:
                row = Row(id=1, v=create)
            except ValidationError:
                row = Row(id=1, v={"kind": "dog"})
            assert row.patch(body) == {"v"}
    except TypeError as error:
        assert any(fix in str(error) for fix in FIXES), f"names no fix: {error}"
        assert "Build the row" not in str(error), str(error)
        assert body == before, "the refusal changed the caller's body"
        return "refused", str(error)
    except ValidationError as error:
        return "refused", str(error)
    assert oracle is not None, f"stored {row.v!r}; the model refuses this input"
    assert row.v == oracle.v, f"holds {row.v!r}, the model {oracle.v!r}"
    assert row.other == "kept"
    return "ok", ""


@pytest.mark.parametrize("op", ["from_dto", "patch"])
@pytest.mark.parametrize("how", ["python", "json"])
@pytest.mark.parametrize("case", CASES)
def test_a_body_read_by_what_it_holds_rebuilds_the_models_row(case, how, op):
    got, detail = outcome(case, how, op)

    assert got == ("refused" if case in REFUSED else "ok"), detail


def masked(value: Any) -> str:
    return "masked"


OUTPUT_RULES: dict[str, Any] = {
    "exclude": True,
    "exclude_if": lambda value: True,
    "serialization_alias": "vee",
}
"""The `Field()` arguments that shape only how the model sends a column out."""


@pytest.mark.parametrize("op", ["from_dto", "patch"])
@pytest.mark.parametrize("how", ["python", "json"])
@pytest.mark.parametrize("case", CASES)
def test_a_columns_output_rules_change_neither_its_dtos_dump_nor_the_row(case, how, op):
    """The two DTO contracts, side by side, over every case of the grid.

    (i) A write or update DTO's own dump holds what the client sent: a
    column's serializer, `exclude`, `exclude_if` and `serialization_alias`
    are output rules, so its DTO dumps as the same column without them.
    (ii) The row `from_dto` and `patch` build equals the constructor's.
    """
    annotation, create, change, field = CASES[case]
    sent = create if op == "from_dto" else change
    _, PlainWrite, PlainUpdate = declare(annotation, field)
    reset()
    Row, RowWrite, RowUpdate = declare(
        Annotated[annotation, PlainSerializer(masked)], {**field, **OUTPUT_RULES}
    )
    plain_dto, dto = (
        (PlainWrite, RowWrite) if op == "from_dto" else (PlainUpdate, RowUpdate)
    )
    try:
        plain = validated(plain_dto, {"v": sent}, how)
    except ValidationError:
        with pytest.raises(ValidationError):
            validated(dto, {"v": sent}, how)
        return
    body = validated(dto, {"v": sent}, how)

    assert body.model_dump() == plain.model_dump()
    assert body.model_dump(by_alias=True) == plain.model_dump(by_alias=True)
    if case in REFUSED:
        return
    oracle = Row(id=1, v=sent).v
    if op == "from_dto":
        assert Row.from_dto(body).v == oracle
    else:
        try:
            row = Row(id=1, v=create)
        except ValidationError:
            row = Row(id=1, v={"kind": "dog"})
        row.patch(body)
        assert row.v == oracle
