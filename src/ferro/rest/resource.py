"""How one model is served over HTTP, with no web framework in it."""

from collections.abc import Callable, Mapping, Sequence
import difflib
from typing import Any, Generic, TypeVar

from ferro._core import connection_backend
from ferro.columns import secret_class_from_annotation
from ferro.dto import Read, _listed_names, add_column_fix
from ferro.exceptions import ModelDoesNotExist
from ferro.models import _field_eq
from ferro.query.nodes import Predicate, _row_name, _snake
from ferro.reader import ModelReader
from ferro.rest._page import Page, decode_page_cursor, encode_page_cursor
from ferro.rest._problems import Problem, not_found
from ferro.session import current_session

R = TypeVar("R", bound=ModelReader[Any])

MAX_LIMIT = 100
"""The most rows one page answers."""

LIST_PARAMETERS = ("sort", "limit", "after")
"""The query parameters a list route reads itself, besides its filters."""

INVALID_SORT = "https://ferro-orm.x54.sh/reference/problems/invalid-sort/"
"""The type of the problem a `sort=` the list does not sort by answers."""

UNKNOWN_QUERY_PARAMETER = (
    "https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/"
)
"""The type of the problem a query parameter the list does not read answers."""


CONTEXT_ARGUMENT = "ferro_context"
"""The handler argument a router hands the context in, and its Litestar dependency key."""


def _joined(names: Sequence[str]) -> str:
    """The names as a sentence lists them: `likes, published_at and id`."""
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} and {names[-1]}"


def context_refusal(router: str, resource: "Resource[Any]", recipe: str) -> str:
    """The refusal of a router over a resource that reads request values, built without `context=`.

    `recipe` is the framework's one-line context function, `{keys}` standing
    for the dict it returns.
    """
    keys = sorted(resource.context_keys)
    returned = "{" + ", ".join(f'"{key}": ...' for key in keys) + "}"
    return (
        f"{router} cannot serve the {resource.model.__name__} resource without "
        f"context=: its scope reads {_joined([repr(key) for key in keys])} from "
        f"the request context. Fix it: pass context=, "
        f"{recipe.format(keys=returned)}."
    )


def query_filters(
    filter_columns: Sequence[str], query: Mapping[str, str], parsed: Mapping[str, Any]
) -> dict[str, Any]:
    """The `filters` a list request hands `page`: every query parameter but the list's own.

    A filter column's value is the one the framework parsed, in `parsed`;
    any other name keeps its raw text, so `page` refuses it.
    """
    return {
        name: parsed[name] if name in filter_columns else query[name]
        for name in dict.fromkeys(query)
        if name not in LIST_PARAMETERS
    }


def _listed_columns(model: type[Any], option: str, columns: Any) -> tuple[str, ...]:
    """The model columns an option's lambda lists, refusing anything else with the fix."""
    if columns is None:
        return ()
    if not callable(columns):
        row = _snake(model.__name__)
        raise TypeError(
            f"Resource({model.__name__}, {option}={columns!r}) needs a lambda that "
            f"lists columns: pass one, as {option}=lambda {row}: ({row}.id,)"
        )
    row = _row_name(columns, model)
    where = f"Resource({model.__name__}, {option}=...)"
    names = _listed_names(where, Read(columns), row)
    for name in names:
        if name in model.model_fields:
            continue
        relation = getattr(model, "__ferro_relations__", {}).get(name)
        foreign_key = getattr(relation, "fk_column", None)
        close = difflib.get_close_matches(name, list(model.model_fields), n=1)
        if foreign_key:
            fix = f"list its foreign-key column {row}.{foreign_key} instead"
        elif close:
            fix = f"list {row}.{close[0]} if you meant it, or drop {row}.{name}"
        else:
            fix = f"drop {row}.{name}"
        raise TypeError(
            f"{where} lists {row}.{name}, which is not a column of "
            f"{model.__name__}: {fix} from {option}=."
        )
    return tuple(names)


def _sort_columns(model: type[Any], read: type[Any], sorts: Any) -> tuple[str, ...]:
    """The columns `sorts=` lists, refusing one the read DTO does not list, naming the line to add."""
    row = _row_name(sorts, model)
    names = _listed_columns(model, "sorts", sorts)
    for name in names:
        if name not in read.dto_columns:
            raise TypeError(
                f"Resource({model.__name__}, sorts=...) lists {row}.{name}, which "
                f"{read.__name__} does not list, and a page cursor reads its "
                f"position from the columns {read.__name__} fetches. Fix it: "
                f"{add_column_fix(read, name)}, or drop {row}.{name} from sorts=."
            )
    return names


def _filter_columns(model: type[Any], filters: Any) -> tuple[str, ...]:
    """The columns `filters=` lists, refusing a secret one or one a list parameter names."""
    row = _row_name(filters, model)
    where = f"Resource({model.__name__}, filters=...)"
    names = _listed_columns(model, "filters", filters)
    for name in names:
        if secret_class_from_annotation(model.model_fields[name].annotation):
            raise TypeError(
                f"{where} lists {row}.{name}, a secret column, whose value a "
                f"client could find one request at a time by filtering on it: "
                f"drop {row}.{name} from filters=."
            )
        if name in LIST_PARAMETERS:
            raise TypeError(
                f"{where} lists {row}.{name}, but the list route reads the "
                f"query parameter {name}= itself: drop {row}.{name} from filters=."
            )
    return names


def _scope_columns(model: type[Any], scope: Mapping[str, str] | None) -> dict[str, str]:
    """The scope's column-to-key mapping, refusing a column the model does not have."""
    scope = dict(scope or {})
    for column, key in scope.items():
        if column not in model.model_fields:
            raise TypeError(
                f"Resource({model.__name__}, scope={{{column!r}: {key!r}}}) names "
                f"{column}, which is not a column of {model.__name__}. Map one of "
                f"its columns to the context key instead: "
                f"{_joined(list(model.model_fields))}."
            )
    return scope


def _refuse_where(model: type[Any], where: Any) -> None:
    """Refuse a `where=` that is not a lambda predicate, naming the lambda form."""
    if where is not None and not callable(where):
        row = _snake(model.__name__)
        raise TypeError(
            f"Resource({model.__name__}, where={where!r}) needs a lambda predicate "
            f"over the model: pass one, as where=lambda {row}: {row}.<column> == "
            "<value>."
        )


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
            f"Resource({model.__name__}, read={getattr(read, '__name__', read)}): "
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
    [`get`][ferro.rest.Resource.get] the way the router does, and
    [`count`][ferro.rest.Resource.count]. Each reads only the rows its
    `scope` and `where` reach. The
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
    filter_columns: tuple[str, ...]
    """The columns a list may be filtered on by equality, as `filters=` lists them."""
    sort_columns: tuple[str, ...]
    """The columns a list may be sorted by, as `sorts=` lists them; the primary key is always allowed too."""
    scope: Mapping[str, str]
    """Each column every row the resource reads must match, mapped to the context key holding its value; empty when none."""
    where: Predicate[Any] | None
    """The lambda predicate every row the resource reads must meet, or `None`."""
    context_keys: frozenset[str]
    """The keys of the request context the resource reads."""

    def __init__(
        self,
        model: type[Any],
        *,
        read: type[R],
        filters: Callable[[Any], tuple[Any, ...]] | None = None,
        sorts: Callable[[Any], tuple[Any, ...]] | None = None,
        scope: Mapping[str, str] | None = None,
        where: Predicate[Any] | None = None,
    ) -> None:
        """Describe how a model is served.

        Args:
            model: The model whose rows the resource serves.
            read: One of the model's read DTOs, which every answer is made
                of. It lists the primary key, since a page resumes from its
                last row's key.
            filters: A lambda over the model, its parameter named after the
                model, returning a tuple of the columns a list may be
                filtered on by equality, as
                `lambda article: (article.status, article.author_id)`.
                Defaults to `None`, no filter.
            sorts: A lambda over the model, as `filters`, returning a tuple
                of the columns a list may be sorted by, each one `read`
                lists. Defaults to `None`, the primary key alone.
            scope: A mapping from a column of the model to a key of the
                request context, as `{"author_id": "author_id"}`: every row
                the resource reads has that column equal to the context's
                value. The column need not be one `read` lists. Defaults to
                `None`, no scope.
            where: A lambda predicate over the model, its parameter named
                after the model, that every row the resource reads must meet,
                combined with the scope by `AND`, as
                `lambda article: article.is_draft == False`. Defaults to
                `None`.

        Raises:
            TypeError: `read` is not a read DTO of `model`, naming the
                model's read DTOs, or it does not list the primary key or a
                column `sorts` lists, naming the column to add; or `filters`
                lists a secret column or one named `sort`, `limit` or
                `after`, naming the column to drop; or either lambda lists
                anything but a tuple of the model's columns; or `scope`
                names a column the model does not have, naming its columns;
                or `where` is not callable, naming the lambda form.
        """
        _refuse_read(model, read)
        self.scope = _scope_columns(model, scope)
        _refuse_where(model, where)
        self.where = where
        self.context_keys = frozenset(self.scope.values())
        self.model = model
        self.read = read
        self._key: str = model.__ferro_pk__
        self.filter_columns = _filter_columns(model, filters)
        self.sort_columns = _sort_columns(model, read, sorts)
        self._sortable = (
            self.sort_columns
            if self._key in self.sort_columns
            else (*self.sort_columns, self._key)
        )

    def _refuse_unfiltered_on(self, using: str | None) -> None:
        """Refuse to serve on SQLite rows that row security would hide on Postgres.

        SQLite applies no row policy, so a model with row security and no
        scope, or one the read DTO nests, would answer every row.

        Args:
            using: The connection the resource reads on, `None` for the
                default one.

        Raises:
            TypeError: The connection is SQLite and the model declares row
                security with no scope, or the read DTO nests a model that
                declares it; it names the fixes.
        """
        if connection_backend(using) != "sqlite":
            return
        model = self.model.__name__
        if self.model.__ferro_rls__ is not None and not self.scope:
            raise TypeError(
                f"Resource({model}) serves {model}, which declares row security, "
                f"on SQLite, which does not apply row security, so it would answer "
                f"every {model} row. Fix it: declare scope= on the resource, "
                f"mapping the column its row policies compare to the request "
                f"context key holding its value, or serve {model} on Postgres."
            )
        for field, reader in self.read.__ferro_nested__.items():
            nested = reader.dto_model
            if nested.__ferro_rls__ is not None:
                name = f"{self.read.__name__}.{field}"
                raise TypeError(
                    f"{name} nests {nested.__name__}, which declares row "
                    f"security, on SQLite, which does not apply row security, so "
                    f"it would answer {nested.__name__} rows its policies hide. "
                    f"Fix it: drop the nesting of {field} from "
                    f"{self.read.__name__} and serve {nested.__name__} through its "
                    f"own router, or serve on Postgres."
                )

    def _reachable(self, context: Mapping[str, Any]) -> Predicate[Any] | None:
        """The predicate of the rows a context may reach: the scope and the `where`.

        Every method calls it before its first statement.

        Args:
            context: The request's values.

        Returns:
            The scope and the `where`, joined by `AND`, for `Model.where` or a
                read DTO's `where`; `None` when the resource has neither, so
                every row is reachable.

        Raises:
            ValueError: `context` has no value, or `None`, for a key the
                scope reads.
            TypeError: The current session runs on SQLite, which does not
                apply the row security the model or a nested one declares.
        """
        values: dict[str, Any] = {}
        for column, key in self.scope.items():
            value = context.get(key)
            if value is None:
                found = "holds None for" if key in context else "has no value for"
                raise ValueError(
                    f"The request context {found} the key {key!r}, which the "
                    f"scope of the {self.model.__name__} resource reads. Fix it: "
                    f"return {key!r} from the router's context= function, with "
                    f"a value that is not None."
                )
            values[column] = value
        session = current_session()
        self._refuse_unfiltered_on(None if session is None else session.connection_name)
        where = self.where
        if not values and where is None:
            return None

        def reachable(*row: Any) -> Any:
            # `*row` so a refusal names the row after the model.
            conditions = [
                getattr(row[0], column) == value for column, value in values.items()
            ]
            if where is not None:
                conditions.append(where(row[0]))
            node = conditions[0]
            for condition in conditions[1:]:
                node = node & condition
            return node

        return reachable

    def _invalid_sort(self, detail: str) -> Problem:
        """The invalid-sort problem, its detail naming what this list sorts by."""
        return Problem(
            INVALID_SORT,
            "Invalid sort",
            422,
            f"{detail}; it sorts by {_joined(self._sortable)}.",
        )

    def _order(self, sort: str | None) -> tuple[str, ...]:
        """The sort a `sort=` text asks for, the primary key last, or the invalid-sort problem."""
        if sort is None:
            return (self._key,)
        order: list[str] = []
        for item in sort.split(","):
            name = item.removeprefix("-")
            if not name:
                raise self._invalid_sort("The sort= text has an empty column")
            if name not in self._sortable:
                raise self._invalid_sort(
                    f"The sort= column {name} is not one this list sorts by"
                )
            if any(named.removeprefix("-") == name for named in order):
                raise self._invalid_sort(
                    f"The sort= column {name} is named more than once"
                )
            order.append(item)
        if not any(named.removeprefix("-") == self._key for named in order):
            order.append(self._key)
        return tuple(order)

    async def page(
        self,
        context: Mapping[str, Any],
        *,
        sort: str | None = None,
        filters: Mapping[str, Any] | None = None,
        limit: int = 50,
        after: str | None = None,
    ) -> Page[R]:
        """Answer one page of rows, in the order `sort` asks for.

        Args:
            context: The request's values, the dict the router's `context=`
                function returns; `{}` for a resource with no scope.
            sort: The `sort=` text: comma-separated column names, each one
                `sorts=` lists or the primary key, a leading `-` for
                descending, as `-likes,published_at`. The primary key is
                appended unless named. Defaults to `None`, the primary key
                ascending.
            filters: A mapping from each column `filters=` lists to the
                value it must equal. An entry whose value is `None` is
                skipped. Defaults to `None`, no filter.
            limit: The most rows to answer, from 1 to 100. Defaults to 50.
            after: The page cursor a previous page gave as `next_cursor`,
                under the same `sort`. Defaults to `None`, the first page.

        Returns:
            The page's rows, and the cursor of the next page, or `None` on
                the last page.

        Raises:
            ValueError: `limit` is not from 1 to 100, or `context` has no
                value, or `None`, for a key the scope reads.
            TypeError: The session runs on SQLite and the model, or one the
                read DTO nests, declares row security the resource does not
                scope; it names the fixes.
            Problem: The unknown-query-parameter problem (422), for a
                `filters` name `filters=` does not list; the invalid-sort
                problem (422), for a `sort` this list does not sort by; or
                the invalid-cursor problem (422), for an `after` this list
                did not give out under `sort`. Each is raised before any
                statement is sent.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto
            from ferro.rest import Resource

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            posts = Resource(Post, read=PostCard, sorts=lambda post: (post.title,))
            first = await posts.page({}, sort="-title", limit=1)
            rest = await posts.page({}, sort="-title", limit=1, after=first.next_cursor)
            assert [card.id for card in first.items + rest.items] == [2, 1]
            assert rest.next_cursor is None
            ```
        """
        reachable = self._reachable(context)
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError(
                f"limit must be from 1 to {MAX_LIMIT}, got {limit}: a page answers "
                f"at least one row and at most {MAX_LIMIT}"
            )
        filters = filters or {}
        for name in filters:
            if name not in self.filter_columns:
                reads = _joined([*self.filter_columns, *LIST_PARAMETERS])
                raise Problem(
                    UNKNOWN_QUERY_PARAMETER,
                    "Unknown query parameter",
                    422,
                    f"The query parameter {name} is not one this list reads; it "
                    f"reads {reads}.",
                )
        order = self._order(sort)
        query = self.read._query()
        if reachable is not None:
            query = query.where(reachable)
        for name, value in filters.items():
            if value is not None:
                query = query.where(_field_eq(name, value))
        for item in order:
            descending = item.startswith("-")
            query = query.order_by(
                item.removeprefix("-"), "desc" if descending else "asc"
            )
        if after is not None:
            query = query.after(decode_page_cursor(after, sort=order, reader=self.read))
        # One row past the page says whether a next page exists.
        rows = await query.limit(limit + 1).all()
        items = rows[:limit]
        next_cursor = (
            encode_page_cursor(order, query.position_of(items[-1]))
            if len(rows) > limit
            else None
        )
        # Built without validation: each row is answered as the reader filled it.
        page = Page[self.read]  # ty: ignore[invalid-type-form]
        return page.model_construct(items=items, next_cursor=next_cursor)

    async def get(self, context: Mapping[str, Any], pk: Any) -> R:
        """Answer the row whose primary key is `pk`, when the context may reach it.

        Args:
            context: The request's values, the dict the router's `context=`
                function returns; `{}` for a resource with no scope.
            pk: The primary key to look up.

        Returns:
            The read DTO row.

        Raises:
            Problem: The not-found problem (404), when no row has `pk`, or
                the row is outside the scope or the `where`: a client cannot
                tell the two apart.
            ValueError: `context` has no value, or `None`, for a key the
                scope reads.
            TypeError: The session runs on SQLite and the model, or one the
                read DTO nests, declares row security the resource does not
                scope; it names the fixes.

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
        query = self.read._query()
        reachable = self._reachable(context)
        if reachable is not None:
            query = query.where(reachable)
        row = await query.where(_field_eq(self._key, pk)).first()
        if row is None:
            raise not_found(ModelDoesNotExist(self.model, pk))
        return row

    async def count(self, context: Mapping[str, Any]) -> int:
        """Count the rows the context may reach, under the scope and the `where`.

        No route serves it; a route you write calls it.

        Args:
            context: The request's values, the dict the router's `context=`
                function returns; `{}` for a resource with no scope.

        Returns:
            The number of rows.

        Raises:
            ValueError: `context` has no value, or `None`, for a key the
                scope reads.
            TypeError: The session runs on SQLite and the model, or one the
                read DTO nests, declares row security the resource does not
                scope; it names the fixes.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Read, create_dto
            from ferro.rest import Resource

            PostCard = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
            popular = Resource(Post, read=PostCard, where=lambda post: post.views > 1000)
            assert await popular.count({}) == 1
            ```
        """
        reachable = self._reachable(context)
        query = self.model.select()
        if reachable is not None:
            query = query.where(reachable)
        return await query.count()
