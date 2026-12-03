"""A DTO field checks what the model's column checks, wherever the metadata sits.

One test over place x payload x kind, with the model as the oracle:

- a write or update DTO accepts exactly the bodies the model accepts for the
  column, and the row built or patched from it holds what the model stores
  (a type-level validator runs on the DTO, again as `from_dto` and `patch`
  check the body reads back, and on the model, so the payloads here are
  idempotent; `tests/test_body.py` pins one that is not, which is refused);
- a read DTO accepts a stored value that breaks only a constraint or a
  validator, refuses a value of the wrong type, and sends a value as the model
  sends it.

A cell is correct, or, where `REFUSED` lists it, refused by `ferro dto sync`
with a message that names the field and a fix. The list is closed: a cell
that neither checks as the model does nor is refused fails here.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from tests.conftest import write_source
from tests.test_cli_dto_sync import sync

pytestmark = pytest.mark.usefixtures("isolated_imports", "clean_registry")

SOURCE = """
from typing import Annotated

from annotated_types import Gt, MaxLen
from pydantic import (
    AfterValidator,
    Base64Encoder,
    BeforeValidator,
    EncodedStr,
    PlainSerializer,
    field_validator,
)

from ferro import Field, Model, Read, Update, Write


def no_x(value):
    if "x" in value:
        raise ValueError("no x")
    return value


def from_int(value):
    return str(value) if isinstance(value, int) else value


def bang(value):
    return value + "!"


def split(value):
    return value.split(",") if isinstance(value, str) else value


type A = Annotated[str, {payload}]
type Of[T] = Annotated[T, {payload}]
type Pair[T] = tuple[T, T]
type Swap[K, V] = dict[V, K]
type First[K, V] = K
type Id[T] = T
type Maybe[T] = T | None
type Tree = list[Tree] | A
type Labels[K, V = A] = dict[V, K]
type MaybeInt[T = int] = T | None
type TagsOf[T] = Annotated[list[T], BeforeValidator(split, json_schema_input_type=str | list[str])]
type Json = dict[str, Json] | list[Json] | str | None
type Bounded = Annotated[list[Bounded], MaxLen(3)] | str


class Thing(Model):
    __ferro_dtos__ = {{"ThingDto": {kind}(lambda thing: ({listed},))}}

    {key}
    x: {annotation}
{extra}
"""

KEY = "id: int | None = Field(default=None, primary_key=True)"

PAYLOADS = {
    "constraint": "MaxLen(3)",
    "validator": "AfterValidator(no_x)",
    "input-validator": "BeforeValidator(from_int, json_schema_input_type=str | int)",
    "serializer": "PlainSerializer(bang)",
    "encoder": "EncodedStr(encoder=Base64Encoder)",
}

GOOD = {"encoder": "YWI="}
"""A body every payload's model accepts where `"ab"` is not one: base64, for the encoder."""

# place -> (the column's annotation, how a str-level probe sits in the body)
PLACES = {
    "field": ("Annotated[str, {payload}]", lambda v: v),
    "alias": ("A", lambda v: v),
    "under-none": ("Annotated[str, {payload}] | None = None", lambda v: v),
    "alias-under-none": ("A | None = None", lambda v: v),
    "item": ("list[Annotated[str, {payload}]]", lambda v: [v]),
    "alias-item": ("list[A]", lambda v: [v]),
    "alias-argument": ("Pair[A]", lambda v: [v, v]),
    "generic-alias": ("Of[str]", lambda v: v),
    "generic-alias-under-none": ("Of[str] | None = None", lambda v: v),
    "swapped-parameters": ("Swap[int, A]", lambda v: {v: 1}),
    "unused-parameter": ("First[A, int]", lambda v: v),
    "three-member-union": (
        "Annotated[str, {payload}] | int | None = None",
        lambda v: v,
    ),
    "self-applied-alias": ("Id[Id[A]]", lambda v: v),
    "recursive-alias": ("Tree", lambda v: [[v]]),
    "parameter-default": ("Labels[int]", lambda v: {v: 1}),
}

KINDS = ("Read", "Write", "Update")

REFUSED = {
    # A read type leaves the payload behind, which needs the alias spelled
    # out: a parameter left to its default is not, an alias that refers to
    # itself cannot be.
    ("parameter-default", "constraint", "Read"),
    ("parameter-default", "validator", "Read"),
    ("parameter-default", "input-validator", "Read"),
    ("recursive-alias", "constraint", "Read"),
    ("recursive-alias", "validator", "Read"),
    ("recursive-alias", "input-validator", "Read"),
    ("parameter-default", "encoder", "Read"),
    ("recursive-alias", "encoder", "Read"),
    # A write or update type leaves a serializer behind the same way.
    ("parameter-default", "serializer", "Write"),
    ("parameter-default", "serializer", "Update"),
    ("recursive-alias", "serializer", "Write"),
    ("recursive-alias", "serializer", "Update"),
}
"""Every cell sync refuses, naming a fix; every other cell checks as the model does."""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FERRO_CONFIG", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.chdir(root)
    (root / "ferro.toml").write_text('models = ["things"]\ndialects = ["sqlite"]\n')
    return root


def build(project, capsys, *, kind, annotation, payload="MaxLen(3)", **more):
    """Sync one model; return (Thing, ThingDto, generated text), or the refusal's text."""
    source = SOURCE.format(
        payload=payload,
        kind=kind,
        annotation=annotation.format(payload=payload),
        listed=more.get("listed", "thing.x"),
        key=more.get("key", KEY),
        extra=more.get("extra", ""),
    )
    write_source(project / "things.py", source)
    code, _, err = sync(capsys)
    if code != 0:
        assert "Traceback" not in err, err
        return err
    dtos = importlib.import_module("things_dtos")
    text = (project / "things_dtos.py").read_text()
    return sys.modules["things"].Thing, dtos.ThingDto, text


def accepts(build_it):
    # Pydantic raises TypeError for a constraint it cannot apply to a value
    # (max_length on an int); the model does so too, so it counts as a refusal.
    try:
        return True, build_it()
    except (ValidationError, TypeError):
        return False, None


def judge_inbound(Thing, Dto, kind, wrap, probes, good="ab") -> str:
    """Compare a write or update DTO with the model over each probe."""
    for probe in probes:
        body = wrap(probe)
        model_ok, row = accepts(lambda: Thing(x=body))
        dto_ok, dto = accepts(lambda: Dto(x=body))
        if dto_ok != model_ok:
            return (
                f"wrong: body {body!r}: model accepts={model_ok}, DTO accepts={dto_ok}"
            )
        if not model_ok:
            continue
        if kind == "Write":
            built = Thing.from_dto(dto)
        else:
            built = Thing(x=wrap(good))
            built.patch(dto)
        if built.x != row.x:
            return f"wrong: body {body!r}: model stores {row.x!r}, via DTO {built.x!r}"
    return "correct"


def judge_read(Thing, Dto, wrap, good="ab") -> str:
    """Compare a read DTO with the model over stored values."""
    for probe in ("ab", "abcdef", "x"):
        ok, _ = accepts(lambda: Dto.model_validate(SimpleNamespace(x=wrap(probe))))
        if not ok:
            return f"wrong: read refuses the stored value {wrap(probe)!r}"
    ok, _ = accepts(lambda: Dto.model_validate(SimpleNamespace(x=wrap(1.5))))
    if ok:
        return f"wrong: read accepts the wrong type {wrap(1.5)!r}"
    row = Thing.model_construct(x=Thing(x=wrap(good)).x)
    sent = Dto.model_validate(row).model_dump()["x"]
    if sent != row.model_dump()["x"]:
        return f"wrong: model sends {row.model_dump()['x']!r}, read DTO sends {sent!r}"
    return "correct"


CELLS = [
    pytest.param(place, payload, kind, id=f"{place}/{payload}/{kind}")
    for place in PLACES
    for payload in PAYLOADS
    for kind in KINDS
]


@pytest.mark.parametrize(("place", "payload", "kind"), CELLS)
def test_a_dto_field_checks_what_the_column_checks_or_is_refused(
    project, capsys, place, payload, kind
):
    annotation, wrap = PLACES[place]
    built = build(
        project, capsys, kind=kind, annotation=annotation, payload=PAYLOADS[payload]
    )
    if isinstance(built, str):
        outcome = "refused"
        assert "Thing.x" in built and ";" in built, built
    else:
        Thing, Dto, _ = built
        if kind == "Read":
            outcome = judge_read(Thing, Dto, wrap, GOOD.get(payload, "ab"))
        else:
            outcome = judge_inbound(
                Thing,
                Dto,
                kind,
                wrap,
                ("ab", "abcdef", "x", 7, 1.5, "YWI="),
                GOOD.get(payload, "ab"),
            )
    expected = "refused" if (place, payload, kind) in REFUSED else "correct"
    assert outcome == expected, built if isinstance(built, str) else built[2]


DECORATOR = """
    @field_validator("x", mode="before", json_schema_input_type=str | list[str])
    @classmethod
    def split_x(cls, value):
        return split(value)
"""


@pytest.mark.parametrize("kind", ["Write", "Update"])
def test_an_input_type_on_a_field_validator_decorator_is_refused_naming_the_type(
    project, capsys, kind
):
    refused = build(project, capsys, kind=kind, annotation="list[str]", extra=DECORATOR)

    assert isinstance(refused, str), "the decorator's input type is refused"
    assert "Thing.x" in refused and "Thing.split_x" in refused
    assert "BeforeValidator(" in refused and "json_schema_input_type" in refused


@pytest.mark.parametrize("kind", ["Write", "Update"])
@pytest.mark.parametrize(
    "annotation",
    [
        "TagsOf[str] = Field(default_factory=list, max_length=3)",
        "TagsOf[str] | None = Field(default=None, max_length=3)",
        "Annotated[list[str], BeforeValidator(split, json_schema_input_type=str | list[str])]"
        " | int | None = Field(default=None, max_length=3)",
    ],
    ids=["generic-alias", "generic-alias-under-none", "three-member-union"],
)
def test_an_input_validator_beside_a_field_constraint_checks_as_the_model(
    project, capsys, kind, annotation
):
    built = build(project, capsys, kind=kind, annotation=annotation)
    assert not isinstance(built, str), built
    Thing, Dto, _ = built
    probes = ("aaaa,bbbb", "a,b,c,d", ["a"], ["a", "b", "c", "d"], 7, 1.5)

    assert judge_inbound(Thing, Dto, kind, lambda v: v, probes) == "correct"


def test_a_key_through_an_alias_with_a_defaulted_parameter_is_refused(project, capsys):
    refused = build(
        project,
        capsys,
        kind="Read",
        annotation="str",
        listed="thing.id",
        key="id: MaybeInt = Field(default=None, primary_key=True)",
    )

    assert isinstance(refused, str), "the key's alias is refused"
    assert "Thing.id" in refused and "MaybeInt" in refused and "spell" in refused


@pytest.mark.parametrize(
    ("key", "printed"),
    [
        ("Id[int | None]", "int"),
        ("Id[Id[int | None]]", "int"),
        ("Maybe[Maybe[int]]", "int"),
        ("Id[Id[int] | None]", "Id[int]"),
    ],
)
def test_a_key_through_an_alias_reads_and_prints_without_none(
    project, capsys, key, printed
):
    built = build(
        project,
        capsys,
        kind="Read",
        annotation="str",
        listed="thing.id",
        key=f"id: {key} = Field(default=None, primary_key=True)",
    )
    assert not isinstance(built, str), built
    _, Dto, text = built

    assert accepts(lambda: Dto.model_validate(SimpleNamespace(id=3)))[0]
    assert not accepts(lambda: Dto.model_validate(SimpleNamespace(id=None)))[0]
    assert "null" not in str(Dto.model_json_schema()["properties"]["id"])
    assert f'    id: Annotated[{printed}, read_column(Thing, "id")]\n' in text


@pytest.mark.parametrize(
    ("annotation", "body", "expected"),
    [
        ("Id[Id[Annotated[int, Gt(0)]]]", -1, "correct"),
        ("Json = None", {"a": ["b", None]}, "correct"),
        ("Bounded", [["a"], ["b"], ["c"], ["d"]], "refused"),
    ],
    ids=[
        "self-applied-with-constraint",
        "recursive-clean",
        "recursive-with-constraint",
    ],
)
def test_a_read_through_a_self_applied_or_recursive_alias_is_right_or_refused(
    project, capsys, annotation, body, expected
):
    built = build(project, capsys, kind="Read", annotation=annotation)
    if isinstance(built, str):
        assert "Thing.x" in built and ";" in built, built
        outcome = "refused"
    else:
        _, Dto, _ = built
        ok, _ = accepts(lambda: Dto.model_validate(SimpleNamespace(x=body)))
        outcome = "correct" if ok else f"wrong: read refuses {body!r}"

    assert outcome == expected


# -- an option given on the column's Field() rides on the DTO's checked type too --

OPTIONS_SOURCE = """
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Discriminator, Tag
from pydantic import Field as PydanticField

from ferro import Field, Model, {kind}


class Cat(BaseModel):
    kind: Literal["cat"] = "cat"


class Dog(BaseModel):
    kind: Literal["dog"] = "dog"
    barks: bool = True


class Kitten(BaseModel):
    kind: Literal["cat", "kitten"] = "cat"


type Pet = Cat | Dog


def pick(value):
    return value.get("kind") if isinstance(value, dict) else getattr(value, "kind", None)




class Thing(Model):
    __ferro_dtos__ = {{"ThingDto": {kind}(lambda thing: (thing.x,))}}

    id: int | None = Field(default=None, primary_key=True)
    x: {annotation}
"""

FIELD_OPTIONS = {
    "discriminator": (
        'Cat | Dog = Field(default_factory=Cat, discriminator="kind")',
        (
            {},
            {"kind": "dog"},
            {"kind": "fox"},
            {"kind": "cat"},
            {"kind": "dog", "barks": 0},
        ),
    ),
    "discriminator-alias": (
        'Pet = Field(default_factory=Cat, discriminator="kind")',
        ({}, {"kind": "dog"}, {"kind": "fox"}, {"kind": "cat"}),
    ),
    "discriminator-callable": (
        "Annotated[Cat, Tag('cat')] | Annotated[Dog, Tag('dog')] = "
        "Field(default_factory=Cat, discriminator=Discriminator(pick))",
        ({}, {"kind": "dog"}, {"kind": "fox"}, {"kind": "cat"}),
    ),
    "discriminator-callable-in-type": (
        "Annotated[Annotated[Cat, Tag('cat')] | Annotated[Dog, Tag('dog')], "
        "Discriminator(pick)] = Field(default_factory=Cat)",
        ({}, {"kind": "dog"}, {"kind": "fox"}, {"kind": "cat"}),
    ),
    "discriminator-nullable": (
        'Cat | Dog | None = Field(default=None, discriminator="kind")',
        (None, {}, {"kind": "dog"}, {"kind": "fox"}),
    ),
    "discriminator-nested": (
        'list[Annotated[Cat | Dog, PydanticField(discriminator="kind")]] = '
        "Field(default_factory=list)",
        ([{}], [{"kind": "dog"}], [{"kind": "fox"}], []),
    ),
    "discriminator-multi-value-tag": (
        'Kitten | Dog = Field(default_factory=Kitten, discriminator="kind")',
        ({"kind": "kitten"}, {"kind": "cat"}, {"kind": "dog"}, {"kind": "fox"}),
    ),
    "union-mode": (
        'int | str = Field(default=0, union_mode="left_to_right")',
        ("1", 1, 1.5, "a"),
    ),
    "strict": ("int = Field(default=0, strict=True)", ("1", 1, 1.0)),
    "coerce-numbers-to-str": (
        'str = Field(default="", coerce_numbers_to_str=True)',
        (5, 1.5, "a"),
    ),
    "fail-fast": (
        "list[int] = Field(default_factory=list, fail_fast=True)",
        (["a"], [1]),
    ),
    "pattern": ('str = Field(default="a", pattern=r"^a")', ("ab", "ba")),
    "allow-inf-nan": (
        "float = Field(default=0.0, allow_inf_nan=False)",
        (float("inf"), 1.5),
    ),
    "max-digits": (
        'Decimal = Field(default=Decimal("0"), max_digits=3)',
        ("1.23", "12.34"),
    ),
}
"""Each Field() option Pydantic applies to the column's schema, with bodies that tell it apart."""


@pytest.mark.parametrize("kind", ["Write", "Update"])
@pytest.mark.parametrize("option", FIELD_OPTIONS)
def test_a_field_option_on_the_column_checks_on_the_dto_as_on_the_model(
    project, capsys, option, kind
):
    annotation, probes = FIELD_OPTIONS[option]
    source = OPTIONS_SOURCE.format(kind=kind, annotation=annotation)
    write_source(project / "things.py", source)
    code, _, err = sync(capsys)
    assert code == 0, err
    Thing = sys.modules["things"].Thing
    Dto = importlib.import_module("things_dtos").ThingDto

    for body in probes:
        model_ok, row = accepts(lambda: Thing(x=body))
        dto_ok, dto = accepts(lambda: Dto(x=body))
        assert dto_ok == model_ok, (body, model_ok)
        if not model_ok:
            continue
        if kind == "Write":
            built = Thing.from_dto(dto)
        else:
            built = Thing()
            built.patch(dto)
        assert built.x == row.x, body
    model, dto = Thing.model_json_schema(), Dto.model_json_schema()
    expected = dict(model["properties"]["x"])
    if kind == "Update":
        # An update field shows no default: leaving it out leaves the column as it was.
        expected.pop("default", None)
    assert dto["properties"]["x"] == expected
    assert dto.get("$defs") == model.get("$defs")


@pytest.mark.parametrize(
    ("option", "stored", "wrap"),
    [
        ("discriminator", "Dog(barks=False)", lambda v: v),
        ("discriminator-alias", "Dog(barks=False)", lambda v: v),
        ("discriminator-callable", "Dog(barks=False)", lambda v: v),
        ("discriminator-callable-in-type", "Dog(barks=False)", lambda v: v),
        ("discriminator-nullable", "Dog(barks=False)", lambda v: v),
        ("discriminator-nested", "Dog(barks=False)", lambda v: [v]),
        ("discriminator-multi-value-tag", "Kitten(kind='kitten')", lambda v: v),
    ],
)
def test_a_read_dto_reads_a_discriminated_column_by_its_tag(
    project, capsys, option, stored, wrap
):
    annotation, _ = FIELD_OPTIONS[option]
    source = OPTIONS_SOURCE.format(kind="Read", annotation=annotation)
    write_source(project / "things.py", source)
    assert sync(capsys)[0] == 0
    models = sys.modules["things"]
    Dto = importlib.import_module("things_dtos").ThingDto
    value = wrap(eval(stored, vars(models)))

    read = Dto.model_validate(SimpleNamespace(x=value))

    assert read.x == value
    assert read.model_dump() == {
        "x": models.Thing.model_construct(x=value).model_dump()["x"]
    }
    with pytest.raises(ValidationError, match="union_tag"):
        Dto.model_validate(SimpleNamespace(x=wrap({"kind": "fox"})))
