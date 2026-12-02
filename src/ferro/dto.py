"""DTOs declared on a model in `__ferro_dtos__`, and the one resolver that reads them.

A model lists its read, write and update DTOs as wrappers around a column
lambda. `resolve` turns that declaration into `Dto` values and raises every
refusal; `Model.dtos()` and the DTO generator both call it, so they cannot
disagree. It runs when the declaration is read, never at class definition.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic.fields import FieldInfo

from .base import ForwardRelation
from .columns import retired_clause
from .query.nodes import _row_name

if TYPE_CHECKING:
    from .models import Model

FERRO_DTOS = "__ferro_dtos__"
"""The class attribute a model declares its DTOs in."""

DtoKind = Literal["read", "write", "update"]
"""What a DTO carries: a saved row out, a new row in, or a change to a row."""


@dataclass(frozen=True)
class _Wrapper:
    columns: Callable[[Any], tuple[Any, ...]]
    """The lambda that lists the DTO's columns, its parameter named after the model."""

    kind: ClassVar[DtoKind]

    def __post_init__(self) -> None:
        if not callable(self.columns):
            name = type(self).__name__
            raise TypeError(
                f"{name}() takes a lambda that lists columns, as "
                f"{name}(lambda article: (article.id, article.title)), "
                f"not {type(self.columns).__name__}"
            )


@dataclass(frozen=True)
class Read(_Wrapper):
    """A read DTO in `__ferro_dtos__`: the columns a saved row carries out.

    A read DTO may list the primary key and a generated column. It may not
    list a `SecretStr` or `SecretBytes` column, which would read as stars.

    Args:
        columns: A lambda over the model, its parameter named after the
            model, that returns a tuple of the columns in the order the DTO
            lists them.

    Raises:
        TypeError: `columns` is not callable.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Field, Model, Read


        class Article(Model):
            __ferro_dtos__ = {
                "ArticleRead": Read(lambda article: (article.id, article.title)),
            }

            id: int | None = Field(default=None, primary_key=True)
            title: str


        read = Article.dtos()["ArticleRead"]
        assert [column.name for column in read.columns] == ["id", "title"]
        ```
    """

    kind: ClassVar[DtoKind] = "read"
    """Always `"read"`: the DTO carries a saved row out."""


@dataclass(frozen=True)
class Write(_Wrapper):
    """A write DTO in `__ferro_dtos__`: the columns a client may send to make a row.

    A write DTO may list the primary key and a secret column. It may not
    list a generated column, which the database computes.

    Args:
        columns: A lambda over the model, its parameter named after the
            model, that returns a tuple of the columns in the order the DTO
            lists them.

    Raises:
        TypeError: `columns` is not callable.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Field, Model, Write


        class Article(Model):
            __ferro_dtos__ = {
                "ArticleWrite": Write(lambda article: (article.title,)),
            }

            id: int | None = Field(default=None, primary_key=True)
            title: str


        assert Article.dtos()["ArticleWrite"].kind == "write"
        ```
    """

    kind: ClassVar[DtoKind] = "write"
    """Always `"write"`: the DTO carries a new row in."""


@dataclass(frozen=True)
class Update(_Wrapper):
    """An update DTO in `__ferro_dtos__`: the columns a client may change on a row.

    An update DTO may not list the primary key, since an update never
    changes a row's key, nor a generated column, which the database
    computes.

    Args:
        columns: A lambda over the model, its parameter named after the
            model, that returns a tuple of the columns in the order the DTO
            lists them.

    Raises:
        TypeError: `columns` is not callable.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Field, Model, Update


        class Article(Model):
            __ferro_dtos__ = {
                "ArticleUpdate": Update(lambda article: (article.title,)),
            }

            id: int | None = Field(default=None, primary_key=True)
            title: str


        assert Article.dtos()["ArticleUpdate"].kind == "update"
        ```
    """

    kind: ClassVar[DtoKind] = "update"
    """Always `"update"`: the DTO carries a change to a row."""


@dataclass(frozen=True)
class DtoColumn:
    """One column a DTO lists, as the model declares it."""

    name: str
    """The column's field name on the model."""
    annotation: Any
    """The field's annotation, as `model_fields[name].annotation` gives it."""
    field: FieldInfo
    """The model's `FieldInfo` for the column."""


@dataclass(frozen=True)
class Dto:
    """One resolved DTO: its name, its kind, its model and its columns in listed order."""

    name: str
    """The DTO's class name, its key in `__ferro_dtos__`."""
    kind: DtoKind
    """Whether it is a read, a write or an update DTO."""
    model: type[Model]
    """The model that declares it."""
    columns: tuple[DtoColumn, ...]
    """The columns it lists, in the lambda's order."""
    nested: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    """Each nested forward relation's name, mapped to the target's read DTO name."""


@dataclass(frozen=True)
class _Listed:
    """A column the lambda reached, by name; anything more is refused."""

    name: str

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        raise TypeError(f"reads {item!r} on the column {self.name!r}")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError(f"calls the column {self.name!r}")


class _Row:
    """The lambda's parameter: each attribute read names one listed column."""

    def __getattr__(self, name: str) -> _Listed:
        if name.startswith("__"):
            raise AttributeError(name)
        return _Listed(name)


def resolve(model: type[Model]) -> dict[str, Dto]:
    """Resolve the DTOs `model` declares in its own `__ferro_dtos__`.

    Args:
        model: The model class whose declaration to read.

    Returns:
        The DTOs by name, in declaration order; empty when the model's own
        class body declares none.

    Raises:
        TypeError: The declaration is malformed, or a DTO lists a column its
            kind may not carry. The message names the model, the DTO and the
            column, and says what to do.
    """
    declared = model.__dict__.get(FERRO_DTOS)
    if declared is None:
        return {}
    owner = f"{model.__name__}.{FERRO_DTOS}"
    if not isinstance(declared, dict):
        raise TypeError(
            f"{owner} must be a dict from DTO class name to Read, Write or "
            f"Update, not {type(declared).__name__}"
        )
    resolved: dict[str, Dto] = {}
    for name, wrapper in declared.items():
        where = f"{owner}[{name!r}]"
        if not isinstance(name, str) or not name.isidentifier():
            raise TypeError(
                f"{owner} has the key {name!r}: key each DTO by its class name, "
                "a Python identifier such as 'ArticleRead'"
            )
        if not isinstance(wrapper, _Wrapper):
            raise TypeError(
                f"{where} is {type(wrapper).__name__}: wrap the column lambda in "
                "Read, Write or Update, as Read(lambda row: (row.id,))"
            )
        row = _row_name(wrapper.columns, model)
        resolved[name] = Dto(
            name=name,
            kind=wrapper.kind,
            model=model,
            columns=tuple(
                _column(model, where, wrapper, column, row)
                for column in _listed_names(where, wrapper, row)
            ),
        )
    return resolved


def _listed_names(where: str, wrapper: _Wrapper, row: str) -> list[str]:
    """Run the lambda over a recording row and return the names it lists."""
    shape = f"lambda {row}: ({row}.id, {row}.title)"
    try:
        listed = wrapper.columns(_Row())
    except TypeError as refusal:
        raise TypeError(
            f"{where}: the lambda {refusal}; list each column bare, as {shape}"
        ) from None
    if not isinstance(listed, tuple):
        returned = (
            f"the bare column {row}.{listed.name}"
            if isinstance(listed, _Listed)
            else type(listed).__name__
        )
        raise TypeError(
            f"{where}: the lambda returns {returned}; return a tuple of columns, "
            f"as {shape}, or ({row}.id,) for one"
        )
    names = []
    for item in listed:
        if not isinstance(item, _Listed):
            raise TypeError(
                f"{where}: the lambda lists {item!r}, which is no column; list "
                f"each column as an attribute of {row}, as {shape}"
            )
        names.append(item.name)
    return names


def _column(
    model: type[Model], where: str, wrapper: _Wrapper, name: str, row: str
) -> DtoColumn:
    """Check one listed name against the wrapper's kind and return its column."""
    listed = f"{where} lists {row}.{name}"
    drop = f"remove {row}.{name} from the {type(wrapper).__name__} lambda"
    relation = getattr(model, "__ferro_relations__", {}).get(name)
    if relation is not None:
        foreign_key = (
            f"{row}.{relation.fk_column}"
            if isinstance(relation, ForwardRelation)
            else None
        )
        if wrapper.kind == "read":
            fix = (
                f'nest it with Read(..., nested={{"{name}": "<a read DTO of the '
                f'related model>"}})'
            )
            if foreign_key:
                fix += f", or list its foreign-key column {foreign_key}"
        elif foreign_key:
            fix = f"list its foreign-key column {foreign_key} instead"
        else:
            fix = drop
        raise TypeError(f"{listed}, a relation, not a column: {fix}")
    if name in model.__ferro_retired_names__:
        raise TypeError(
            f"{listed}.{retired_clause(model, name)} "
            f"Remove {row}.{name} from the {type(wrapper).__name__} lambda."
        )
    field_info = model.model_fields.get(name)
    if field_info is None:
        columns = list(model.model_fields)
        close = difflib.get_close_matches(name, columns, n=1)
        hint = f" Did you mean {row}.{close[0]}?" if close else ""
        raise TypeError(
            f"{listed}, but {model.__name__} has no column {name!r}.{hint} "
            f"List one of its columns: {', '.join(columns)}"
        )
    if wrapper.kind != "read" and name in model.__ferro_generated__:
        inputs = ", ".join(sorted(model.__ferro_generated__[name]))
        raise TypeError(
            f"{listed}, a generated column the database computes from {inputs}, "
            f"which a client cannot set: {drop}, and list it in a Read DTO to "
            "send it out"
        )
    if wrapper.kind == "update" and name == model.__ferro_pk__:
        raise TypeError(
            f"{listed}, {model.__name__}'s primary key, which an update never "
            f"changes: {drop}, and list it in a Write DTO to set it on a new row"
        )
    spec = model.__ferro_columns__.get(name)
    secret = getattr(spec, "secret_class", None)
    if wrapper.kind == "read" and secret is not None:
        raise TypeError(
            f"{listed}, a {secret.__name__} column, which a read DTO would send "
            f"as stars in place of its value: {drop}"
        )
    return DtoColumn(name=name, annotation=field_info.annotation, field=field_info)
