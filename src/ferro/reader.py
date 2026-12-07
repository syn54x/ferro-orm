"""PROTOTYPE (throwaway, #1098): a model reader whose rows the core fills.

A sibling of `Model`: a Pydantic class carrying the model's own `FieldInfo`
for each listed column, whose fetch selects only those columns and passes
the reader as the record class, so the Rust core writes each row.
"""

from copy import copy
from typing import Any, ClassVar, Self

from pydantic import BaseModel, ConfigDict, create_model

from .query import Query


class ModelReader(BaseModel):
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
    reader = create_model(name, __base__=ModelReader, __module__=model.__module__, **fields)
    reader.__ferro_of__ = model
    reader.__ferro_reader_columns__ = ordered
    return reader
