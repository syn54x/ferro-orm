"""How one model is served over HTTP, with no web framework in it."""

from collections.abc import Mapping
from typing import Any, Generic, TypeVar

from ferro.exceptions import ModelDoesNotExist
from ferro.query.nodes import _snake
from ferro.reader import ModelReader
from ferro.rest._page import Page, decode_page_cursor, encode_page_cursor
from ferro.rest._problems import problem_for

R = TypeVar("R", bound=ModelReader[Any])

MAX_LIMIT = 100
"""The most rows one page answers."""


def _is_read_dto(read: Any) -> bool:
    """Whether a value is a read DTO class, as `create_dto` or a class statement makes one."""
    return (
        isinstance(read, type)
        and issubclass(read, ModelReader)
        and "__ferro_dto__" in read.__dict__
    )


def _refuse_read(model: type, read: Any) -> None:
    """Refuse a read DTO the resource cannot serve, naming the fix."""
    if not _is_read_dto(read) or read.dto_model is not model:
        names = [
            name
            for name, dto in model.dtos().items()  # ty: ignore[unresolved-attribute]
            if _is_read_dto(dto)
        ]
        listed = ", ".join(names) if names else "none"
        what = (
            f"{read.__name__} is a read DTO of {read.dto_model.__name__}, not of "
            f"{model.__name__}"
            if _is_read_dto(read)
            else f"{getattr(read, '__name__', repr(read))} is not a read DTO"
        )
        raise TypeError(
            f"Resource({model.__name__}, read={getattr(read, '__name__', read)!r}): "
            f"{what}. Pass a read DTO of {model.__name__}: one it declares "
            f"({listed}), or a class declared on ModelReader[{model.__name__}]."
        )
    key = model.__ferro_pk__
    if key not in read.dto_columns:
        row = _snake(model.__name__)
        raise TypeError(
            f"Resource({model.__name__}, read={read.__name__}): {read.__name__} does "
            f"not list {model.__name__}'s primary key, so a page of its rows has no "
            f"position to resume from. List it: add {row}.{key} to its Read lambda, "
            f"or declare the {key} field on its class."
        )


class Resource(Generic[R]):
    """How one model is served over HTTP: its read DTO, its list and its get.

    A resource holds no web framework. A framework router,
    [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] or
    [`LitestarRouter`][ferro.rest.litestar.LitestarRouter], serves its routes,
    and a route you write calls [`page`][ferro.rest.Resource.page] and
    [`get`][ferro.rest.Resource.get] the way the router does. The
    [REST router guide](../guide/rest-router.md) shows a whole app.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Read, create_dto
        from ferro.rest import Resource

        PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
        posts = Resource(Post, read=PostCard)
        card = await posts.get({}, 2)
        assert card.title == "The Education of a Computer"
        ```
    """

    model: type[Any]
    """The model whose rows the resource serves."""
    read: type[R]
    """The read DTO every answer is made of."""

    def __init__(self, model: type[Any], *, read: type[R]) -> None:
        """Describe how a model is served.

        Args:
            model: The model whose rows the resource serves.
            read: One of the model's read DTOs, which every answer is made
                of. It lists the primary key, since a page resumes from its
                last row's key.

        Raises:
            TypeError: `read` is not a read DTO of `model`, naming the
                model's read DTOs, or it does not list the primary key,
                naming the column to add.
        """
        _refuse_read(model, read)
        self.model = model
        self.read = read
        self._key: str = model.__ferro_pk__
        self._sort: tuple[str, ...] = (self._key,)

    async def page(
        self,
        context: Mapping[str, Any],
        *,
        limit: int = 50,
        after: str | None = None,
    ) -> Page[R]:
        """Answer one page of rows, ordered by the primary key.

        Args:
            context: The request's values. Send `{}`.
            limit: The most rows to answer, from 1 to 100. Defaults to 50.
            after: The page cursor a previous page gave as `next_cursor`.
                Defaults to `None`, the first page.

        Returns:
            The page's rows, and the cursor of the next page, or `None` on
                the last page.

        Raises:
            ValueError: `limit` is not from 1 to 100.
            Problem: The invalid-cursor problem (422), for an `after` this
                list did not give out.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto
            from ferro.rest import Resource

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            posts = Resource(Post, read=PostCard)
            first = await posts.page({}, limit=1)
            rest = await posts.page({}, limit=1, after=first.next_cursor)
            assert [card.id for card in first.items + rest.items] == [1, 2]
            assert rest.next_cursor is None
            ```
        """
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError(
                f"limit must be from 1 to {MAX_LIMIT}, got {limit}: a page answers "
                f"at least one row and at most {MAX_LIMIT}"
            )
        query = self.read._query().order_by(self._key)
        if after is not None:
            query = query.after(
                decode_page_cursor(after, sort=self._sort, reader=self.read)
            )
        # One row past the page says whether a next page exists.
        rows = await query.limit(limit + 1).all()
        items = rows[:limit]
        next_cursor = (
            encode_page_cursor(self._sort, query.position_of(items[-1]))
            if len(rows) > limit
            else None
        )
        # Built without validation: each row is answered as the reader filled it.
        page = Page[self.read]  # ty: ignore[invalid-type-form]
        return page.model_construct(items=items, next_cursor=next_cursor)

    async def get(self, context: Mapping[str, Any], pk: Any) -> R:
        """Answer the row whose primary key is `pk`.

        Args:
            context: The request's values. Send `{}`.
            pk: The primary key to look up.

        Returns:
            The read DTO row.

        Raises:
            Problem: The not-found problem (404), when no row has `pk`.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto
            from ferro.rest import Problem, Resource

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            try:
                await Resource(Post, read=PostCard).get({}, 99)
            except Problem as missing:
                assert missing.status == 404
            else:
                raise AssertionError("expected Problem")
            ```
        """
        try:
            return await self.read.get(pk)
        except ModelDoesNotExist as error:
            problem = problem_for(error)
            assert problem is not None
            raise problem from error
