"""The one exception a route answers as an RFC 9457 problem body, and Ferro's errors as problems."""

import re
from typing import Any, NotRequired, TypedDict

from ferro._core import (
    _ddl_check_constraint_name,
    _ddl_fk_name,
    _ddl_single_unique_name,
)
from ferro.exceptions import (
    CheckViolationError,
    DataError,
    FerroError,
    ForeignKeyViolationError,
    ModelDoesNotExist,
    NotNullViolationError,
    UniqueViolationError,
)
from ferro.registry import REGISTRY

NOT_FOUND = "https://ferro-orm.x54.sh/reference/problems/not-found/"
"""The type of the problem a missing row answers."""

CONFLICT = "https://ferro-orm.x54.sh/reference/problems/conflict/"
"""The type of the problem a write that conflicts with another row answers."""

INVALID_VALUE = "https://ferro-orm.x54.sh/reference/problems/invalid-value/"
"""The type of the problem a write the database refuses a value of answers."""

NO_REFERENCE = "This change would leave a reference to a row that does not exist."
"""The detail of a foreign-key conflict that names no field."""

PROBLEM_JSON = "application/problem+json"
"""The media type of every problem body."""


class ProblemBody(TypedDict):
    """The JSON a problem answers, which each router documents its problem responses with."""

    type: str
    title: str
    status: int
    detail: str
    field: NotRequired[str]


class Problem(Exception):
    """An error a route answers as an RFC 9457 problem body.

    Raise it from a route, or from code a route calls, and an app with
    [`install`][ferro.rest.fastapi.install] or
    [`FerroPlugin`][ferro.rest.litestar.FerroPlugin] answers it with its
    `status` and its [`body`][ferro.rest.Problem.body] as
    `application/problem+json`. Each problem type has its own page in the
    docs, which its `type` URL points at.

    Examples:
        ```python {test=run prelude=reference}
        from ferro.rest import Problem

        problem = Problem(
            "https://ferro-orm.x54.sh/reference/problems/not-found/",
            "Not found",
            404,
            "No Author has the id 99.",
        )
        assert problem.body()["status"] == 404
        ```
    """

    type: str
    """The URL of the problem type's page."""
    title: str
    """The problem type's title, the same on every answer of that type."""
    status: int
    """The HTTP status the problem answers with."""
    detail: str
    """What went wrong with this request, as a sentence."""
    field: str | None
    """The field the problem is about, or `None`."""

    def __init__(
        self, type: str, title: str, status: int, detail: str, field: str | None = None
    ) -> None:
        """Describe one problem.

        Args:
            type: The URL of the problem type's page.
            title: The problem type's title.
            status: The HTTP status to answer with.
            detail: What went wrong with this request, as a sentence.
            field: The field the problem is about. Defaults to `None`, left
                out of the body.
        """
        super().__init__(detail)
        self.type = type
        self.title = title
        self.status = status
        self.detail = detail
        self.field = field

    def body(self) -> dict[str, Any]:
        """Return the problem body a route answers.

        Returns:
            `type`, `title`, `status` and `detail`, and `field` when it is set.
        """
        body: dict[str, Any] = {
            "type": self.type,
            "title": self.title,
            "status": self.status,
            "detail": self.detail,
        }
        if self.field is not None:
            body["field"] = self.field
        return body


def dangling_key(field: str, target: type[Any]) -> Problem:
    """The conflict problem of a key `field` naming a `target` row the caller cannot reach or that does not exist."""
    return _conflict(
        f"The {field} names {_article(target.__name__)} {target.__name__} "
        "that does not exist.",
        field,
    )


def problem_for(
    error: Exception,
    *,
    model: type[Any] | None = None,
    field: str | None = None,
    from_delete: bool = False,
) -> Problem | None:
    """Return the problem a Ferro error answers as, or `None`.

    A missing row ([`ModelDoesNotExist`][ferro.ModelDoesNotExist]) is the
    not-found problem, status 404. A repeated unique value or a foreign key
    to a row that does not exist is the conflict problem, status 409. A
    check, a `NOT NULL` column or a value the database cannot store is the
    invalid-value problem, status 422. Pass only an error a write raised: a
    [`DataError`][ferro.DataError] from a read is not the client's to fix.
    Any other error, such as an
    [`OperationalError`][ferro.OperationalError], answers `None`.

    The body names the field the error is about, when the database names
    exactly one column of `model`'s own table, and never the constraint,
    the table or a value. A foreign-key error a delete raised means another
    row still points at the deleted one, so pass `from_delete=True` for it
    and the body names no field: the error alone cannot tell, when the
    model points at its own table. See the
    [conflict](../reference/problems/conflict.md) and
    [invalid-value](../reference/problems/invalid-value.md) pages.

    Args:
        error: The error a route raised.
        model: The model the write was for. Defaults to `None`: the body
            names no field and calls the row "row".
        field: The foreign-key field a foreign-key error is about, for a
            database that does not name it, as SQLite does not. Defaults to
            `None`.
        from_delete: Whether a delete raised the error. Defaults to
            `False`, an insert or an update, whose foreign-key error is a
            key naming a row that does not exist.

    Returns:
        The problem to answer with, or `None` for an error that is not one.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import ModelDoesNotExist, UniqueViolationError
        from ferro.rest import problem_for

        problem = problem_for(ModelDoesNotExist(Author, 99))
        assert problem.body()["detail"] == "No Author has the id 99."
        try:
            await Author.create(name="Ada King", email="ada@example.com")
        except UniqueViolationError as taken:
            conflict = problem_for(taken, model=Author)
        assert conflict.body()["field"] == "email"
        assert problem_for(ValueError("not Ferro's")) is None
        ```
    """
    if isinstance(error, ModelDoesNotExist):
        return not_found(error)
    if not isinstance(error, FerroError):
        return None
    who = "row" if model is None else model.__name__
    if isinstance(error, UniqueViolationError):
        found = None if model is None else _unique_field(error, model)
        detail = (
            f"Another {who} already has this {found}."
            if found
            else f"Another {who} already has these values."
        )
        return _conflict(detail, found)
    if isinstance(error, ForeignKeyViolationError):
        if from_delete:
            return _conflict(NO_REFERENCE)
        found = None if model is None else field or _key_field(error, model)
        target = None if model is None or found is None else _key_target(model, found)
        if found is None or target is None:
            return _conflict(NO_REFERENCE)
        return dangling_key(found, target)
    if isinstance(error, CheckViolationError):
        found = None if model is None else _check_field(error, model)
        if found is None:
            return invalid_value(f"This {who} fails a check.")
        return invalid_value(f"The {found} of this {who} fails a check.", found)
    if isinstance(error, NotNullViolationError):
        found = None if model is None else _not_null_field(error, model)
        if found is None:
            return invalid_value(f"A value of this {who} must not be null.")
        return invalid_value(f"The {found} of this {who} must not be null.", found)
    if isinstance(error, DataError):
        return invalid_value(f"A value of this {who} cannot be stored.")
    return None


def not_found(error: ModelDoesNotExist) -> Problem:
    """The not-found problem of a missing row, naming its model and key."""
    key = getattr(error.model, "__ferro_pk__", None) or "primary key"
    return Problem(
        NOT_FOUND,
        "Not found",
        404,
        f"No {error.model.__name__} has the {key} {error.pk}.",
    )


def invalid_value(detail: str, field: str | None = None) -> Problem:
    """The invalid-value problem, status 422."""
    return Problem(INVALID_VALUE, "Invalid value", 422, detail, field)


def _conflict(detail: str, field: str | None = None) -> Problem:
    """The conflict problem, status 409."""
    return Problem(CONFLICT, "Conflict", 409, detail, field)


def _article(name: str) -> str:
    """The indefinite article a model's name takes: `an Author`, `a Box`."""
    return "an" if name[:1] in "AEIOU" else "a"


def _named_columns(error: FerroError, table: str) -> list[str] | None:
    """The columns of `table` a SQLite message names after its colon, as `t.a, t.b`.

    `None` when the message names a column of another table.
    """
    named = (error.driver_message or "").partition(": ")[2]
    columns = []
    for item in named.split(", "):
        owner, _, column = item.partition(".")
        if owner != table or not column:
            return None
        columns.append(column)
    return columns


def _one_field(columns: list[str] | None, model: type[Any]) -> str | None:
    """The field of `model` when the columns are exactly one of its fields."""
    if columns is None or len(columns) != 1 or columns[0] not in model.model_fields:
        return None
    return columns[0]


def _unique_field(error: FerroError, model: type[Any]) -> str | None:
    """The one field a unique error is about, its primary key included."""
    table = model.__ferro_table__
    if error.constraint is not None:
        names = {f"{table}_pkey": model.__ferro_pk__}
        for name, spec in model.__ferro_columns__.items():
            if spec.unique:
                names[_ddl_single_unique_name(table, name)] = name
        return names.get(error.constraint)
    return _one_field(_named_columns(error, table), model)


def _key_field(error: FerroError, model: type[Any]) -> str | None:
    """The key field a foreign-key error names, when its constraint is one of `model`'s own."""
    if error.constraint is None:
        return None
    table = model.__ferro_table__
    for name, spec in model.__ferro_columns__.items():
        key = spec.foreign_key
        if (
            key is not None
            and _ddl_fk_name(table, name, key.to_table) == error.constraint
        ):
            return name
    return None


def _key_target(model: type[Any], field: str) -> type[Any] | None:
    """The model a foreign-key field's `foreign_key=` names, or `None`."""
    options = getattr(model, "__ferro_fields__", {}).get(field)
    target = getattr(options, "foreign_key", None)
    if isinstance(target, str):
        target = REGISTRY.resolve_reference(target, default=None)
    return target if isinstance(target, type) else None


def _check_field(error: FerroError, model: type[Any]) -> str | None:
    """The field a single-column check is about; a table check names none."""
    name = error.constraint
    if name is None:
        # SQLite: `CHECK constraint failed: ck_box_kind`.
        name = (error.driver_message or "").partition(": ")[2]
    table = model.__ferro_table__
    for column, spec in model.__ferro_columns__.items():
        if spec.db_check and _ddl_check_constraint_name(table, column) == name:
            return column
    return None


_NOT_NULL = re.compile(r'column "([^"]+)" of relation "([^"]+)"')


def _not_null_field(error: FerroError, model: type[Any]) -> str | None:
    """The field a not-null error names, as `column "c" of relation "t"` or `t.c`."""
    table = model.__ferro_table__
    message = error.driver_message or ""
    named = _NOT_NULL.search(message)
    if named is not None:
        columns = [named[1]] if named[2] == table else None
    else:
        columns = _named_columns(error, table)
    return _one_field(columns, model)
