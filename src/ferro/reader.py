"""Model readers: the class a read DTO resolves to, which fetches only the columns it lists.

A reader is a sibling of `Model`, never its base or subclass. It owns no
table: it borrows the bound model's table, columns, key and hydration
converters, and its query is the model's query projected to its columns,
which hands the reader to the core as the record class, so the core fills
each row directly, with no validator run and no Python pass after the
fetch. `reader_from_dto` is the one builder of a reader class.
"""

from __future__ import annotations

import operator
import types
from copy import copy
from functools import reduce
from typing import (
    TYPE_CHECKING,
    Any,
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

from .dto import Dto, DtoKind
from .exceptions import ModelDoesNotExist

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
    """The metaclass of a model reader: the class answers what DTO it is, a row never does."""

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

    A reader may not list a secret column, a column the model sends through
    a `@field_serializer` method, or any column of a model with a
    `@model_serializer`; `create_dto` refuses each, naming the fix.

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
    """

    model_config = ConfigDict(frozen=True)

    @classmethod
    def _query(
        cls, *, using: str | None = None, session: Session | None = None
    ) -> Query[Self]:
        """The model's query projected to the reader's columns, filling reader rows."""
        # The model's own select(), so a model a migration data step swapped
        # out refuses its readers as it refuses itself.
        query = cls.dto_model.select(*cls.dto_columns, session=session)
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


def _key_field(info: FieldInfo) -> FieldInfo:
    """The model's key field as a reader declares it: required, and never `None`."""
    key = copy(info)
    annotation = info.annotation
    if get_origin(annotation) in (Union, types.UnionType):
        kept = [arg for arg in get_args(annotation) if arg is not types.NoneType]
        annotation = reduce(operator.or_, kept)
    key.annotation = annotation
    key.default = PydanticUndefined
    key.default_factory = None
    # The copy shares the model's dict; a new one leaves the model's field as it is.
    key._attributes_set = {
        name: value
        for name, value in info._attributes_set.items()
        if name not in ("default", "default_factory", "annotation")
    }
    return key


def reader_from_dto(dto: Dto) -> type[ModelReader[Any]]:
    """Make the model reader class of a resolved read DTO.

    Args:
        dto: The checked record of a read DTO.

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
    namespace = {
        "__module__": model.__module__,
        "__qualname__": dto.name,
        "__annotations__": {column: info.annotation for column, info in fields.items()},
        "model_config": ConfigDict({**model.model_config, "frozen": True}),
        **fields,
    }
    reader = types.new_class(
        dto.name,
        (ModelReader[model],),  # ty: ignore[invalid-type-form]
        {},
        lambda body: body.update(namespace),
    )
    type.__setattr__(reader, "__ferro_dto__", dto)
    return reader
