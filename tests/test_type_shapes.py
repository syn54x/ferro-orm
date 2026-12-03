"""Every shape a column's type can nest a value in, run over both walks of a column's type.

The `info` refusal at `ferro dto sync` walks a write or update column's type
for a validator that takes `info`; the body reader of `from_dto` and `patch`
walks it for an encoded type to write back. Both run over `SHAPES`, so a
shape added for one walk is tried on the other.
"""

import dataclasses
import typing
from typing import Annotated, Any, Callable, NamedTuple, TypedDict

import pytest
from pydantic import AfterValidator, Base64Bytes, create_model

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


SHAPES: dict[str, tuple[Callable[[Any], Any], Callable[[Any], Any]]] = {
    "bare": (lambda inner: inner, lambda sent: sent),
    "list": (lambda inner: list[inner], lambda sent: [sent]),
    "set": (lambda inner: set[inner], lambda sent: [sent]),
    "frozenset": (lambda inner: frozenset[inner], lambda sent: [sent]),
    "tuple": (lambda inner: tuple[inner, ...], lambda sent: [sent]),
    "fixed-tuple": (lambda inner: tuple[inner, int], lambda sent: [sent, 1]),
    "dict-value": (lambda inner: dict[str, inner], lambda sent: {"k": sent}),
    "union-member": (lambda inner: inner | int, lambda sent: sent),
    "optional": (lambda inner: inner | None, lambda sent: sent),
    "type-alias": (
        lambda inner: typing.TypeAliasType("Shaped", inner),
        lambda sent: sent,
    ),
    "generic-alias": (lambda inner: Each[inner], lambda sent: [sent]),
    "named-tuple": (named_tuple, lambda sent: [sent]),
    "typed-dict": (typed_dict, lambda sent: {"v": sent}),
    "dataclass": (data_class, lambda sent: {"v": sent}),
}
"""id: (the column's type around an inner type, a client's input around an inner input)."""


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


def with_info(value: Any, info: Any) -> Any:
    return value


@pytest.mark.parametrize("wrapper", [Write, Update])
@pytest.mark.parametrize("shape", SHAPES)
def test_a_validator_that_takes_info_is_refused_in_every_shape(shape, wrapper):
    around, _ = SHAPES[shape]
    Row = declare(around(Annotated[str, AfterValidator(with_info)]), wrapper)

    with pytest.raises(DtoRefusal) as refused:
        Row.dtos()

    assert str(refused.value).startswith(
        "Row.v: the column's type holds with_info, a validator that takes info"
    )


@pytest.mark.parametrize("shape", SHAPES)
def test_the_body_reader_writes_back_an_encoded_type_in_every_shape(shape):
    around, spell = SHAPES[shape]
    Row = declare(around(Base64Bytes))
    sent = spell("YUdraA==")

    def dto(name: str, kind: str, col: Any) -> Any:
        made = create_model(
            name,
            __config__=config(Row, kind=kind, extra="forbid"),
            v=(Any, col(Row, "v")),
        )
        made.__ferro_dto__ = (Row, name)
        return made

    oracle = Row(id=1, v=sent).v
    created = Row.from_dto(dto("RowDto", "write", column).model_validate({"v": sent}))
    row = Row(id=1, v=sent)
    row.patch(dto("RowUpdate", "update", update_column).model_validate({"v": sent}))

    assert created.v == oracle
    assert row.v == oracle
