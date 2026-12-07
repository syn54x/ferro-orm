"""PROTOTYPE (throwaway, #1098): a model reader whose rows the core fills.

A sibling of `Model`: a Pydantic class carrying the model's own `FieldInfo`
for each listed column, whose fetch selects only those columns and passes
the reader as the record class, so the Rust core writes each row.
"""

import functools
import warnings
import operator
from copy import copy
from typing import get_args
from typing import Any, ClassVar, Self

from pydantic import BaseModel, ConfigDict, create_model
from pydantic._internal._model_construction import ModelMetaclass

from pydantic_core import PydanticUndefined

from .query import Query


def _own(cls: type, slot: str, name: str):
    """A built reader's own value, else AttributeError.

    Pydantic reads `getattr(cls, field)` as a bare field's default while it
    builds the class, so a property must answer nothing until the builder
    has set its slot, or a column named dto_kind would default to "read".
    """
    try:
        return cls.__dict__[slot]
    except KeyError:
        raise AttributeError(name) from None


class _ReaderMeta(ModelMetaclass):
    """PROTOTYPE: `class R(ModelReader, of=Model)` returns the reader the one builder makes.

    The dto_* properties live here, so the class answers and a row never does.
    """

    @property
    def dto_name(cls) -> str:
        return _own(cls, "__ferro_dto_name__", "dto_name")

    @property
    def dto_kind(cls) -> str:
        return _own(cls, "__ferro_dto_kind__", "dto_kind")

    @property
    def dto_model(cls) -> type:
        return _own(cls, "__ferro_of__", "dto_model")

    @property
    def dto_columns(cls) -> tuple[str, ...]:
        return _own(cls, "__ferro_reader_columns__", "dto_columns")

    def __new__(mcs, name, bases, namespace, of=None, **kwargs):
        if of is None:
            return super().__new__(mcs, name, bases, namespace, **kwargs)
        # Read the declared fields as Pydantic reads them, then build from the columns.
        declared = ModelMetaclass(name, (BaseModel,), dict(namespace)).model_fields
        reader = make_reader(name, of, tuple(declared))
        for field, info in declared.items():
            if info.annotation != reader.model_fields[field].annotation:
                raise TypeError(
                    f"{name}.{field} is declared {info.annotation!r}; write "
                    f"`{field}: {reader.model_fields[field].annotation!r}`."
                )
        reader.__module__ = namespace["__module__"]
        reader.__qualname__ = namespace["__qualname__"]
        return reader


class ModelReader(BaseModel, metaclass=_ReaderMeta):
    """PROTOTYPE: a read-only class over some of a model's columns."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    __ferro_of__: ClassVar[Any] = None
    __ferro_reader_columns__: ClassVar[tuple[str, ...]] = ()

    @classmethod
    def _read_query(cls) -> Query[Self]:
        from .query.builder import ProjectedQuery, _ProjectedField

        source = Query(cls.__ferro_of__)
        fields = tuple(_ProjectedField(c, c, ()) for c in cls.__ferro_reader_columns__)
        query = ProjectedQuery(source, fields)
        query._reader = cls
        return query  # type: ignore[return-value]

    @classmethod
    async def all(cls) -> list[Self]:
        return await cls._read_query().all()

    @classmethod
    def where(cls, predicate: Any) -> Query[Self]:
        return cls._read_query().where(predicate)


def make_reader(name: str, model: type, columns: tuple[str, ...]) -> type[ModelReader]:
    """PROTOTYPE: build a reader of `model` over `columns`, in model order."""
    ordered = tuple(c for c in model.model_fields if c in columns)
    fields = {c: (model.model_fields[c].annotation, copy(model.model_fields[c])) for c in ordered}
    key = model.__ferro_pk__ if hasattr(model, "__ferro_pk__") else None
    if key in fields:  # the key is typed without None
        info = copy(model.model_fields[key])
        info.annotation = functools.reduce(operator.or_, [a for a in get_args(info.annotation) if a is not type(None)] or [info.annotation])
        info.default = PydanticUndefined
        fields[key] = (info.annotation, info)
    with warnings.catch_warnings():
        # A column may share a dto_* property's name; it reads as the column on a row.
        warnings.filterwarnings("ignore", message=r'Field name ".*" in ".*" shadows an attribute in parent "ModelReader"')
        reader = create_model(name, __base__=ModelReader, __module__=model.__module__, **fields)
    reader.__ferro_of__ = model
    reader.__ferro_reader_columns__ = ordered
    reader.__ferro_dto_name__ = name
    reader.__ferro_dto_kind__ = "read"
    return reader
