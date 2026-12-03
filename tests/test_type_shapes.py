"""Every shape a column's type can nest a value in, run over every walk of a column's type.

Three walks read a column's type: the `info` refusal at `ferro dto sync`
(for a validator that takes `info`), and two in the body reader of
`from_dto` and `patch` (for an encoded type to write back, and for a place
an iterator could sit). A nested instance of a class the column does not
take is found by the model's own validation, in any shape. Each runs over
`SHAPES`, so a shape added once is tried on all of them.
"""

import dataclasses
import typing
from collections.abc import Iterable
from typing import Annotated, Any, Callable, NamedTuple, TypedDict

import pydantic.dataclasses
import pytest
from pydantic import (
    AfterValidator,
    Base64Bytes,
    BaseModel,
    ValidationError,
    create_model,
)

from ferro import Field, Model, Update, Write, clear_registry, reset_engine
from ferro.dto import DtoRefusal, column, config, update_column
from ferro.registry import REGISTRY


@pytest.fixture(autouse=True)
def _empty_registry():
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()
    yield
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()


T = typing.TypeVar("T")
Each = typing.TypeAliasType("Each", list[T], type_params=(T,))


def named_tuple(inner: Any) -> Any:
    return NamedTuple("Pair", [("v", inner)])


def typed_dict(inner: Any) -> Any:
    return TypedDict("Parcel", {"v": inner})


def data_class(inner: Any) -> Any:
    return dataclasses.make_dataclass("Packet", [("v", inner)])


def pydantic_dataclass(inner: Any) -> Any:
    return pydantic.dataclasses.dataclass(
        dataclasses.make_dataclass("Crate", [("v", inner)])
    )


def nested_model(inner: Any) -> Any:
    return create_model("Nested", v=(inner, ...))


OUTER, OWN = "outer", "own"
"""Whose fields `info.data` holds for a validator in the shape: the model's columns, or the shape's own fields."""

SHAPES: dict[str, tuple[Callable[[Any], Any], Callable[[Any], Any], str]] = {
    "bare": (lambda inner: inner, lambda sent: sent, OUTER),
    "list": (lambda inner: list[inner], lambda sent: [sent], OUTER),
    "set": (lambda inner: set[inner], lambda sent: [sent], OUTER),
    "frozenset": (lambda inner: frozenset[inner], lambda sent: [sent], OUTER),
    "tuple": (lambda inner: tuple[inner, ...], lambda sent: [sent], OUTER),
    "fixed-tuple": (lambda inner: tuple[inner, int], lambda sent: [sent, 1], OUTER),
    "dict-value": (lambda inner: dict[str, inner], lambda sent: {"k": sent}, OUTER),
    "union-member": (lambda inner: inner | int, lambda sent: sent, OUTER),
    "optional": (lambda inner: inner | None, lambda sent: sent, OUTER),
    "type-alias": (
        lambda inner: typing.TypeAliasType("Shaped", inner),
        lambda sent: sent,
        OUTER,
    ),
    "generic-alias": (lambda inner: Each[inner], lambda sent: [sent], OUTER),
    "named-tuple": (named_tuple, lambda sent: [sent], OUTER),
    "typed-dict": (typed_dict, lambda sent: {"v": sent}, OWN),
    "dataclass": (data_class, lambda sent: {"v": sent}, OWN),
    "pydantic-dataclass": (pydantic_dataclass, lambda sent: {"v": sent}, OWN),
    "nested-model": (nested_model, lambda sent: {"v": sent}, OWN),
}
"""id: (the column's type around an inner type, a client's input around an inner input, whose `info.data`)."""


def declare(annotation: Any, wrapper: Any = Write) -> type[Model]:
    return type(
        "Row",
        (Model,),
        {
            "__module__": __name__,
            "__annotations__": {"id": int | None, "other": str, "v": annotation},
            "__ferro_dtos__": {"RowDto": wrapper(lambda row: (row.v,))},
            "id": Field(default=None, primary_key=True),
            "other": "o",
        },
    )


def dto(Row: type[Model], name: str, kind: str, col: Any) -> Any:
    """The class `ferro dto sync` writes for `Row.v`."""
    made = create_model(
        name, __config__=config(Row, kind=kind, extra="forbid"), v=(Any, col(Row, "v"))
    )
    made.__ferro_dto__ = (Row, name)
    return made


def with_info(value: Any, info: Any) -> Any:
    """Tags the value with the fields `info.data` holds."""
    return f"{value}|{','.join(sorted(info.data))}"


@pytest.mark.parametrize("wrapper", [Write, Update])
@pytest.mark.parametrize("shape", SHAPES)
def test_a_validator_that_takes_info_is_refused_where_it_would_read_the_row(
    shape, wrapper
):
    """Refused where the model hands the validator its own columns, which the DTO does not have.

    In a TypedDict, a dataclass or a nested model the validator sees that
    class's own fields, on the model and on the DTO alike, so it is not
    refused and both give the same value.
    """
    around, spell, data = SHAPES[shape]
    Row = declare(around(Annotated[str, AfterValidator(with_info)]), wrapper)

    if data == OUTER:
        with pytest.raises(DtoRefusal) as refused:
            Row.dtos()
        assert str(refused.value).startswith(
            "Row.v: the column's type holds with_info, a validator that takes info"
        )
        return
    kind, col = ("write", column) if wrapper is Write else ("update", update_column)
    sent = spell("a")
    assert dto(Row, "RowDto", kind, col).model_validate({"v": sent}).v == (
        Row(id=1, v=sent).v
    )


@pytest.mark.parametrize("shape", SHAPES)
def test_the_body_reader_writes_back_an_encoded_type_in_every_shape(shape):
    around, spell, _ = SHAPES[shape]
    Row = declare(around(Base64Bytes))
    sent = spell("YUdraA==")

    oracle = Row(id=1, v=sent).v
    created = Row.from_dto(
        dto(Row, "RowDto", "write", column).model_validate({"v": sent})
    )
    row = Row(id=1, v=sent)
    row.patch(
        dto(Row, "RowUpdate", "update", update_column).model_validate({"v": sent})
    )

    assert created.v == oracle
    assert row.v == oracle


@pytest.mark.parametrize("shape", SHAPES)
def test_an_iterator_is_refused_in_every_shape(shape):
    around, spell, _ = SHAPES[shape]
    Row = declare(around(Iterable[int]))
    body = dto(Row, "RowDto", "write", column).model_validate({"v": spell([1, 2])})

    with pytest.raises(TypeError) as refused:
        Row.from_dto(body)

    assert "it holds an iterator, which can be read once" in str(refused.value)


class Shade(BaseModel, frozen=True):
    color: str


class ShadeIn(BaseModel, frozen=True):
    """The same one field as Shade, under a class of the body's own."""

    color: str


@pytest.mark.parametrize(
    "shape", [shape for shape in SHAPES if shape != "union-member"]
)
def test_a_nested_class_the_column_does_not_take_is_refused_in_every_shape(shape):
    around, spell, _ = SHAPES[shape]
    Row = declare(around(Shade))
    Hand = create_model("Hand", v=(around(ShadeIn) | None, None))
    body = Hand.model_validate({"v": spell({"color": "red"})})
    row = Row(id=1, v=spell({"color": "blue"}))

    with pytest.raises(TypeError) as refused:
        row.patch(body)

    assert "a class Row.v's type does not take" in str(refused.value)


def test_the_stated_boundary_the_union_member_shape_keeps_the_models_own_error():
    """`Shade | int`: Pydantic reports the `int` member's entry too, so the model's error stands."""
    around, spell, _ = SHAPES["union-member"]
    Row = declare(around(Shade))
    Hand = create_model("Hand", v=(around(ShadeIn) | None, None))
    body = Hand.model_validate({"v": spell({"color": "red"})})
    row = Row(id=1, v=spell({"color": "blue"}))

    with pytest.raises(ValidationError):
        row.patch(body)
