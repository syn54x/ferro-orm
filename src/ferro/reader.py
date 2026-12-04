"""PROTOTYPE (throwaway): `ModelReader`, a read-only class over some of a model's columns.

One mechanism, two spellings:

    class ArticleRead(ModelReader, of=Article):   # declared, a real type
        id: int
        avatar: Base64Bytes

    ArticleRead = Article.slice(lambda article: (article.id, article.avatar))   # runtime value

Either way the class carries the model's own `FieldInfo` for each listed
column, queries select only those columns, and rows are written straight into
`__dict__` with no validation.
"""

import types
from copy import copy
from typing import TYPE_CHECKING, Any, ClassVar, Self, Union, get_args, get_origin

import annotated_types
from pydantic import BaseModel, ConfigDict
from pydantic.fields import FieldInfo

from .base import FerroField
from .exceptions import ModelDoesNotExist
from .query import Query

if TYPE_CHECKING:
    from .query import Predicate
    from .session import Session


def _field_eq(field_name: str, value: Any) -> "Predicate[Any]":
    """Build a lambda predicate for dynamic field equality without operator style."""
    return lambda t, f=field_name, v=value: getattr(t, f) == v


class ColumnAttr:
    """What `Article.avatar` reads as on the class (prototype): the model and the column name."""

    __slots__ = ("model", "name")

    def __init__(self, model: type, name: str) -> None:
        self.model = model
        self.name = name

    def __repr__(self) -> str:
        return f"{self.model.__name__}.{self.name}"


def _shown(info: FieldInfo, *, drop_options: bool = True) -> str:
    meta = [
        m
        for m in info.metadata
        if not (drop_options and (isinstance(m, FerroField) or _is_constraint(m)))
    ]
    name = getattr(info.annotation, "__name__", None) or repr(info.annotation)
    if isinstance(info.annotation, (types.GenericAlias, types.UnionType)):
        name = repr(info.annotation)
    return f"Annotated[{name}, {', '.join(map(repr, meta))}]" if meta else name


def _is_constraint(meta: Any) -> bool:
    # A `Field(max_length=5)` option, which a reader need not repeat: rows are
    # never validated, and the class is built from the model's field anyway.
    return (
        isinstance(meta, annotated_types.BaseMetadata)
        or type(meta).__name__ == "_PydanticGeneralMetadata"
    )


def _nested_reader(annotation: Any) -> "tuple[type[ModelReader] | None, bool]":
    """Read `TeamRead` or `TeamRead | None` as (reader, optional)."""
    options = (
        get_args(annotation)
        if get_origin(annotation) in (Union, types.UnionType)
        else (annotation,)
    )
    readers = [
        o
        for o in options
        if isinstance(o, type) and getattr(o, "__ferro_of__", None) is not None
    ]
    return (readers[0] if len(readers) == 1 else None), type(None) in options


def _refuse_unreadable(name: str, of: type, columns: list[str]) -> None:
    """Refuse a column a reader cannot dump as the model does."""
    decorators = of.__pydantic_decorators__
    if decorators.model_serializers:
        raise TypeError(
            f"{name}: {of.__name__} has a @model_serializer, which reads the whole "
            f"row, so a reader over some of its columns cannot dump as "
            f"{of.__name__} does. Dump the full row with "
            f"`row.model_dump(include={{...}})` instead."
        )
    for column in columns:
        if of.__ferro_columns__[column].secret_class is not None:
            raise TypeError(
                f"{name}.{column}: {of.__name__}.{column} is a secret, and a "
                f"reader's rows are made to be sent. Leave {column!r} out of "
                f"{name}."
            )
        for decorator in decorators.field_serializers.values():
            if column in decorator.info.fields or "*" in decorator.info.fields:
                raise TypeError(
                    f"{name}.{column}: {of.__name__} serializes {column!r} "
                    f"with the method {decorator.cls_var_name}(), which a reader "
                    f"does not carry. Move it into the column's type, "
                    f"`{column}: Annotated[..., PlainSerializer(...)]`, or leave "
                    f"{column!r} out of {name}."
                )


class ReaderMetaclass(type(BaseModel)):
    """The metaclass of `ModelReader` and, through `ModelMetaclass`, of `Model`."""

    def __new__(
        mcs,
        name,
        bases,
        namespace,
        of: Any = None,
        _columns: tuple[str, ...] | None = None,
        _nested: "dict[str, type[ModelReader]] | None" = None,
        **kwargs,
    ):
        if of is None:
            # `ModelReader` itself, `Model`, and every model.
            if mcs is ReaderMetaclass and bases != (BaseModel,):
                raise TypeError(
                    f"{name} reads no table. Write "
                    f"`class {name}(ModelReader, of=<Model>)`."
                )
            return super().__new__(mcs, name, bases, namespace, **kwargs)
        if not hasattr(of, "__ferro_columns__") or not hasattr(of, "__ferro_identity__"):
            raise TypeError(
                f"{name}: of= takes a Ferro model class, got {of!r}. "
                f"Write `class {name}(ModelReader, of=<Model>)`."
            )

        relations = of.__ferro_relation_specs__
        nested: dict[str, tuple[type, str]] = {}
        if _columns is None:
            # The declared spelling: read the user's fields as Pydantic reads
            # them, then hold each to the model's.
            declared = super().__new__(mcs, name, (BaseModel,), dict(namespace)).model_fields
            columns = []
            for field, info in declared.items():
                if field in relations:
                    reader, optional = _nested_reader(info.annotation)
                    spec = relations[field]
                    target = spec.target
                    if reader is None or reader.__ferro_of__ is not target:
                        raise TypeError(
                            f"{name}.{field}: {of.__name__}.{field} is a relation "
                            f"to {target.__name__}, so the field must be a reader "
                            f"of {target.__name__}. Write `{field}: <a ModelReader "
                            f"with of={target.__name__}>"
                            f"{' | None' if spec.nullable else ''}`."
                        )
                    if spec.nullable and not optional:
                        raise TypeError(
                            f"{name}.{field}: {of.__name__}.{spec.fk_column} is "
                            f"nullable, so the related row can be missing. Write "
                            f"`{field}: {reader.__name__} | None`."
                        )
                    nested[field] = (reader, spec.fk_column)
                    continue
                if field not in of.__ferro_columns__ or field not in of.model_fields:
                    if field in getattr(of, "__ferro_reverse_specs__", {}):
                        raise TypeError(
                            f"{name}.{field}: {of.__name__}.{field} is a list of "
                            f"related rows, which one query cannot load beside "
                            f"its owner. Leave it out and fetch the rows with "
                            f"their own reader."
                        )
                    raise TypeError(
                        f"{name}.{field}: {of.__name__} has no column {field!r}. "
                        f"Its columns are {', '.join(of.__ferro_columns__)}; name "
                        f"one of them or remove the field."
                    )
                theirs = of.model_fields[field]
                kept = [m for m in theirs.metadata if not isinstance(m, FerroField)]
                if (
                    info.annotation != theirs.annotation
                    or any(m not in kept for m in info.metadata)
                    or any(m not in info.metadata and not _is_constraint(m) for m in kept)
                ):
                    raise TypeError(
                        f"{name}.{field} is declared "
                        f"{_shown(info, drop_options=False)} but "
                        f"{of.__name__}.{field} is {_shown(theirs)}. Write "
                        f"`{field}: {_shown(theirs)}`, as {of.__name__} declares it."
                    )
                columns.append(field)
        else:
            columns = list(_columns)
            for field, reader in (_nested or {}).items():
                spec = relations.get(field)
                if spec is None or getattr(reader, "__ferro_of__", None) is not spec.target:
                    raise TypeError(
                        f"{name}: {field}= takes a reader of the model "
                        f"{of.__name__}.{field} points at."
                    )
                nested[field] = (reader, spec.fk_column)
            for field in columns:
                if field not in of.__ferro_columns__ or field not in of.model_fields:
                    raise TypeError(
                        f"{name}: {of.__name__} has no column {field!r}. Its "
                        f"columns are {', '.join(of.__ferro_columns__)}."
                    )
        if not columns:
            raise TypeError(f"{name} lists no column of {of.__name__}; list at least one.")
        # Model declaration order, whatever order the reader lists them in.
        columns = [field for field in of.model_fields if field in columns]
        _refuse_unreadable(name, of, columns)

        # The class Pydantic builds: the model's own FieldInfo per column, so
        # its encoders, serializers in the type, title and `exclude` survive.
        built: dict[str, Any] = {
            key: value
            for key, value in namespace.items()
            if key in ("__module__", "__qualname__", "__doc__", "__firstlineno__")
        }
        annotations: dict[str, Any] = {}
        for field in columns:
            info = of.model_fields[field]
            annotations[field] = info.annotation
            built[field] = copy(info)
        for field, (reader, _) in nested.items():
            annotations[field] = (
                reader | None if relations[field].nullable else reader
            )
        built["__annotations__"] = annotations
        cls = super().__new__(mcs, name, bases, built, **kwargs)
        cls.__ferro_of__ = of
        cls.__ferro_reader_columns__ = tuple(columns)
        cls.__ferro_nested__ = nested
        cls.__ferro_pk__ = of.__ferro_pk__
        return cls


class ModelReader(BaseModel, metaclass=ReaderMetaclass):
    """A class whose rows are read from a model's table: the reads every model has.

    `Model` extends it with the table itself (registry, schema, migrations),
    writes and the session's identity map. A subclass declared with
    `of=<Model>` is a read-only view of some of that model's columns.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    __ferro_of__: ClassVar[Any] = None
    __ferro_reader_columns__: ClassVar[tuple[str, ...]] = ()
    __ferro_nested__: ClassVar[dict[str, tuple[type, str]]] = {}
    __ferro_pk__: ClassVar[str | None] = None

    @classmethod
    def _read_query(
        cls, *, using: str | None = None, session: "Session | None" = None
    ) -> Query[Self]:
        """The query every read on this class starts from. `Model` overrides it."""
        from .query.builder import ProjectedQuery, _ProjectedField

        of = cls.__ferro_of__
        if of is None:
            raise TypeError(
                f"{cls.__name__} reads no table. Declare it with "
                f"`class {cls.__name__}(ModelReader, of=<Model>)`."
            )
        source = Query(of, using=using, session=session)
        fields = [_ProjectedField(c, c, ()) for c in cls.__ferro_reader_columns__]
        # shortcut: one level of nesting, upgrade to a recursive walk when a
        # nested reader may itself nest.
        for relation, (reader, fk_column) in cls.__ferro_nested__.items():
            source = source.left_join(lambda row, r=relation: getattr(row, r))
            # The owner's key column says whether there is a related row.
            fields.append(_ProjectedField(f"{relation}__", fk_column, ()))
            fields.extend(
                _ProjectedField(f"{relation}__{c}", c, (relation,))
                for c in reader.__ferro_reader_columns__
            )
        query = ProjectedQuery(source, tuple(fields))
        query._reader = cls
        return query  # type: ignore[return-value]

    @classmethod
    def _ferro_construct(cls, values: dict[str, Any]) -> Self:
        row = cls.__new__(cls)
        object.__setattr__(row, "__dict__", values)
        object.__setattr__(row, "__pydantic_fields_set__", set(values))
        object.__setattr__(row, "__pydantic_extra__", None)
        object.__setattr__(row, "__pydantic_private__", None)
        return row

    @classmethod
    def _ferro_finish(cls, row: Any) -> Self:
        """Move a hydrated record's values from its extras into `__dict__`.

        The core writes a record's values into `__pydantic_extra__`; a reader
        declares its fields, so they belong in `__dict__`.
        shortcut: a Python pass per row, upgrade to a core hydrator that
        writes `__dict__` (and builds nested readers) when this is kept.
        """
        values = row.__pydantic_extra__
        object.__setattr__(row, "__pydantic_extra__", None)
        for relation, (reader, _) in cls.__ferro_nested__.items():
            present = values.pop(f"{relation}__") is not None
            nested = {
                c: values.pop(f"{relation}__{c}") for c in reader.__ferro_reader_columns__
            }
            values[relation] = reader._ferro_construct(nested) if present else None
        if cls.__ferro_nested__:
            object.__setattr__(row, "__pydantic_fields_set__", set(values))
        row.__dict__.update(values)
        return row

    @classmethod
    async def all(
        cls, *, using: str | None = None, session: "Session | None" = None
    ) -> list[Self]:
        """Fetch every row of the table.

        Args:
            using: The named connection to read from. Defaults to `None`, the
                session's connection.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            One instance per row, in the order the database returns them.

        Examples:
            ```python {test=run prelude=reference}
            authors = await Author.all()
            assert sorted(author.name for author in authors) == ["Ada Lovelace", "Grace Hopper"]
            ```
        """
        return await cls._read_query(using=using, session=session).all()

    @classmethod
    async def get(cls, pk: Any, *, session: "Session | None" = None) -> Self:
        """Fetch one record by primary key.

        Args:
            pk: The primary key value to look up.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            The record whose primary key is `pk`.

        Raises:
            ModelDoesNotExist: No row has that key. Use
                [`get_or_none`][ferro.Model.get_or_none] to get `None` instead.
            RuntimeError: The model declares no primary key.

        Examples:
            ```python {test=run prelude=reference}
            author = await Author.get(1)
            assert author.name == "Ada Lovelace"
            ```
        """
        instance = await cls.get_or_none(pk, session=session)
        if instance is None:
            raise ModelDoesNotExist(cls.__ferro_of__ or cls, pk)
        return instance

    @classmethod
    async def get_or_none(
        cls, pk: Any, *, session: "Session | None" = None
    ) -> Self | None:
        """Fetch one record by primary key, or `None` when no row has it.

        Args:
            pk: The primary key value to look up.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            The record whose primary key is `pk`, or `None`.

        Raises:
            RuntimeError: The model declares no primary key.

        Examples:
            ```python {test=run prelude=reference}
            assert await Author.get_or_none(99) is None
            ```
        """
        pk_field_name = cls.__ferro_pk__
        if pk_field_name is None:
            raise RuntimeError(f"Model {cls.__name__} does not define a primary key")

        return await cls.where(_field_eq(pk_field_name, pk), session=session).first()

    @classmethod
    def where(
        cls, predicate: "Predicate[Self]", *, session: "Session | None" = None
    ) -> Query[Self]:
        """Start a query filtered by a lambda predicate.

        The lambda receives a stand-in for one row; comparing its fields
        builds the SQL condition. Name the parameter after the model, in
        lowercase. A field name the model does not declare raises when the
        query is built. See [Queries](../guide/queries.md#filtering-with-where).

        Args:
            predicate: A lambda that takes the row stand-in and returns a
                condition, such as `lambda post: post.views > 1000`.
            session: The session the query runs in. Defaults to `None`, the
                session opened by the enclosing `async with engines.session():`.

        Returns:
            A query over the matching rows; nothing runs until you await one
                of its methods, such as [`all`][ferro.query.builder.Query.all].

        Examples:
            ```python {test=run prelude=reference}
            popular = await Post.where(lambda post: post.views > 1000).all()
            assert [post.title for post in popular] == ["Notes on the Analytical Engine"]
            ```
        """
        return cls._read_query(session=session).where(predicate)


def build_slice(
    model: type, selectors: tuple[Any, ...], nested: "dict[str, type[ModelReader]]"
) -> type[ModelReader]:
    """Build the reader `Model.slice()` returns: the declared spelling, made at run time."""
    from .query.builder import _resolve_projection_selector

    if len(selectors) == 1 and callable(selectors[0]) and not isinstance(selectors[0], ColumnAttr):
        fields = _resolve_projection_selector(selectors[0], model)
        if any(field.path or field.agg or field.name != field.column for field in fields):
            raise TypeError(
                f"{model.__name__}.slice() lists {model.__name__}'s own columns. "
                f"For a related row pass its reader by the relation's name, "
                f"`{model.__name__}.slice(lambda ..., <relation>=<Reader>)`."
            )
        columns = tuple(field.column for field in fields)
    else:
        columns = ()
        for selector in selectors:
            if isinstance(selector, ColumnAttr) and selector.model is model:
                columns += (selector.name,)
            elif isinstance(selector, str):
                columns += (selector,)
            else:
                raise TypeError(
                    f"{model.__name__}.slice() takes a lambda that lists columns, "
                    f"`{model.__name__}.slice(lambda row: (row.id, row.name))`, "
                    f"got {selector!r}."
                )
    return ReaderMetaclass(
        f"{model.__name__}Slice",
        (ModelReader,),
        {"__module__": model.__module__},
        of=model,
        _columns=columns,
        _nested=nested,
    )
