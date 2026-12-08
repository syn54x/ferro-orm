"""DTOs a model declares in `__ferro_dtos__`, and `create_dto`, the one resolver that checks them.

A model lists its read, write and update DTOs as `Read`, `Write` or `Update`
around a lambda that names columns. `create_dto` checks one declaration and
raises every refusal; the metaclass calls it once per entry of a class's own
`__ferro_dtos__`, so a declared DTO and a made one pass the same checks. A
read DTO resolves to a model reader class (`ferro.reader`), a write or update
DTO to a model input class (`ferro.model_input`), and a class declared on
`ModelInput` or `ModelUpdate` runs the same checks through `_resolve_dto`.

`declared_field_refusal` is the one comparison of a field a developer
declares on a DTO class with the field it must match.
"""

from __future__ import annotations

import dataclasses
import difflib
import inspect
import keyword
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType, NoneType, UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Literal,
    Union,
    get_args,
    cast,
    final,
    get_origin,
    overload,
)

import annotated_types
import pydantic
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from .base import FerroField, ForwardRelation, ManyToManyRelation, ReverseRelation
from .columns import retired_clause, secret_class_from_annotation
from .query.nodes import _row_name, _snake

if TYPE_CHECKING:
    from .model_input import ModelInput, ModelUpdate
    from .models import Model
    from .reader import ModelReader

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
    generated column included, except a secret column, a column the model
    sends through a serializer method, and any column of a model with a
    model serializer. It resolves to a model reader: a class that fetches
    only the columns it lists.

    A read DTO may also carry a forward-related row as the related model's
    own reader, named in `nested`. Each row then arrives with its related
    row, loaded in the same statement, or `None` where the foreign key is
    `NULL`. Nesting is one level deep.

    Args:
        columns: A lambda over the model, its parameter named after the
            model, that returns a tuple of the columns the DTO lists.
        nested: A mapping from a forward relation of the model to the name
            of a read DTO that the related model declares in its own
            `__ferro_dtos__`. Defaults to `None`, nesting nothing.

    Raises:
        TypeError: `columns` is not callable.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Read, create_dto

        card = create_dto("PostCard", Post, Read(lambda post: (post.id, post.title)))
        assert (card.dto_kind, card.dto_columns) == ("read", ("id", "title"))
        ```

        A story carries its editor, read through the editor's own reader:

        ```python {test=run prelude=reference}
        from ferro import Field, Forward, Model, Read, Relation, connect, engines


        class Editor(Model):
            __ferro_dtos__ = {
                "EditorCard": Read(lambda editor: (editor.id, editor.name)),
            }

            id: int | None = Field(default=None, primary_key=True)
            name: str


        class Story(Model):
            __ferro_dtos__ = {
                "StoryWithEditor": Read(
                    lambda story: (story.id, story.title),
                    nested={"editor": "EditorCard"},
                ),
            }

            id: int | None = Field(default=None, primary_key=True)
            title: str
            editor_id: int | None = Field(default=None, foreign_key=Editor)

            editor: Relation[Editor | None] = Forward("editor_id")


        await connect("sqlite::memory:", name="desk", auto_migrate=True)
        async with engines.session("desk"):
            grace = await Editor.using("desk").create(name="Grace Hopper")
            await Story.using("desk").create(title="Compilers", editor_id=grace.id)
            await Story.using("desk").create(title="Unsigned")
            stories = await Story.dtos()["StoryWithEditor"].using("desk").all()

        assert [story.model_dump() for story in stories] == [
            {"id": 1, "title": "Compilers", "editor": {"id": 1, "name": "Grace Hopper"}},
            {"id": 2, "title": "Unsigned", "editor": None},
        ]
        ```
    """

    nested: Mapping[str, str] | None = field(default=None, kw_only=True, hash=False)
    """Each forward relation to nest, mapped to a read DTO of the related model."""

    kind: ClassVar[DtoKind] = "read"
    """Always `"read"`: the DTO carries a saved row out."""


@dataclass(frozen=True)
class Write(_Declaration):
    """A write DTO's declaration: the columns a client may send to make a row.

    A write DTO may list the primary key, which makes it an upsert. It may
    not list a generated column, which the database computes. It resolves to
    a model input: a class whose instance is a body a client sent.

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
        assert (draft.dto_kind, draft.dto_columns) == ("write", ("title", "author_id"))
        ```
    """

    kind: ClassVar[DtoKind] = "write"
    """Always `"write"`: the DTO carries a new row in."""


@dataclass(frozen=True)
class Update(_Declaration):
    """An update DTO's declaration: the columns a client may change on a saved row.

    An update DTO may not list the primary key, a frozen field, any column
    of a model whose `model_config` sets `frozen=True`, or a generated
    column, since an update never changes any of them. It resolves to a
    [`ModelUpdate`][ferro.ModelUpdate]: a class whose instance is a change a
    client sent.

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
        assert (edit.dto_kind, edit.dto_columns) == ("update", ("title", "published"))
        ```
    """

    kind: ClassVar[DtoKind] = "update"
    """Always `"update"`: the DTO carries a change to a row."""


@final
@dataclass(frozen=True)
class Dto:
    """One checked DTO: its name, its kind, its model and the columns it lists.

    [`create_dto`][ferro.create_dto] checks a declaration into this record
    and builds the DTO's class from it: a
    [`ModelReader`][ferro.ModelReader] for a read DTO, a
    [`ModelInput`][ferro.ModelInput] or [`ModelUpdate`][ferro.ModelUpdate]
    for a write or update DTO. Each class answers the same four facts
    through `dto_name`, `dto_kind`, `dto_model` and `dto_columns`.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Dto

        card = Dto(name="PostCard", kind="read", model=Post, columns=("id", "title"))
        assert repr(card) == (
            "Dto(name='PostCard', kind='read', model=Post, columns=('id', 'title'))"
        )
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
    nested: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}), hash=False
    )
    """Each nested forward relation, mapped to the related model's read DTO name."""

    def __repr__(self) -> str:
        nested = f", nested={dict(self.nested)!r}" if self.nested else ""
        return (
            f"Dto(name={self.name!r}, kind={self.kind!r}, "
            f"model={self.model.__name__}, columns={self.columns!r}{nested})"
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


@overload
def create_dto(
    name: str, model: type[Model], declaration: Write
) -> type[ModelInput[Any]]: ...
@overload
def create_dto(
    name: str, model: type[Model], declaration: Update
) -> type[ModelUpdate[Any]]: ...
@overload
def create_dto(
    name: str, model: type[Model], declaration: Read
) -> type[ModelReader[Any]]: ...
def create_dto(
    name: str, model: type[Model], declaration: Read | Write | Update
) -> type[ModelReader[Any]] | type[ModelInput[Any]] | type[ModelUpdate[Any]]:
    """Make one DTO of a model, checked as a declared one is.

    Use it for a model you cannot edit, such as one from a shared package.
    The DTO is not added to [`Model.dtos`][ferro.Model.dtos].

    Args:
        name: The DTO's name, a Python identifier that is not a keyword.
        model: The model whose columns the DTO lists.
        declaration: A [`Read`][ferro.Read], [`Write`][ferro.Write] or
            [`Update`][ferro.Update] around a lambda naming the columns.

    Returns:
        A class named `name`: for a `Read`, a subclass of
            [`ModelReader`][ferro.ModelReader]`[model]` that fetches only the
            listed columns; for a `Write` or an `Update`, a subclass of
            [`ModelInput`][ferro.ModelInput]`[model]` or
            [`ModelUpdate`][ferro.ModelUpdate]`[model]` whose instance is a
            body a client sent. Each gives its columns, in the order the
            model declares them, as `dto_columns`.

    Raises:
        TypeError: The name is not an identifier or is one the model's own
            `__ferro_dtos__` declares, the declaration is not a `Read`,
            `Write` or `Update`, its lambda does more than name columns, it
            lists something its kind may not carry, or a write or update DTO
            lists a field whose alias no key check can follow. The message
            names the DTO, the column and the fix.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Read, create_dto

        summary = create_dto("PostSummary", Post, Read(lambda post: (post.id, post.views)))
        assert summary.dto_columns == ("id", "views")
        assert Post.dtos() == {}
        ```
    """
    dto = _resolve_dto(name, model, declaration)
    if dto.kind == "read":
        from .reader import reader_from_dto

        return reader_from_dto(dto)
    from .model_input import input_from_dto

    return cast("type[ModelInput[Any]] | type[ModelUpdate[Any]]", input_from_dto(dto))


def _resolve_dto(
    name: str,
    model: type[Model],
    declaration: Read | Write | Update,
    *,
    where: str | None = None,
    declared_class: bool = False,
) -> Dto:
    """Run every check of `create_dto` and return the DTO's `Dto` record.

    Args:
        name: The DTO's name.
        model: The model whose columns the DTO lists.
        declaration: The `Read`, `Write` or `Update` to check.
        where: What a refusal names as the place it was made. Defaults to
            the `__ferro_dtos__` entry, or the `create_dto(...)` call.
        declared_class: Whether the columns are the fields of a class
            named `where`, so a refusal names the field to remove, not the
            lambda. Defaults to `False`.

    Returns:
        The DTO's record, its columns in the order the model declares them.

    Raises:
        TypeError: As `create_dto` raises it.
    """
    declared = model.__dict__.get(FERRO_DTOS)
    declared = declared if isinstance(declared, dict) else {}
    # The metaclass resolves each entry of the class's own declaration here,
    # and its messages then say where in the class the entry is.
    own = any(key == name and value is declaration for key, value in declared.items())
    if where is None:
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
        _check_column(
            model, where, declaration, column, row, declared_class=declared_class
        )
    nested = (
        _checked_nesting(model, where, declaration.nested, row)
        if isinstance(declaration, Read) and declaration.nested is not None
        else {}
    )
    return Dto(
        name=name,
        kind=declaration.kind,
        model=model,
        columns=tuple(field for field in model.model_fields if field in listed),
        nested=MappingProxyType(nested),
    )


def declared_dtos(
    model: type[Model],
) -> Mapping[
    str, type[ModelReader[Any]] | type[ModelInput[Any]] | type[ModelUpdate[Any]]
]:
    """Resolve each entry of `model`'s own `__ferro_dtos__` through `create_dto`.

    Args:
        model: The model class being defined.

    Returns:
        A read-only mapping from each DTO's name to what `create_dto` makes
            of it, in declaration order; empty when the class body declares none.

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
    resolved: dict[
        str, type[ModelReader[Any]] | type[ModelInput[Any]] | type[ModelUpdate[Any]]
    ] = {}
    # Visible while the entries resolve, so a reader may nest an earlier
    # reader of the same model through a relation to itself.
    dto_map = MappingProxyType(resolved)
    model.__ferro_dto_map__ = dto_map
    for name, entry in declared.items():
        resolved[name] = create_dto(name, model, entry)
    return dto_map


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
                f"{where} has a lambda that lists {item!r} twice: list each column once"
            )
        names.append(item._column)
    return names


def _check_column(
    model: type[Model],
    where: str,
    declaration: _Declaration,
    name: str,
    row: str,
    *,
    declared_class: bool = False,
) -> None:
    """Refuse one listed name its DTO's kind may not carry, naming the fix."""
    model_name = model.__name__
    kind = type(declaration).__name__
    if declared_class:
        listed = f"{where}.{name} reads {row}.{name}"
        drop = leave_out = f"remove {where}.{name}"
    else:
        listed = f"{where} lists {row}.{name}"
        drop = f"remove {row}.{name} from the {kind} lambda"
        leave_out = f"leave {row}.{name} out of the Read lambda"
    relation = getattr(model, "__ferro_relations__", {}).get(name)
    if isinstance(relation, ForwardRelation) and declaration.kind == "read":
        raise TypeError(
            f"{listed}, a relation, not a column of {model_name}: list "
            f"{row}.{relation.fk_column}, or nest it with "
            f"{_nesting_line(name, relation)}"
        )
    if isinstance(relation, ForwardRelation):
        raise TypeError(
            f"{listed}, a relation, not a column of {model_name}: list its "
            f"foreign-key column {row}.{relation.fk_column} instead"
        )
    if name in model.__ferro_retired_names__:
        raise TypeError(
            f"{listed}.{retired_clause(model, name)} {drop[:1].upper()}{drop[1:]}."
        )
    field_info = model.model_fields.get(name)
    if field_info is None:
        if relation is not None:
            what = _list_relation_kind(relation)
            if declared_class:
                raise TypeError(f"{listed}, {what}: {drop}: {_beside_owner(relation)}")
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
        _check_read_column(model, listed, field_info, name, leave_out)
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


def _check_read_column(
    model: type[Model], listed: str, field_info: FieldInfo, name: str, leave_out: str
) -> None:
    """Refuse a column a reader cannot send as the model would, naming the fix."""
    if secret_class_from_annotation(field_info.annotation) is not None:
        raise TypeError(
            f"{listed}, a secret column, which a reader would send as stars or "
            f"as its value: {leave_out}"
        )
    decorators = model.__pydantic_decorators__
    if decorators.model_serializers:
        raise TypeError(
            f"{listed}, a column of {model.__name__}, which declares a model "
            "serializer, and a reader sends its columns without it: a model "
            "serializer reads the whole row; write that class yourself and "
            "fill it from the model's rows"
        )
    method = next(
        (
            serializer.cls_var_name
            for serializer in decorators.field_serializers.values()
            if name in serializer.info.fields or "*" in serializer.info.fields
        ),
        None,
    )
    if method is not None:
        raise TypeError(
            f"{listed}, which {model.__name__} sends through its serializer "
            f"method {method}(), and a reader sends the column without it: move "
            f"the rule into the column's type, `{name}: Annotated["
            f"{_type_text(field_info.annotation)}, PlainSerializer(...)]`, or "
            f"{leave_out}"
        )


# A read DTO nests a forward-related row as the related model's own reader.


def _related_model(relation: Any) -> type[Model] | None:
    """The model a relation reaches, or `None` while it is not defined yet."""
    from .relations import _resolve_target

    return _resolve_target(relation.to, final=False)


def _target_name(relation: Any) -> str:
    """The name of the model a relation reaches, defined or not."""
    to = relation.to
    if isinstance(to, type):
        return to.__name__
    return str(getattr(to, "__forward_arg__", to))


def _list_relation_kind(relation: Any) -> str:
    """`a many-to-many relation` or `a reverse relation`: a list of related rows."""
    if isinstance(relation, ManyToManyRelation):
        return "a many-to-many relation"
    return "a reverse relation"


def _beside_owner(relation: Any) -> str:
    """Why a list of related rows is no field of a reader, and where to read them."""
    return (
        "a list of related rows is not loaded beside its owner; read those rows "
        f"through a reader of {_target_name(relation)}"
    )


def _flat_reads(related: type[Model]) -> list[str]:
    """The names of `related`'s read DTOs that nest nothing, in declaration order."""
    from .reader import ModelReader

    return [
        name
        for name, dto in related.dtos().items()
        if issubclass(dto, ModelReader) and not dto.__ferro_nested__
    ]


def _quoted(names: list[str]) -> str:
    """Names to pick one from, as `'AuthorRead' or 'AuthorCard'`."""
    shown = [repr(name) for name in names]
    if len(shown) == 1:
        return shown[0]
    return f"{', '.join(shown[:-1])} or {shown[-1]}"


def _add_a_read(related: type[Model]) -> str:
    """The line that gives `related` a read DTO to nest."""
    row = _snake(related.__name__)
    key = related.__ferro_pk__ or "id"
    return (
        f'add the line "{related.__name__}Read": Read(lambda {row}: '
        f"({row}.{key},)) to {related.__name__}.{FERRO_DTOS}"
    )


def _nesting_line(relation_name: str, relation: Any, value: object = None) -> str:
    """The `nested=` to write for one relation: `nested={"author": "AuthorRead"}`.

    Args:
        relation_name: The relation's name, the key to write.
        relation: The relation, or `None` when the model declares none.
        value: What `nested=` held for it, if anything; a reader class there
            is named by its DTO name.

    Returns:
        The `nested=` line, naming the related model's read DTOs when it has
            several, or a placeholder when it has none or is not defined yet.
    """
    from .reader import ModelReader

    if isinstance(value, type) and issubclass(value, ModelReader):
        return f'nested={{"{relation_name}": "{value.__name__}"}}'
    related = None if relation is None else _related_model(relation)
    reads = [] if related is None else _flat_reads(related)
    if related is None or not reads:
        target = "the related model" if relation is None else _target_name(relation)
        return f'nested={{"{relation_name}": "<a read DTO of {target}>"}}'
    line = f'nested={{"{relation_name}": "{reads[0]}"}}'
    if len(reads) > 1:
        line += f" ({related.__name__}'s read DTOs: {_quoted(reads)})"
    return line


def _checked_nesting(
    model: type[Model], where: str, nested: object, row: str
) -> dict[str, str]:
    """Refuse a `nested=` a reader cannot load, naming the fix; return it as checked.

    Args:
        model: The model whose reader nests.
        where: What a refusal names as the place it was made.
        nested: The `nested=` the `Read` was given.
        row: The lambda's parameter, as a refusal spells a relation.

    Returns:
        The mapping from each nested relation to its read DTO's name, in the
            order `nested=` gives them.

    Raises:
        TypeError: `nested=` is not a mapping of names to names, or an entry
            names no forward relation of the model, a model not defined yet,
            or no read DTO of the related model that itself nests nothing.
    """
    relations: Mapping[str, Any] = getattr(model, "__ferro_relations__", {})
    forward = [
        name
        for name, relation in relations.items()
        if isinstance(relation, ForwardRelation)
    ]
    if not isinstance(nested, Mapping) or not all(
        isinstance(key, str) for key in nested
    ):
        example = forward[0] if forward else "<relation>"
        raise TypeError(
            f"{where} has nested={nested!r}, which is not a mapping from a "
            f"relation of {row} to a read DTO's name: nest {row}.{example} as "
            f"{_nesting_line(example, relations.get(example))}"
        )
    checked: dict[str, str] = {}
    for name, value in cast("Mapping[str, object]", nested).items():
        relation = relations.get(name)
        nests = f"{where} nests {row}.{name}"
        if isinstance(relation, (ReverseRelation, ManyToManyRelation)):
            raise TypeError(
                f"{nests}, {_list_relation_kind(relation)}: leave {row}.{name} out "
                f"of nested=: {_beside_owner(relation)}"
            )
        if not isinstance(relation, ForwardRelation):
            fix = (
                "key nested= by one of its forward relations, "
                + ", ".join(f"{row}.{other}" for other in forward)
                if forward
                else f"{model.__name__} declares no forward relation; declare "
                "one with Forward(), or leave nested= out"
            )
            raise TypeError(
                f"{nests}, which is not a relation of {model.__name__}: {fix}"
            )
        if not isinstance(value, str):
            raise TypeError(
                f"{nests} as {value!r}, which is not a read DTO's name: write "
                f"{_nesting_line(name, relation, value)}"
            )
        related = _related_model(relation)
        if related is None:
            target = _target_name(relation)
            raise TypeError(
                f"{nests}, which reaches {target}, a model that is not defined "
                f"yet: import the module that defines {target} before the DTO "
                "is made"
            )
        _check_nested_name(related, f"{nests} as {value!r}", value)
        checked[name] = value
    return checked


def _check_nested_name(related: type[Model], nests: str, value: str) -> None:
    """Refuse a name that is no read DTO of `related` nesting nothing, naming the fix."""
    from .reader import ModelReader

    target = related.__name__
    reads = _flat_reads(related)
    pick = (
        f"name one of {target}'s read DTOs, {_quoted(reads)}"
        if reads
        else _add_a_read(related)
    )
    dto = related.dtos().get(value)
    if dto is None:
        declares = "" if reads else f", and {target} declares none"
        raise TypeError(
            f"{nests}, which is not a read DTO of {target}{declares}: {pick}"
        )
    if not issubclass(dto, ModelReader):
        raise TypeError(
            f"{nests}, a {dto.dto_kind} DTO of {target}, which a reader cannot "
            f"nest: {pick}"
        )
    if dto.__ferro_nested__:
        if reads:
            pick = f"name a read DTO of {target} without nested=, {_quoted(reads)}"
        raise TypeError(
            f"{nests}, which itself nests: nesting is one level deep: {pick}"
        )


# A declared field restates the model's type and nothing else.

_NAMED_TYPES = {
    name: FieldInfo.from_annotation(getattr(pydantic, name))
    for name in ("Base64Bytes", "Base64Str", "Base64UrlBytes", "Base64UrlStr")
}
"""Pydantic's named types a line to write spells by name, not by expansion."""

_JSON = cast(type, pydantic.Json)
"""The piece `Json[...]` leaves in a field's metadata, an instance of `Json`."""


def declared_field_refusal(
    where: str, field: str, declared: FieldInfo, expected: FieldInfo, *, source: str
) -> str | None:
    """Compare a field declared on a DTO class with the field it must match.

    Options are set aside: Ferro's `Field` and `FerroField`, Pydantic's
    `Field` arguments, annotated-types constraints such as `max_length`, and
    `Strict` belong to the model and are not repeated. Every other piece of
    an `Annotated` (a validator, an encoder, `Json`) changes the value and
    must be written as the model writes it.

    Args:
        where: The declared field, as `ArticleDraft.title`.
        field: The field's name.
        declared: The field as the DTO class declares it.
        expected: The field it must match.
        source: What declares `expected`, as `Article`.

    Returns:
        `None` when the two match, else the refusal, which ends with the
            line to write in place of the declared field.
    """
    line = f"Write `{_field_line(field, expected)}`."
    if _carries_option(declared):
        return (
            f"{where} carries an option or a default; {source} holds the "
            f"field's options. {line}"
        )
    if _value_type(declared) != _value_type(expected):
        return (
            f"{where} is declared {_annotation_text(declared)}, but {source} "
            f"types it {_annotation_text(expected)}. {line}"
        )
    return None


def _field_line(field: str, info: FieldInfo) -> str:
    """The line a DTO class writes for a field, options set aside, as `title: str`.

    Args:
        field: The field's name.
        info: The field it restates.

    Returns:
        Python to paste into the class body.
    """
    return f"{field}: {_annotation_text(info)}"


def _is_option(piece: Any) -> bool:
    """Whether an `Annotated` piece is an option rather than part of the value."""
    # Pydantic's own field options (`Strict`, a pattern) subclass BaseMetadata.
    return isinstance(piece, (FerroField, annotated_types.BaseMetadata))


def _value_type(info: FieldInfo) -> tuple[Any, tuple[Any, ...]]:
    """The bare type and every piece of the annotation that changes a value."""
    return info.annotation, tuple(m for m in info.metadata if not _is_option(m))


def _carries_option(info: FieldInfo) -> bool:
    """Whether a declared field carries a default or an option of its own."""
    return (
        info.default is not PydanticUndefined
        or info.default_factory is not None
        or any(_is_option(piece) for piece in info.metadata)
        # Each Pydantic `Field` argument given, such as `description`.
        or bool(set(info._attributes_set) - {"annotation"})
    )


def _annotation_text(info: FieldInfo) -> str:
    """A field's annotation, options set aside, as Python to paste in a class."""
    annotation, pieces = _value_type(info)
    return _annotated_text(annotation, pieces)


def _annotated_text(annotation: Any, pieces: tuple[Any, ...]) -> str:
    if not pieces:
        return _type_text(annotation)
    for name, named in _NAMED_TYPES.items():
        if (annotation, pieces) == (named.annotation, tuple(named.metadata)):
            return name
    if len(pieces) == 1 and isinstance(pieces[0], _JSON):
        return f"Json[{_type_text(annotation)}]"
    shown = ", ".join(_value_text(piece) for piece in pieces)
    return f"Annotated[{_type_text(annotation)}, {shown}]"


def _type_text(annotation: Any) -> str:
    """A type as written in Python: `int | None`, `list[str]`, `Card`."""
    if annotation is None or annotation is NoneType:
        return "None"
    if annotation is Ellipsis:
        return "..."
    if isinstance(annotation, list):
        return f"[{', '.join(_type_text(arg) for arg in annotation)}]"
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Annotated:
        return _annotated_text(args[0], tuple(annotation.__metadata__))
    if origin is Union or origin is UnionType:
        return " | ".join(_type_text(arg) for arg in args)
    if origin is Literal:
        return f"Literal[{', '.join(repr(arg) for arg in args)}]"
    if origin is not None:
        name = getattr(annotation, "__name__", None) or _type_text(origin)
        return f"{name}[{', '.join(_type_text(arg) for arg in args)}]" if args else name
    if isinstance(annotation, str):
        return annotation
    return _value_text(annotation)


def _value_text(value: Any) -> str:
    """A value as Python: a class or function by its name, a dataclass as its call."""
    if isinstance(value, type) or (callable(value) and hasattr(value, "__name__")):
        return value.__name__
    if not dataclasses.is_dataclass(value):
        return repr(value)
    shown = []
    for position, spec in enumerate(f for f in dataclasses.fields(value) if f.init):
        held = getattr(value, spec.name)
        if spec.default is not dataclasses.MISSING and held is spec.default:
            continue
        text = _value_text(held)
        shown.append(text if position == 0 else f"{spec.name}={text}")
    return f"{type(value).__name__}({', '.join(shown)})"
