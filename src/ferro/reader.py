"""Model readers: the class a read DTO resolves to, which fetches only the columns it lists.

A reader is a sibling of `Model`, never its base or subclass. It owns no
table: it borrows the bound model's table, columns, key and hydration
converters, and its query is the model's query projected to its columns,
which hands the reader to the core as the record class, so the core fills
each row directly, with no validator run and no Python pass after the
fetch. `reader_from_dto` is the one builder of a reader class.
"""

from __future__ import annotations

import dataclasses
import inspect
import operator
import sys
import types
from collections.abc import Mapping
from copy import copy
from functools import reduce
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Generic,
    NoReturn,
    Self,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
)

from pydantic import BaseModel, ConfigDict
from pydantic._internal._model_construction import ModelMetaclass
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from ._annotation_utils import annotation_allows_none
from .base import ForwardRelation
from .dto import (
    Dto,
    DtoKind,
    Read,
    _field_line,
    _related_model,
    _resolve_dto,
    _target_name,
    declared_field_refusal,
)
from .exceptions import ModelDoesNotExist
from .model_input import _CLASS_BODY
from .query.nodes import _snake

if TYPE_CHECKING:
    from .models import Model
    from .query import Predicate, Query
    from .session import Session

M = TypeVar("M", bound="Model")
R = TypeVar("R", bound="ModelReader[Any]")


def _record(cls: type) -> Dto:
    """The checked DTO record a reader class keeps; none on `ModelReader` itself.

    The builder sets it after Pydantic has built the class: while Pydantic
    builds it, it reads `getattr(cls, field)` as a bare field's default, so a
    property that answered then would become the default of a column named
    `dto_kind`.
    """
    dto = cls.__dict__.get("__ferro_dto__")
    if dto is None:
        raise AttributeError(
            f"{cls.__name__} is not a model reader of a DTO: make one with "
            "create_dto(name, Model, Read(...)), or take it from Model.dtos()"
        )
    return dto


class _ModelReaderMeta(ModelMetaclass):
    """The metaclass of a model reader: the class answers what DTO it is, a row never does.

    A class statement on `ModelReader[<Model>]` returns the reader
    `reader_from_dto` builds for the fields it declares; `ModelReader`
    itself, Pydantic's parametrized `ModelReader[<Model>]` and the builder's
    own class are built as usual.
    """

    def __new__(
        mcs,
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        /,
        _ferro_built: bool = False,
        **kwargs: Any,
    ) -> type:
        if (
            _ferro_built
            or "__pydantic_generic_metadata__" in kwargs
            or not any(isinstance(base, _ModelReaderMeta) for base in bases)
        ):
            return super().__new__(mcs, name, bases, namespace, **kwargs)
        # The class statement's own frame, for an annotation written as a string.
        return _declared_reader(
            name, bases, namespace, sys._getframe(1).f_locals, settings=kwargs
        )

    @property
    def dto_name(cls) -> str:
        """The DTO's name: the class's own name."""
        return _record(cls).name

    @property
    def dto_kind(cls) -> DtoKind:
        """Always `"read"`: a reader carries saved rows out."""
        return _record(cls).kind

    @property
    def dto_model(cls: type[ModelReader[M]]) -> type[M]:
        """The model whose table the reader reads."""
        return cast("type[M]", _record(cls).model)

    @property
    def dto_columns(cls) -> tuple[str, ...]:
        """The field names the reader selects, in the order the model declares them."""
        return _record(cls).columns


class ModelReader(BaseModel, Generic[M], metaclass=_ModelReaderMeta):
    """A read DTO's class: it fetches only the columns it lists, from its model's table.

    `create_dto(name, Model, Read(...))`, and a `Read` in the model's
    `__ferro_dtos__`, return a subclass of `ModelReader[Model]` named as the
    DTO. A reader owns no table; it reads the bound model's. Its fields are
    the listed columns, in the order the model declares them, each as the
    model declares it, except the primary key, which is typed without
    `None`, since a reader only reads saved rows.

    The class answers what DTO it is through `dto_name`, `dto_kind`
    (`"read"`), `dto_model` and `dto_columns` (field names in the model's
    order); `ModelReader` itself and a row answer none of them, so a column
    may share any of those names.

    A reader's query selects only its columns, and its filter may use any
    column of the model, listed or not. A row is filled as stored, with no
    validator run, so a row saved before a rule was tightened still reads,
    and it dumps exactly as the model dumps the same columns. A row is
    frozen and stays out of the session's identity map; `save()`, `delete()`
    and `patch()` are refused, naming the model fetch to use instead.

    A reader made with `Read(..., nested=...)` carries each nested forward
    relation as a field after its columns, holding a row of the related
    model's reader, loaded in the same statement through a `LEFT JOIN`, or
    `None` where the foreign key is `NULL`.

    A reader may not list a secret column, a column the model sends through
    a `@field_serializer` method, or any column of a model with a
    `@model_serializer`; `create_dto` refuses each, naming the fix.

    For a reader a type checker can name, declare it as a class of your own
    on `ModelReader[<Model>]`, listing each column by annotation, typed as
    the model types it and without its options, the key without `None`. A
    field annotated with a reader of a forward-related model nests it. The
    class is the reader `create_dto` makes for the same columns; a field the
    reader would type differently, or anything in the body but the fields
    and a docstring, is refused when the class is defined, naming the line
    to write. A model setting, as a class keyword or in `model_config`, is
    accepted only when it restates the reader's own, the model's
    `model_config` with `frozen=True`; any other is refused, naming it.
    [`Model.dtos`][ferro.Model.dtos] does not list it.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import ModelReader, Read, create_dto

        PostCard = create_dto("PostCard", Post, Read(lambda post: (post.title, post.id)))
        assert issubclass(PostCard, ModelReader[Post])
        assert (PostCard.dto_name, PostCard.dto_kind) == ("PostCard", "read")
        assert (PostCard.dto_model, PostCard.dto_columns) == (Post, ("id", "title"))

        card = await PostCard.get(1)
        assert card.model_dump() == {"id": 1, "title": "Notes on the Analytical Engine"}
        ```

        The same kind of reader, declared as a class of your own:

        ```python {test=run prelude=reference}
        from ferro import ModelReader


        class AuthorCard(ModelReader[Author]):
            id: int
            name: str


        card = await AuthorCard.get(2)
        assert isinstance(card, AuthorCard)
        assert card.model_dump() == {"id": 2, "name": "Grace Hopper"}
        assert AuthorCard.dto_columns == ("id", "name")
        ```
    """

    model_config = ConfigDict(frozen=True)

    __ferro_nested__: ClassVar[Mapping[str, type[ModelReader[Any]]]] = (
        types.MappingProxyType({})
    )
    """Each nested forward relation, mapped to the related model's reader class."""

    @classmethod
    def _query(
        cls, *, using: str | None = None, session: Session | None = None
    ) -> Query[Self]:
        """The model's query projected to the reader's columns, filling reader rows."""
        # The model's own select(), so a model a migration data step swapped
        # out refuses its readers as it refuses itself.
        query = cls.dto_model.select(*cls.dto_columns, session=session)
        for index, (relation, reader) in enumerate(cls.__ferro_nested__.items()):
            key = reader.dto_model.__ferro_pk__
            query = query._nesting(
                index, relation, cast("str", key), reader.dto_columns
            )
        if using is not None:
            query._using = using
        # A projected query, which the type checker reads as returning `Row`.
        return cast("Query[Self]", query._records_of(cls))

    @classmethod
    async def _by_key(
        cls, pk: Any, *, using: str | None = None, session: Session | None = None
    ) -> Self | None:
        from .models import _field_eq

        model = cls.dto_model
        key = model.__ferro_pk__
        if key is None:
            raise RuntimeError(f"Model {model.__name__} does not define a primary key")
        query = cls._query(using=using, session=session).where(_field_eq(key, pk))
        return await query.first()

    @classmethod
    async def get(cls, pk: Any, *, session: Session | None = None) -> Self:
        """Fetch one row by primary key.

        Args:
            pk: The primary key value to look up.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            The reader row whose primary key is `pk`.

        Raises:
            ModelDoesNotExist: No row has that key; it names the bound model.
                Use [`get_or_none`][ferro.ModelReader.get_or_none] to get
                `None` instead.
            RuntimeError: The model declares no primary key.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            card = await PostCard.get(2)
            assert card.title == "The Education of a Computer"
            ```
        """
        row = await cls._by_key(pk, session=session)
        if row is None:
            raise ModelDoesNotExist(cls.dto_model, pk)
        return row

    @classmethod
    async def get_or_none(
        cls, pk: Any, *, session: Session | None = None
    ) -> Self | None:
        """Fetch one row by primary key, or `None` when no row has it.

        Args:
            pk: The primary key value to look up.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            The reader row whose primary key is `pk`, or `None`.

        Raises:
            RuntimeError: The model declares no primary key.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            assert await PostCard.get_or_none(99) is None
            ```
        """
        return await cls._by_key(pk, session=session)

    @classmethod
    async def all(
        cls, *, using: str | None = None, session: Session | None = None
    ) -> list[Self]:
        """Fetch every row of the model's table, as reader rows.

        Args:
            using: The named connection to read from. Defaults to `None`, the
                session's connection.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            One reader row per row, in the order the database returns them.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            cards = await PostCard.all()
            assert sorted(card.id for card in cards) == [1, 2]
            ```
        """
        return await cls._query(using=using, session=session).all()

    @classmethod
    def where(
        cls, predicate: Predicate[Any], *, session: Session | None = None
    ) -> Query[Self]:
        """Start a query of reader rows, filtered by a lambda predicate.

        The lambda takes a stand-in for one row of the model, its parameter
        named after the model, and may use any of the model's columns,
        whether the reader lists it or not; the query selects only the
        reader's columns. Its terminals (`all`, `first`, `count`, `exists`,
        and paging with `order_by`, `after` and `before`) return reader rows.

        Args:
            predicate: A lambda that takes the row stand-in and returns a
                condition, such as `lambda post: post.views > 1000`.
            session: The session the query runs in. Defaults to `None`, the
                session opened by the enclosing `async with engines.session():`.

        Returns:
            A query over the matching rows; nothing runs until you await one
                of its methods.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            popular = await PostCard.where(lambda post: post.views > 1000).all()
            assert [card.model_dump() for card in popular] == [
                {"id": 1, "title": "Notes on the Analytical Engine"}
            ]
            ```
        """
        return cls._query(session=session).where(predicate)

    @classmethod
    def using(cls, name: str) -> ReaderConnection[Self]:
        """Read through this reader on a named connection.

        Args:
            name: The connection's name, as given to `connect(..., name=...)`.

        Returns:
            An object with the reader's `get`, `get_or_none`, `all` and
                `where`, each running on `name`.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, connect, create_dto, engines

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            await connect("sqlite::memory:", name="archive", auto_migrate=True)
            async with engines.session("archive"):
                mary = await Author.using("archive").create(name="Mary Somerville", email="mary@example.com")
                await Post.using("archive").create(title="On Comets", author_id=mary.id)
                archived = await PostCard.using("archive").all()

            assert [card.title for card in archived] == ["On Comets"]
            ```
        """
        return ReaderConnection(cls, name)

    def save(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Refuse to save: a reader row is read-only.

        Args:
            *args: Ignored; the call always raises.
            **kwargs: Ignored; the call always raises.

        Raises:
            TypeError: Always, naming the model fetch to save through instead.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            card = await PostCard.get(1)
            try:
                await card.save()
            except TypeError as refused:
                assert "`await Post.get(1)`" in str(refused)
            else:
                raise AssertionError("expected TypeError")
            ```
        """
        raise self._read_only("save")

    def delete(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Refuse to delete: a reader row is read-only.

        Args:
            *args: Ignored; the call always raises.
            **kwargs: Ignored; the call always raises.

        Raises:
            TypeError: Always, naming the model fetch to delete through instead.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            card = await PostCard.get(1)
            try:
                await card.delete()
            except TypeError as refused:
                assert "call delete() on it" in str(refused)
            else:
                raise AssertionError("expected TypeError")
            ```
        """
        raise self._read_only("delete")

    def patch(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Refuse a partial update: a reader row is read-only.

        Args:
            *args: Ignored; the call always raises.
            **kwargs: Ignored; the call always raises.

        Raises:
            TypeError: Always, naming the model fetch to patch through instead.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            card = await PostCard.get(1)
            try:
                card.patch({"title": "Renamed"})
            except TypeError as refused:
                assert "call patch() on it" in str(refused)
            else:
                raise AssertionError("expected TypeError")
            ```
        """
        raise self._read_only("patch")

    def _read_only(self, method: str) -> TypeError:
        cls = type(self)
        model = cls.dto_model
        key = model.__ferro_pk__
        shown = repr(self.__dict__[key]) if key in cls.dto_columns else "<key>"
        return TypeError(
            f"{cls.__name__} rows are read-only: fetch the row with "
            f"`await {model.__name__}.get({shown})` and call {method}() on it"
        )


class ReaderConnection(Generic[R]):
    """A model reader's reads bound to one named connection.

    [`ModelReader.using`][ferro.ModelReader.using] returns one. Each method
    behaves like the reader's class method of the same name and runs on the
    bound connection.
    """

    def __init__(self, reader: type[R], name: str) -> None:
        """Bind a reader class to a connection.

        Args:
            reader: The reader class.
            name: The name of the connection to run on.
        """
        self._reader = reader
        self._name = name

    async def get(self, pk: Any) -> R:
        """Fetch one row by primary key on the connection.

        Args:
            pk: The primary key value to look up.

        Returns:
            The reader row whose primary key is `pk`.

        Raises:
            ModelDoesNotExist: No row has that key.
        """
        row = await self.get_or_none(pk)
        if row is None:
            raise ModelDoesNotExist(self._reader.dto_model, pk)
        return row

    async def get_or_none(self, pk: Any) -> R | None:
        """Fetch one row by primary key on the connection, or `None`.

        Args:
            pk: The primary key value to look up.

        Returns:
            The reader row whose primary key is `pk`, or `None`.
        """
        return await self._reader._by_key(pk, using=self._name)

    async def all(self) -> list[R]:
        """Fetch every row of the model's table on the connection.

        Returns:
            One reader row per row.
        """
        return await self._reader.all(using=self._name)

    def where(self, predicate: Predicate[Any]) -> Query[R]:
        """Start a query of reader rows on the connection, filtered by a lambda predicate.

        Args:
            predicate: A lambda that takes the row stand-in and returns a
                condition.

        Returns:
            A query over the matching rows.
        """
        return self._reader._query(using=self._name).where(predicate)


def _without_none(annotation: Any) -> Any:
    """An annotation with `None` taken out of its union: `int` for `int | None`."""
    if get_origin(annotation) in (Union, types.UnionType):
        kept = [arg for arg in get_args(annotation) if arg is not types.NoneType]
        return reduce(operator.or_, kept)
    return annotation


def _key_field(info: FieldInfo) -> FieldInfo:
    """The model's key field as a reader declares it: required, and never `None`."""
    key = copy(info)
    key.annotation = _without_none(info.annotation)
    key.default = PydanticUndefined
    key.default_factory = None
    # The copy shares the model's dict; a new one leaves the model's field as it is.
    key._attributes_set = {
        name: value
        for name, value in info._attributes_set.items()
        if name not in ("default", "default_factory", "annotation")
    }
    return key


def reader_from_dto(
    dto: Dto, *, nested_readers: Mapping[str, type[ModelReader[Any]]] | None = None
) -> type[ModelReader[Any]]:
    """Make the model reader class of a resolved read DTO.

    Args:
        dto: The checked record of a read DTO.
        nested_readers: The reader class of each relation `dto.nested` names,
            taken in place of the read DTO the related model's `dtos()`
            gives under that name. Defaults to `None`, resolving each name.

    Returns:
        A `ModelReader[dto.model]` subclass named `dto.name`, whose fields
            are the DTO's columns in the model's order, each carrying the
            model's own field, its key typed without `None`, and whose
            `model_config` is the model's with `frozen=True`.

    Raises:
        TypeError: The DTO is not a read DTO.
    """
    if dto.kind != "read":
        raise TypeError(f"{dto.name} is a {dto.kind} DTO, which has no model reader")
    model = dto.model
    fields = {column: copy(model.model_fields[column]) for column in dto.columns}
    if model.__ferro_pk__ in fields:
        fields[model.__ferro_pk__] = _key_field(fields[model.__ferro_pk__])
    annotations: dict[str, Any] = {
        column: info.annotation for column, info in fields.items()
    }
    nested: dict[str, type[ModelReader[Any]]] = {}
    for relation, name in dto.nested.items():
        forward = _relations(model)[relation]
        if nested_readers is None:
            related = cast("type[Model]", _related_model(forward))
            row_reader = cast("type[ModelReader[Any]]", related.dtos()[name])
        else:
            row_reader = nested_readers[relation]
        optional = _key_is_nullable(model, forward)
        refusal = nested_reader_refusal(
            model,
            relation,
            row_reader,
            optional=optional,
            where=f"{dto.name}.{relation}",
        )
        if refusal is not None:
            raise TypeError(refusal)
        nested[relation] = row_reader
        # Required, with no default: a fetched row always says whether it has one.
        annotations[relation] = row_reader | None if optional else row_reader
    namespace = {
        "__module__": model.__module__,
        "__qualname__": dto.name,
        "__annotations__": annotations,
        "model_config": ConfigDict({**model.model_config, "frozen": True}),
        **fields,
    }
    reader = types.new_class(
        dto.name,
        (ModelReader[model],),  # ty: ignore[invalid-type-form]
        {"_ferro_built": True},
        lambda body: body.update(namespace),
    )
    type.__setattr__(reader, "__ferro_dto__", dto)
    type.__setattr__(reader, "__ferro_nested__", types.MappingProxyType(nested))
    return reader


def _relations(model: type[Model]) -> Mapping[str, Any]:
    """The relations a model declares, by name."""
    return getattr(model, "__ferro_relations__", {})


def _key_is_nullable(model: type[Model], forward: ForwardRelation) -> bool:
    """Whether the foreign-key column a forward relation reads allows `None`."""
    return annotation_allows_none(model.model_fields[forward.fk_column].annotation)


def _bound_model(reader: object) -> type | None:
    """The model a `ModelReader[M]` subclass is bound to, or `None` for anything else.

    Read from the generic binding every reader carries, made by
    `reader_from_dto` or declared as `class ArticleCard(ModelReader[Article])`.
    """
    if not (isinstance(reader, type) and issubclass(reader, ModelReader)):
        return None
    for cls in reader.__mro__:
        binding = cls.__dict__.get("__pydantic_generic_metadata__") or {}
        if binding.get("origin") is ModelReader and binding.get("args"):
            return binding["args"][0]
    return None


def nested_reader_refusal(
    model: type[Model], relation: str, reader: object, *, optional: bool, where: str
) -> str | None:
    """Check one nested reader field against the forward relation it loads.

    A nested reader must be a reader of the model the relation reaches that
    nests nothing itself, and it is optional exactly when the relation's
    foreign-key column allows `None`.

    Args:
        model: The model whose reader nests.
        relation: The forward relation the field loads, such as `"author"`.
        reader: The reader the field holds, without `| None`.
        optional: Whether the field is declared `| None`.
        where: The field, as a refusal names it, such as `ArticleCard.author`.

    Returns:
        `None` when the field matches, else the refusal, which ends with the
            line to write in place of the field.
    """
    forward = _relations(model).get(relation)
    row = f"{_snake(model.__name__)}.{relation}"
    if not isinstance(forward, ForwardRelation):
        return (
            f"{where} nests {row}, which is not a forward relation of "
            f"{model.__name__}: nest only a forward relation, or leave {relation} out"
        )
    target = _related_model(forward)
    target_name = _target_name(forward)
    nullable = _key_is_nullable(model, forward)
    none = " | None" if nullable else ""
    if target is None or _bound_model(reader) is not target:
        shown = getattr(reader, "__name__", repr(reader))
        return (
            f"{where} nests {shown} as {row}, which is not a reader of "
            f"{target_name}, the model {row} reaches. Write "
            f"`{relation}: <a reader of {target_name}>{none}`."
        )
    nested_reader = cast("type[ModelReader[Any]]", reader)
    name = nested_reader.__name__
    if nested_reader.__ferro_nested__:
        return (
            f"{where} nests {name} as {row}, which itself nests: nesting is one "
            f"level deep. Write `{relation}: <a reader of {target_name} without "
            f"nested=>{none}`."
        )
    if optional != nullable:
        fk_column = f"{model.__name__}.{forward.fk_column}"
        why = (
            f"{fk_column} allows None, so a row may have no {relation}"
            if nullable
            else f"{fk_column} does not allow None, so every row has its {relation}"
        )
        declared = f"{name} | None" if optional else name
        return (
            f"{where} declares {row} as {declared}, but {why}. "
            f"Write `{relation}: {name}{none}`."
        )
    return None


# A reader the developer declares, `class ArticleCard(ModelReader[Article])`.


def _declared_reader(
    name: str,
    bases: tuple[type, ...],
    namespace: dict[str, Any],
    local_names: Mapping[str, Any],
    *,
    settings: Mapping[str, Any],
) -> type[ModelReader[Any]]:
    """Check a class declared on `ModelReader[<Model>]` and build its reader.

    Args:
        name: The class's name.
        bases: The class's bases.
        namespace: The class body.
        local_names: The names the class statement sees, for an annotation
            written as a string.
        settings: The model settings given as keywords on the class line.

    Returns:
        The reader `reader_from_dto` builds for the declared fields, under
            the class's `__module__`, `__qualname__`, `__doc__` and
            `__firstlineno__`.

    Raises:
        TypeError: The class line binds no model, a model setting differs
            from the reader's, the body holds anything but the model's
            columns and forward relations restated, or a field is declared
            differently from the reader's field; each names the fix.
    """
    model = _declared_model(name, bases)
    _refuse_unheld_settings(name, model, settings, keyword=True)
    config = namespace.get("model_config")
    if isinstance(config, Mapping):
        _refuse_unheld_settings(name, model, config, keyword=False)
    # A plain class reads the body's annotations as Python evaluates them.
    probe = type(name, (), dict(namespace))
    annotations = inspect.get_annotations(probe, eval_str=True, locals=local_names)
    for key, value in namespace.items():
        if key == "model_config" and isinstance(value, Mapping):
            continue
        if key not in _CLASS_BODY and key not in annotations:
            what = "a method" if hasattr(type(value), "__get__") else "an attribute"
            _refuse_not_a_column(name, key, model, what)
    for key, annotation in annotations.items():
        if annotation is ClassVar or get_origin(annotation) is ClassVar:
            _refuse_not_a_column(name, key, model, "a ClassVar")
    relations = _relations(model)
    nesting = [
        key for key in relations if key in annotations
        and isinstance(relations[key], ForwardRelation)
    ]  # fmt: skip
    columns = [key for key in annotations if key not in nesting]
    if not columns:
        key = model.__ferro_pk__ or next(iter(model.model_fields))
        field = model.model_fields[key]
        line = _field_line(
            key, _key_field(field) if key == model.__ferro_pk__ else field
        )
        raise TypeError(
            f"class {name}(ModelReader[{model.__name__}]) lists no column: declare "
            f"each column it reads by annotation, such as `{line}`."
        )
    dto = _resolve_dto(
        name,
        model,
        Read(lambda *row: tuple(getattr(row[0], column) for column in columns)),
        where=name,
        declared_class=True,
    )
    nested: dict[str, type[ModelReader[Any]]] = {}
    for relation in nesting:
        annotation = annotations[relation]
        reader = _without_none(annotation)
        refusal = nested_reader_refusal(
            model,
            relation,
            reader,
            optional=annotation_allows_none(annotation),
            where=f"{name}.{relation}",
        )
        if refusal is not None:
            raise TypeError(refusal)
        nested[relation] = reader
    dto = dataclasses.replace(
        dto,
        nested=types.MappingProxyType(
            {relation: reader.dto_name for relation, reader in nested.items()}
        ),
    )
    built = reader_from_dto(dto, nested_readers=nested)
    for field, annotation in annotations.items():
        declared = (
            FieldInfo.from_annotated_attribute(annotation, namespace[field])
            if field in namespace
            else FieldInfo.from_annotation(annotation)
        )
        refusal = declared_field_refusal(
            f"{name}.{field}",
            field,
            declared,
            built.model_fields[field],
            source=f"the reader of {model.__name__}",
        )
        if refusal is not None:
            raise TypeError(refusal)
    for attribute in ("__module__", "__qualname__", "__doc__"):
        type.__setattr__(built, attribute, namespace.get(attribute))
    # Python 3.13+ records the class line, which `inspect.getsource` reads.
    if "__firstlineno__" in namespace:
        type.__setattr__(built, "__firstlineno__", namespace["__firstlineno__"])
    return built


def _refuse_unheld_settings(
    name: str, model: type[Model], settings: Mapping[str, Any], *, keyword: bool
) -> None:
    """Refuse a model setting a declared reader does not hold, naming the fix.

    A reader holds its model's `model_config` with `frozen=True`, so a
    setting that restates it is honoured and any other is refused, whether
    written as a class keyword or in the body's `model_config`.

    Args:
        name: The class's name.
        model: The model the reader reads.
        settings: The settings the class gives.
        keyword: Whether they are class keywords rather than `model_config`.
    """
    held = {**model.model_config, "frozen": True}
    model_name = model.__name__
    for key, value in settings.items():
        if key in held and held[key] == value:
            continue
        setting = f"{key}={value!r}"
        change = ""
        if key not in ConfigDict.__annotations__:
            reason = f"{key} is not a Pydantic model setting"
        elif key == "frozen":
            reason = "a reader's rows are always frozen"
        else:
            sets = f"sets {key}={held[key]!r}" if key in held else f"does not set {key}"
            reason = f"a reader takes {model_name}'s model_config, which {sets}"
            change = (
                f" To change it for {model_name} and its readers, set it in "
                f"{model_name}'s model_config."
            )
        if keyword:
            where = f"class {name}(ModelReader[{model_name}], {setting})"
            remove = f"{setting} from the class line"
        else:
            where = f"{name}.model_config"
            remove = f"{key!r} from {name}.model_config"
        raise TypeError(
            f"{where} sets {setting}, but {reason}. Remove {remove}.{change}"
        )


def _declared_model(name: str, bases: tuple[type, ...]) -> type[Model]:
    """The model a declared reader's class line binds, refusing any other line."""
    from .models import Model

    def shown(base: type) -> str:
        bound = None if "__ferro_dto__" in base.__dict__ else _bound_model(base)
        if bound is None:
            return base.__name__
        return f"ModelReader[{getattr(bound, '__name__', repr(bound))}]"

    where = f"class {name}({', '.join(shown(base) for base in bases)})"
    fix = (
        f"declare it as class {name}(ModelReader[<Model>]), with the Model whose "
        "columns it reads in place of <Model>."
    )
    parent = next((base for base in bases if "__ferro_dto__" in base.__dict__), None)
    if parent is not None:
        model = _record(parent).model.__name__
        raise TypeError(
            f"{where} subclasses {parent.__name__}, a model reader: declare it as "
            f"class {name}(ModelReader[{model}]) and list each column it reads."
        )
    reader_base = next(base for base in bases if isinstance(base, _ModelReaderMeta))
    model = _bound_model(reader_base)
    if model is None:
        raise TypeError(f"{where} names no model: {fix}")
    if not (isinstance(model, type) and issubclass(model, Model)):
        raise TypeError(
            f"{where} binds {getattr(model, '__name__', repr(model))}, which is not "
            f"a Model: {fix}"
        )
    if len(bases) > 1:
        other = next(base for base in bases if base is not reader_base)
        raise TypeError(
            f"{where} has a second base, {other.__name__}: declare it as class "
            f"{name}(ModelReader[{model.__name__}]), and write a class of your "
            "own for what is not a column."
        )
    return model


def _refuse_not_a_column(name: str, key: str, model: type, what: str) -> NoReturn:
    """Refuse a class body entry that is not a column of the reader's model."""
    raise TypeError(
        f"{name}.{key} is {what}, which is not a column of {model.__name__}: a "
        "model reader lists its model's columns by annotation and nothing else. "
        "For a value that is not a column, write a class of your own and fill it "
        "from the reader's rows."
    )
