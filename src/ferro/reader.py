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
    # PROTOTYPE (#1099): relation name -> the related model's reader.
    __ferro_nested__: ClassVar[dict[str, Any]] = {}

    @classmethod
    def _read_query(cls) -> Query[Self]:
        from .query.builder import ProjectedQuery, _ProjectedField

        source = Query(cls.__ferro_of__)
        fields = [_ProjectedField(c, c, ()) for c in cls.__ferro_reader_columns__]
        # PROTOTYPE (#1099): one LEFT JOIN per nested forward relation, in the
        # same statement. `<rel>__` carries the related key (presence), and
        # `<rel>__<col>` each listed column of the nested reader.
        for relation, reader in cls.__ferro_nested__.items():
            source = source.left_join(lambda row, r=relation: getattr(row, r))
            related = reader.__ferro_of__
            pk = next(n for n, f in related.__ferro_fields__.items() if f.primary_key)
            fields.append(_ProjectedField(f"{relation}__", pk, (relation,)))
            fields.extend(
                _ProjectedField(f"{relation}__{c}", c, (relation,))
                for c in reader.__ferro_reader_columns__
            )
        fields = tuple(fields)
        query = ProjectedQuery(source, fields)
        query._reader = cls
        return query  # type: ignore[return-value]

    @classmethod
    async def all(cls) -> list[Self]:
        return await cls._read_query().all()

    @classmethod
    def where(cls, predicate: Any) -> Query[Self]:
        return cls._read_query().where(predicate)


def make_reader(
    name: str,
    model: type,
    columns: tuple[str, ...],
    nested: dict[str, type[ModelReader]] | None = None,
) -> type[ModelReader]:
    """PROTOTYPE: build a reader of `model` over `columns`, in model order."""
    ordered = tuple(c for c in model.model_fields if c in columns)
    fields: dict[str, Any] = {
        c: (model.model_fields[c].annotation, copy(model.model_fields[c])) for c in ordered
    }
    for relation, reader in (nested or {}).items():
        spec = model.__ferro_relation_specs__[relation]
        nullable = model.model_fields[spec.fk_column].is_required() is False or (
            type(None) in getattr(model.model_fields[spec.fk_column].annotation, "__args__", ())
        )
        fields[relation] = (reader | None if nullable else reader, ...)
    reader = create_model(name, __base__=ModelReader, __module__=model.__module__, **fields)
    reader.__ferro_of__ = model
    reader.__ferro_reader_columns__ = ordered
    reader.__ferro_nested__ = dict(nested or {})
    return reader
