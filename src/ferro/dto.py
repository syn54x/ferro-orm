"""DTOs a model declares in `__ferro_dtos__`, and `create_dto`, the one resolver that checks them.

A model lists its read, write and update DTOs as `Read`, `Write` or `Update`
around a lambda that names columns. `create_dto` turns one declaration into a
`Dto` record and raises every refusal; the metaclass calls it once per entry
of a class's own `__ferro_dtos__`, so a declared DTO and a made one pass the
same checks.
"""

from __future__ import annotations

import difflib
import inspect
import keyword
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from .base import ForwardRelation, ManyToManyRelation
from .columns import retired_clause
from .query.nodes import _row_name, _snake

if TYPE_CHECKING:
    from .models import Model

FERRO_DTOS = "__ferro_dtos__"
"""The class attribute a model declares its DTOs in."""

DtoKind = Literal["read", "write", "update"]
"""What a DTO carries: a saved row out, a new row in, or a change to a row."""

_RAILS = "A DTO lists its model's own columns only"


@dataclass(frozen=True)
class _Declaration:
    columns: Callable[[Any], tuple[Any, ...]]
    """The lambda that lists the DTO's columns, its parameter named after the model."""

    kind: ClassVar[DtoKind]

    def __post_init__(self) -> None:
        if not callable(self.columns):
            name = type(self).__name__
            raise TypeError(
                f"{name}({self.columns!r}) needs a lambda that lists columns: "
                f"pass one, as {name}(lambda article: (article.id, article.title))"
            )


@dataclass(frozen=True)
class Read(_Declaration):
    """A read DTO's declaration: the columns a saved row carries out.

    A read DTO may list any column of the model, the primary key and a
    generated column included.

    Args:
        columns: A lambda over the model, its parameter named after the
            model, that returns a tuple of the columns the DTO lists.

    Raises:
        TypeError: `columns` is not callable.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Read, create_dto

        card = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
        assert (card.kind, card.columns) == ("read", ("id", "title"))
        ```
    """

    kind: ClassVar[DtoKind] = "read"
    """Always `"read"`: the DTO carries a saved row out."""


@dataclass(frozen=True)
class Write(_Declaration):
    """A write DTO's declaration: the columns a client may send to make a row.

    A write DTO may list the primary key, which makes it an upsert. It may
    not list a generated column, which the database computes.

    Args:
        columns: A lambda over the model, its parameter named after the
            model, that returns a tuple of the columns the DTO lists.

    Raises:
        TypeError: `columns` is not callable.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Write, create_dto

        draft = create_dto(
            "PostDraft", Post, Write(lambda post: (post.title, post.author_id))
        )
        assert (draft.kind, draft.columns) == ("write", ("title", "author_id"))
        ```
    """

    kind: ClassVar[DtoKind] = "write"
    """Always `"write"`: the DTO carries a new row in."""


@dataclass(frozen=True)
class Update(_Declaration):
    """An update DTO's declaration: the columns a client may change on a saved row.

    An update DTO may not list the primary key, a frozen field, any column
    of a model whose `model_config` sets `frozen=True`, or a generated
    column, since an update never changes any of them.

    Args:
        columns: A lambda over the model, its parameter named after the
            model, that returns a tuple of the columns the DTO lists.

    Raises:
        TypeError: `columns` is not callable.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Update, create_dto

        edit = create_dto(
            "PostEdit", Post, Update(lambda post: (post.title, post.published))
        )
        assert (edit.kind, edit.columns) == ("update", ("title", "published"))
        ```
    """

    kind: ClassVar[DtoKind] = "update"
    """Always `"update"`: the DTO carries a change to a row."""


@dataclass(frozen=True)
class Dto:
    """One resolved DTO: its name, its kind, its model and the columns it lists.

    [`Model.dtos`][ferro.Model.dtos] returns one for each entry of the
    model's `__ferro_dtos__`, and [`create_dto`][ferro.create_dto] returns
    one for a declaration of your own.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Dto, Read, create_dto

        card = create_dto("PostCard", Post, Read(lambda post: (post.title, post.id)))
        assert card == Dto(name="PostCard", kind="read", model=Post, columns=("id", "title"))
        ```
    """

    name: str
    """The DTO's name: its key in `__ferro_dtos__`, or the name given to `create_dto`."""
    kind: DtoKind
    """Whether it is a read, a write or an update DTO."""
    model: type[Model]
    """The model whose columns it lists."""
    columns: tuple[str, ...]
    """The field names it lists, in the order the model declares them."""

    def __repr__(self) -> str:
        return (
            f"Dto(name={self.name!r}, kind={self.kind!r}, "
            f"model={self.model.__name__}, columns={self.columns!r})"
        )


class _Misuse(TypeError):
    """The column lambda did more than name a column, which `_Listed` refuses."""


class _Listed:
    """A column the lambda reached, by name; anything more is refused.

    It holds no public attribute, so reading any name on it reaches
    `__getattr__` and is refused.
    """

    __slots__ = ("_column", "_row")

    def __init__(self, column: str, row: str) -> None:
        self._column = column
        self._row = row

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        raise _Misuse(f"reads {item!r} on {self!r}")

    def __repr__(self) -> str:
        return f"{self._row}.{self._column}"

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise _Misuse(f"calls {self!r}")

    def __getitem__(self, key: Any) -> Any:
        raise _Misuse(f"indexes {self!r}")

    def __bool__(self) -> bool:
        raise _Misuse(f"tests {self!r} as a condition")

    def __iter__(self) -> Any:
        raise _Misuse(f"iterates over {self!r}")

    def __contains__(self, item: Any) -> bool:
        raise _Misuse(f"iterates over {self!r}")


def _refuse_operator(symbol: str) -> Callable[..., Any]:
    def refuse(self: _Listed, *_: Any) -> Any:
        raise _Misuse(f"applies {symbol} to {self!r}")

    return refuse


# Each binary operator from either side; a reflected comparison is named as
# Python swaps it (`1 < article.title` calls `__gt__`).
_BINARY = {
    "add": "+", "sub": "-", "mul": "*", "matmul": "@", "truediv": "/",
    "floordiv": "//", "mod": "%", "pow": "**", "lshift": "<<", "rshift": ">>",
    "and": "&", "xor": "^", "or": "|",
}  # fmt: skip
for _name, _symbol in _BINARY.items():
    setattr(_Listed, f"__{_name}__", _refuse_operator(_symbol))
    setattr(_Listed, f"__r{_name}__", _refuse_operator(_symbol))
_OTHER = {
    "eq": "==", "ne": "!=", "lt": "<", "le": "<=", "gt": ">", "ge": ">=",
    "neg": "-", "pos": "+", "invert": "~",
}  # fmt: skip
for _name, _symbol in _OTHER.items():
    setattr(_Listed, f"__{_name}__", _refuse_operator(_symbol))


class _Row:
    """The lambda's parameter: each attribute read names one listed column."""

    def __init__(self, row: str) -> None:
        # Name-mangled, so no column the lambda lists can shadow it.
        self.__row = row

    def __getattr__(self, name: str) -> _Listed:
        if name.startswith("__"):
            raise AttributeError(name)
        return _Listed(name, self.__row)


def create_dto(
    name: str, model: type[Model], declaration: Read | Write | Update
) -> Dto:
    """Make one DTO of a model, checked as a declared one is.

    Use it for a model you cannot edit, such as one from a shared package.
    The DTO is not added to [`Model.dtos`][ferro.Model.dtos].

    Args:
        name: The DTO's name, a Python identifier that is not a keyword.
        model: The model whose columns the DTO lists.
        declaration: A [`Read`][ferro.Read], [`Write`][ferro.Write] or
            [`Update`][ferro.Update] around a lambda naming the columns.

    Returns:
        The DTO, its columns in the order the model declares them.

    Raises:
        TypeError: The name is not an identifier or is one the model's own
            `__ferro_dtos__` declares, the declaration is not a `Read`,
            `Write` or `Update`, its lambda does more than name columns, or
            it lists something its kind may not carry. The message names
            the DTO, the column and the fix.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Read, create_dto

        summary = create_dto("PostSummary", Post, Read(lambda post: (post.id, post.views)))
        assert summary.columns == ("id", "views")
        assert Post.dtos() == {}
        ```
    """
    declared = model.__dict__.get(FERRO_DTOS)
    declared = declared if isinstance(declared, dict) else {}
    # The metaclass resolves each entry of the class's own declaration here,
    # and its messages then say where in the class the entry is.
    own = any(key == name and value is declaration for key, value in declared.items())
    where = (
        f"{model.__name__}.{FERRO_DTOS}[{name!r}]"
        if own
        else f"create_dto({name!r}, {model.__name__}, ...)"
    )
    if not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name):
        raise TypeError(
            f"{where} names the DTO {name!r}, which is not a Python identifier "
            "or is a keyword: name each DTO with a Python identifier that is "
            f"not a keyword, such as '{model.__name__}Read'"
        )
    if not own and name in declared:
        raise TypeError(
            f"{where} takes the name {name}, which {model.__name__}.{FERRO_DTOS} "
            "already declares: give this DTO another name"
        )
    if not isinstance(declaration, _Declaration):
        row = (
            _row_name(declaration, model)
            if callable(declaration)
            else _snake(model.__name__)
        )
        raise TypeError(
            f"{where} is a {type(declaration).__name__}, not a DTO declaration: "
            f"wrap the lambda in Read, Write or Update, as "
            f"Read(lambda {row}: ({row}.id,))"
        )
    row = _row_name(declaration.columns, model)
    listed = _listed_names(where, declaration, row)
    for column in listed:
        _check_column(model, where, declaration, column, row)
    return Dto(
        name=name,
        kind=declaration.kind,
        model=model,
        columns=tuple(field for field in model.model_fields if field in listed),
    )


def declared_dtos(model: type[Model]) -> Mapping[str, Dto]:
    """Resolve each entry of `model`'s own `__ferro_dtos__` through `create_dto`.

    Args:
        model: The model class being defined.

    Returns:
        A read-only mapping from each DTO's name to its `Dto`, in
        declaration order; empty when the class body declares none.

    Raises:
        TypeError: `__ferro_dtos__` is not a dict, or `create_dto` refuses
            an entry.
    """
    declared = model.__dict__.get(FERRO_DTOS)
    if declared is None:
        return MappingProxyType({})
    if not isinstance(declared, dict):
        row = _snake(model.__name__)
        raise TypeError(
            f"{model.__name__}.{FERRO_DTOS} is a {type(declared).__name__}: make "
            "it a dict from each DTO's name to Read, Write or Update, as "
            f"{{'{model.__name__}Read': Read(lambda {row}: ({row}.id,))}}"
        )
    return MappingProxyType(
        {name: create_dto(name, model, entry) for name, entry in declared.items()}
    )


def _listed_names(where: str, declaration: _Declaration, row: str) -> list[str]:
    """Run the lambda over a recording row and return the names it lists."""
    shape = f"lambda {row}: ({row}.id, {row}.title)"
    try:
        listed = declaration.columns(_Row(row))
    except _Misuse as misuse:
        raise TypeError(
            f"{where} has a lambda that {misuse}: list each column bare, as {shape}"
        ) from None
    except TypeError as error:
        # Python names the operand's type, a class the user must never see;
        # any other TypeError is a bug in the lambda and keeps its own.
        if _Listed.__name__ not in str(error):
            raise
        raise TypeError(
            f"{where} has a lambda that uses a column as a value: list each "
            f"column bare, as {shape}"
        ) from error
    if not isinstance(listed, tuple):
        returned = (
            f"the bare column {listed!r}"
            if isinstance(listed, _Listed)
            else f"a {type(listed).__name__}"
        )
        raise TypeError(
            f"{where} has a lambda that returns {returned}: return a tuple of "
            f"columns, as ({row}.id, {row}.title), or ({row}.id,) for one"
        )
    if not listed:
        raise TypeError(
            f"{where} has a lambda that lists no column: list at least one "
            f"column, as {shape}"
        )
    names: list[str] = []
    for item in listed:
        if not isinstance(item, _Listed):
            raise TypeError(
                f"{where} has a lambda that lists {item!r}, which is no column: "
                f"list each column as an attribute of {row}, as {shape}"
            )
        if item._column in names:
            raise TypeError(
                f"{where} has a lambda that lists {item!r} twice: list each "
                "column once"
            )
        names.append(item._column)
    return names


def _check_column(
    model: type[Model], where: str, declaration: _Declaration, name: str, row: str
) -> None:
    """Refuse one listed name its DTO's kind may not carry, naming the fix."""
    model_name = model.__name__
    kind = type(declaration).__name__
    listed = f"{where} lists {row}.{name}"
    drop = f"remove {row}.{name} from the {kind} lambda"
    relation = getattr(model, "__ferro_relations__", {}).get(name)
    if isinstance(relation, ForwardRelation):
        raise TypeError(
            f"{listed}, a relation, not a column of {model_name}: list its "
            f"foreign-key column {row}.{relation.fk_column} instead"
        )
    if name in model.__ferro_retired_names__:
        raise TypeError(
            f"{listed}.{retired_clause(model, name)} "
            f"Remove {row}.{name} from the {kind} lambda."
        )
    field_info = model.model_fields.get(name)
    if field_info is None:
        if relation is not None:
            what = (
                "a many-to-many relation"
                if isinstance(relation, ManyToManyRelation)
                else "a reverse relation"
            )
        elif name in model.model_computed_fields:
            what = "a computed field"
        elif isinstance(inspect.getattr_static(model, name, None), property):
            what = "a property"
        else:
            close = difflib.get_close_matches(name, list(model.model_fields), n=1)
            hint = f" Did you mean {row}.{close[0]}?" if close else ""
            raise TypeError(
                f"{listed}, but {model_name} has no column {name!r}.{hint} "
                f"{_RAILS}: {drop}, or write that class yourself."
            )
        raise TypeError(
            f"{listed}, {what}, which is not a column of {model_name}. "
            f"{_RAILS}: {drop}, or write that class yourself."
        )
    if declaration.kind == "read":
        return
    if name in model.__ferro_generated__:
        raise TypeError(
            f"{listed}, a generated column the database computes, which a "
            f"client cannot set: {drop}, and list it in a Read DTO to send it out"
        )
    if declaration.kind == "write":
        return
    if name == model.__ferro_pk__:
        raise TypeError(
            f"{listed}, {model_name}'s primary key, which an update never "
            f"changes: {drop}, and list it in a Write DTO to set it on a new row"
        )
    if field_info.frozen:
        raise TypeError(
            f"{listed}, a frozen field, which an update never changes: {drop}, "
            "and list it in a Write DTO to set it on a new row"
        )
    if model.model_config.get("frozen"):
        raise TypeError(
            f"{listed}, a column of {model_name}, whose model_config sets "
            f"frozen=True, so an update never changes it: {drop}, or remove "
            f"frozen=True from {model_name}'s model_config"
        )
