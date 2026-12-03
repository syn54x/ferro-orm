"""DTOs declared on a model in `__ferro_dtos__`, and the one resolver that reads them.

A model lists its read, write and update DTOs as wrappers around a column
lambda. `resolve` turns that declaration into `Dto` values and raises every
refusal; `Model.dtos()` and the DTO generator both call it, so they cannot
disagree. It runs when the declaration is read, never at class definition.

A class `ferro dto sync` writes points at the model through `column` (or
`update_column`) and `config`, so each field's type, constraints and
default and the model's settings are read from the model when the
generated file is imported. A DTO checks the shape of a request and
carries no validator; the model runs every validator once, on the whole
row.
"""

from __future__ import annotations

import difflib
import importlib
import inspect
import keyword
import sys
import types
import typing
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal

from pydantic import (
    AfterValidator,
    BeforeValidator,
    ConfigDict,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    PlainSerializer,
    PlainValidator,
    WrapSerializer,
    WrapValidator,
)
from pydantic import Field as PydanticField
from pydantic.fields import FieldInfo
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import PydanticCustomError, PydanticUndefined, core_schema

from ._unloaded import require_loaded
from .base import FerroField, ForwardRelation, ReverseRelation
from .columns import field_facts, retired_clause
from .query.nodes import _row_name, _snake

if TYPE_CHECKING:
    from .models import Model

FERRO_DTOS = "__ferro_dtos__"
"""The class attribute a model declares its DTOs in."""

DTOS_SUFFIX = "_dtos"
"""What a models module's name gains to name its generated module."""

DtoKind = Literal["read", "write", "update"]
"""What a DTO carries: a saved row out, a new row in, or a change to a row."""


class DtoRefusal(TypeError):
    """A refused DTO declaration, or a DTO `ferro dto sync` cannot write.

    Its message names the model, the DTO and the fix. `ferro dto sync`
    prints it as a refusal; any other error from a models module keeps its
    traceback.
    """


class _Misuse(TypeError):
    """The column lambda did more than read a column, which `_Listed` refuses."""


@dataclass(frozen=True)
class _Wrapper:
    columns: Callable[[Any], tuple[Any, ...]]
    """The lambda that lists the DTO's columns, its parameter named after the model."""

    kind: ClassVar[DtoKind]

    def __post_init__(self) -> None:
        if not callable(self.columns):
            name = type(self).__name__
            raise DtoRefusal(
                f"{name}() takes a lambda that lists columns, as "
                f"{name}(lambda article: (article.id, article.title)), "
                f"not {type(self.columns).__name__}"
            )


@dataclass(frozen=True)
class Read(_Wrapper):
    """A read DTO in `__ferro_dtos__`: the columns a saved row carries out.

    A read DTO may list the primary key and a generated column. It may not
    list a `SecretStr` or `SecretBytes` column, which would read as stars.
    It may nest a forward relation as one of the related model's read DTOs,
    a field after the listed columns.

    Args:
        columns: A lambda over the model, its parameter named after the
            model, that returns a tuple of the columns in the order the DTO
            lists them.
        nested: Each forward relation to nest, mapped to the name of a read
            DTO the related model declares. Defaults to none.

    Raises:
        DtoRefusal: `columns` is not callable.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import Field, Forward, Model, Read, Relation


        class Writer(Model):
            __ferro_dtos__ = {
                "WriterRead": Read(lambda writer: (writer.id, writer.name)),
            }

            id: int | None = Field(default=None, primary_key=True)
            name: str


        class Article(Model):
            __ferro_dtos__ = {
                "ArticleRead": Read(
                    lambda article: (article.id, article.title),
                    nested={"writer": "WriterRead"},
                ),
            }

            id: int | None = Field(default=None, primary_key=True)
            title: str
            writer_id: int = Field(foreign_key=Writer)

            writer: Relation[Writer] = Forward("writer_id")


        read = Article.dtos()["ArticleRead"]
        assert [column.name for column in read.columns] == ["id", "title"]
        assert read.nested == {"writer": "WriterRead"}
        ```
    """

    nested: Mapping[str, str] | None = field(default=None, kw_only=True)
    """Each nested forward relation's name, mapped to the target's read DTO name."""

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
        DtoRefusal: `columns` is not callable.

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
        DtoRefusal: `columns` is not callable.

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
    field_type: Any
    """The type the DTO's field has, as the generated class writes it."""
    serializers: tuple[Any, ...] = ()
    """On a read DTO, the serializers `field_type` keeps; empty on a write or update DTO."""
    input_type: Any = None
    """On a write or update DTO, the input type a validator declares that the field takes, else `None`."""
    field_serializer: str | None = None
    """On a read DTO, the name of the model's `@field_serializer` the field sends through."""


@dataclass(frozen=True)
class DtoNested:
    """One forward relation a read DTO nests, and what it points at."""

    name: str
    """The relation's name on the model, which is the field's name."""
    target: str
    """The name of the related model's read DTO the field takes."""
    model: type[Model]
    """The related model, which declares `target`."""
    nullable: bool
    """Whether the relation may be empty, so the field may be `None`."""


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
    nested_fields: tuple[DtoNested, ...] = ()
    """Each nested forward relation, with its target model, in declared order."""

    @property
    def nested(self) -> Mapping[str, str]:
        """Each nested forward relation's name, mapped to the target's read DTO name."""
        return MappingProxyType(
            {nested.name: nested.target for nested in self.nested_fields}
        )


class _Listed:
    """A column the lambda reached, by name; anything more is refused.

    It holds no public attribute, so reading any name on it (`.name`
    included) reaches `__getattr__` and is refused.
    """

    __slots__ = ("_column", "_row")

    def __init__(self, column: str, row: str) -> None:
        self._column = column
        self._row = row

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__"):
            raise AttributeError(item)
        raise _Misuse(f"reads {item!r} on the column {self._column!r}")

    def __repr__(self) -> str:
        return f"{self._row}.{self._column}"

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise _Misuse(f"calls the column {self._column!r}")

    def __getitem__(self, key: Any) -> Any:
        raise _Misuse(f"indexes the column {self._column!r}")

    def __bool__(self) -> bool:
        raise _Misuse(f"tests the column {self._column!r} as a condition")

    def __iter__(self) -> Any:
        raise _Misuse(f"iterates over the column {self._column!r}")

    def __contains__(self, item: Any) -> bool:
        raise _Misuse(f"iterates over the column {self._column!r}")


def _refuse_operator(symbol: str) -> Callable[..., Any]:
    def refuse(self: _Listed, *_: Any) -> Any:
        raise _Misuse(f"applies {symbol} to the column {self._column!r}")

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


def resolve(model: type[Model]) -> dict[str, Dto]:
    """Resolve the DTOs `model` declares in its own `__ferro_dtos__`.

    Args:
        model: The model class whose declaration to read.

    Returns:
        The DTOs by name, in declaration order; empty when the model's own
        class body declares none.

    Raises:
        DtoRefusal: The declaration is malformed, a DTO lists a column its
            kind may not carry, or a DTO takes the name of a model of its
            module or of another model's DTO there. The message names the
            model, the DTO and the column, and says what to do.
    """
    declared = model.__dict__.get(FERRO_DTOS)
    if declared is None:
        return {}
    owner = f"{model.__name__}.{FERRO_DTOS}"
    if not isinstance(declared, dict):
        raise DtoRefusal(
            f"{owner} must be a dict from DTO class name to Read, Write or "
            f"Update, not {type(declared).__name__}"
        )
    resolved: dict[str, Dto] = {}
    neighbours = _module_models(model.__module__)
    for name, wrapper in declared.items():
        where = f"{owner}[{name!r}]"
        if (
            not isinstance(name, str)
            or not name.isidentifier()
            or keyword.iskeyword(name)
        ):
            raise DtoRefusal(
                f"{owner} has the key {name!r}: key each DTO by its class name, "
                f"a Python identifier that is not a keyword, such as "
                f"'{model.__name__}Read'"
            )
        _refuse_clashing_name(model, name, wrapper, neighbours)
        if not isinstance(wrapper, _Wrapper):
            row = (
                _row_name(wrapper, model)
                if callable(wrapper)
                else _snake(model.__name__)
            )
            raise DtoRefusal(
                f"{where} is {type(wrapper).__name__}: wrap the column lambda in "
                f"Read, Write or Update, as Read(lambda {row}: ({row}.id,))"
            )
        row = _row_name(wrapper.columns, model)
        columns = tuple(
            _column(model, where, wrapper, column, row)
            for column in _listed_names(where, wrapper, row)
        )
        nested_fields = (
            _nested(model, where, wrapper) if isinstance(wrapper, Read) else ()
        )
        resolved[name] = Dto(
            name=name,
            kind=wrapper.kind,
            model=model,
            columns=columns,
            nested_fields=nested_fields,
        )
    return resolved


def _module_models(module_name: str) -> dict[str, type[Model]]:
    """Every model of a module by class name: the registered ones and those its namespace holds."""
    from .models import Model
    from .registry import REGISTRY

    candidates = [*REGISTRY.models().values()]
    module = sys.modules.get(module_name)
    candidates += list(vars(module).values()) if module is not None else []
    return {
        value.__name__: value
        for value in candidates
        if isinstance(value, type)
        and issubclass(value, Model)
        and value.__module__ == module_name
    }


def _refuse_clashing_name(
    model: type[Model], name: str, wrapper: object, neighbours: dict[str, type[Model]]
) -> None:
    """Refuse a DTO name another class of the model's generated module would take.

    One module's DTOs are classes of one file, which also imports the
    module's models, so a DTO may share its name with neither.
    """
    module_name = model.__module__
    generated = f"{module_name}{DTOS_SUFFIX}"
    declares = f"{model.__name__}.{FERRO_DTOS}"
    kind = wrapper.kind if isinstance(wrapper, _Wrapper) else "read"
    rename = f"'{model.__name__}{kind.capitalize()}'"
    if name in neighbours:
        raise DtoRefusal(
            f"{declares} declares the DTO {name!r}, the name of the model "
            f"{module_name}.{name}, and both are imported into {generated}; "
            f"rename the DTO, as {rename}"
        )
    for other in neighbours.values():
        theirs = other.__dict__.get(FERRO_DTOS)
        if other is not model and isinstance(theirs, dict) and name in theirs:
            raise DtoRefusal(
                f"{declares} and {other.__name__}.{FERRO_DTOS} both declare the "
                f"DTO {name!r}, and one module's DTOs are classes of one file, "
                f"{generated}; rename one of them, as {rename}"
            )


def _nested(model: type[Model], where: str, wrapper: Read) -> tuple[DtoNested, ...]:
    """Check each relation a read DTO nests, and its target, and return them in order."""
    declared = wrapper.nested
    if declared is None:
        return ()
    if not isinstance(declared, Mapping) or not all(
        isinstance(name, str) and isinstance(target, str)
        for name, target in declared.items()
    ):
        raise DtoRefusal(
            f"{where}: nested= maps each forward relation's name to the name of "
            'a read DTO of its model, as nested={"author": "AuthorRead"}, not '
            f"{declared!r}"
        )
    nested_fields = []
    for name, target in declared.items():
        to, nullable = _nested_target(
            model, name, f"{where} nests {name!r} as {target!r}", target
        )
        nested_fields.append(
            DtoNested(name=name, target=target, model=to, nullable=nullable)
        )
    return tuple(nested_fields)


def _nested_target(
    model: type[Model], name: str, nests: str, target: str
) -> tuple[type[Model], bool]:
    """Return the model a nested relation reads, and whether the relation is nullable.

    The one check of a `nested=` entry, which the resolver runs for each.

    Raises:
        DtoRefusal: `name` is no forward relation of `model`, or `target` is
            no read DTO of the model it points at; `nests` opens the
            message, which names the fix.
    """
    from .relations import _resolve_target

    relations = getattr(model, "__ferro_relations__", {})
    relation = relations.get(name)
    if relation is None:
        forward = [n for n, r in relations.items() if isinstance(r, ForwardRelation)]
        fix = (
            f"key nested= by one of its forward relations: {', '.join(forward)}"
            if forward
            else f"declare a Forward relation on {model.__name__}, or drop "
            f"{name!r} from nested="
        )
        raise DtoRefusal(
            f"{nests}, but {model.__name__} has no relation {name!r}; {fix}"
        )
    if not isinstance(relation, ForwardRelation):
        kind = (
            "a reverse relation"
            if isinstance(relation, ReverseRelation)
            else "a many-to-many relation"
        )
        raise DtoRefusal(
            f"{nests}, but {name!r} is {kind}, which holds a list of rows, and "
            "nesting it would send one query per row; drop it from nested= and "
            "read those rows from the related model's own read DTO"
        )
    reference = relation.to
    to = _resolve_target(reference, final=False)
    if to is None:
        shown = getattr(reference, "__forward_arg__", reference)
        raise DtoRefusal(
            f"{nests}, but the model {shown} the relation points at is not "
            "defined; import the module that defines it before reading the DTOs"
        )
    declared = to.__dict__.get(FERRO_DTOS)
    declared = declared if isinstance(declared, dict) else {}
    reads = [n for n, wrapper in declared.items() if isinstance(wrapper, Read)]
    fix = (
        f"name one of its read DTOs: {', '.join(reads)}"
        if reads
        else f'declare one in {to.__name__}.{FERRO_DTOS}, as "{to.__name__}Read": '
        f"Read(lambda {_snake(to.__name__)}: ({_snake(to.__name__)}.id,))"
    )
    wrapper = declared.get(target)
    if wrapper is None:
        raise DtoRefusal(
            f"{nests}, but {to.__name__} declares no DTO {target!r}; {fix}"
        )
    if not isinstance(wrapper, Read):
        kind = wrapper.kind if isinstance(wrapper, _Wrapper) else "malformed"
        raise DtoRefusal(
            f"{nests}, but {target!r} is a {kind} DTO of {to.__name__}, and a "
            f"nested field carries a saved row out; {fix}"
        )
    return to, relation.nullable


def nested(model: type[Model], name: str) -> Any:
    """Return a nested read field's definition, which refuses a relation nothing loaded.

    A generated read class types a nested relation as the related model's
    read DTO and points it at the model through this call. A forward
    relation nothing loaded reads as an instance holding only its key; the
    field refuses it with `InstanceNotLoaded`, so a read DTO never carries a
    relation with only its key.

    Args:
        model: The model that declares the relation.
        name: The relation's name on the model.

    Returns:
        A `FieldInfo` with no default whose validator raises
            `InstanceNotLoaded` for an unloaded instance.

    Raises:
        KeyError: `model` has no relation called `name`.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import BaseModel, ConfigDict

        from ferro import Field, Forward, Model, Relation
        from ferro.dto import nested


        class Writer(Model):
            id: int | None = Field(default=None, primary_key=True)
            name: str


        class Article(Model):
            id: int | None = Field(default=None, primary_key=True)
            writer_id: int = Field(foreign_key=Writer)

            writer: Relation[Writer] = Forward("writer_id")


        class WriterRead(BaseModel):
            model_config = ConfigDict(from_attributes=True)

            name: str


        class ArticleRead(BaseModel):
            model_config = ConfigDict(from_attributes=True)

            writer: Annotated[WriterRead, nested(Article, "writer")]


        read = ArticleRead.model_validate({"writer": {"name": "Ada"}})
        assert read.writer.name == "Ada"
        ```
    """
    model.__ferro_relations__[name]
    # Typed Any: from_annotation reads an Annotated form, though its
    # signature says type[Any].
    annotated: Any = Annotated[Any, BeforeValidator(_refuse_unloaded), PydanticField()]
    return FieldInfo.from_annotation(annotated)


def _refuse_unloaded(value: Any) -> Any:
    from .models import Model

    if isinstance(value, Model):
        require_loaded(value)
    return value


def _listed_names(where: str, wrapper: _Wrapper, row: str) -> list[str]:
    """Run the lambda over a recording row and return the names it lists."""
    shape = f"lambda {row}: ({row}.id, {row}.title)"
    try:
        listed = wrapper.columns(_Row(row))
    except _Misuse as refusal:
        raise DtoRefusal(
            f"{where}: the lambda {refusal}; list each column bare, as {shape}"
        ) from None
    except TypeError as error:
        # Python names the operand's type, the class the user must never see;
        # any other TypeError is a bug in the lambda and keeps its own.
        if _Listed.__name__ not in str(error):
            raise
        raise DtoRefusal(
            f"{where}: the lambda uses a column as a value; list each column "
            f"bare, as {shape}"
        ) from error
    if not isinstance(listed, tuple):
        returned = (
            f"the bare column {row}.{listed._column}"
            if isinstance(listed, _Listed)
            else type(listed).__name__
        )
        raise DtoRefusal(
            f"{where}: the lambda returns {returned}; return a tuple of columns, "
            f"as {shape}, or ({row}.id,) for one"
        )
    names = []
    for item in listed:
        if not isinstance(item, _Listed):
            raise DtoRefusal(
                f"{where}: the lambda lists {item!r}, which is no column; list "
                f"each column as an attribute of {row}, as {shape}"
            )
        if item._column in names:
            raise DtoRefusal(
                f"{where}: the lambda lists {row}.{item._column} twice; list "
                "each column once"
            )
        names.append(item._column)
    return names


def _column(
    model: type[Model], where: str, wrapper: _Wrapper, name: str, row: str
) -> DtoColumn:
    """Check one listed name against the wrapper's kind and return its column."""
    listed = f"{where} lists {row}.{name}"
    drop = f"remove {row}.{name} from the {type(wrapper).__name__} lambda"
    relation = getattr(model, "__ferro_relations__", {}).get(name)
    if relation is not None:
        raise DtoRefusal(
            f"{listed}, a relation, not a column: "
            + _relation_fix(relation, wrapper, name, row, drop)
        )
    if name in model.__ferro_retired_names__:
        raise DtoRefusal(
            f"{listed}.{retired_clause(model, name)} "
            f"Remove {row}.{name} from the {type(wrapper).__name__} lambda."
        )
    field_info = model.model_fields.get(name)
    if field_info is None:
        columns = list(model.model_fields)
        close = difflib.get_close_matches(name, columns, n=1)
        hint = f" Did you mean {row}.{close[0]}?" if close else ""
        raise DtoRefusal(
            f"{listed}, but {model.__name__} has no column {name!r}.{hint} "
            f"List one of its columns: {', '.join(columns)}"
        )
    facts = field_facts(model, name)
    generated_from = model.__ferro_generated__.get(name)
    if wrapper.kind != "read" and generated_from is not None:
        inputs = ", ".join(sorted(generated_from))
        raise DtoRefusal(
            f"{listed}, a generated column the database computes from {inputs}, "
            f"which a client cannot set: {drop}, and list it in a Read DTO to "
            "send it out"
        )
    if wrapper.kind == "update" and facts.primary_key:
        raise DtoRefusal(
            f"{listed}, {model.__name__}'s primary key, which an update never "
            f"changes: {drop}, and list it in a Write DTO to set it on a new row"
        )
    if wrapper.kind == "update" and field_info.frozen:
        raise DtoRefusal(
            f"{listed}, a frozen field, which an update never changes: {drop}, "
            "and list it in a Write DTO to set it on a new row"
        )
    if wrapper.kind == "update" and model.model_config.get("frozen"):
        raise DtoRefusal(
            f"{listed}, a column of the frozen model "
            f"{model.__name__}, whose rows an update never changes: {drop}, or "
            f"drop frozen=True from {model.__name__}'s model_config to update "
            "its rows"
        )
    secret = facts.secret_class
    if wrapper.kind == "read" and secret is not None:
        raise DtoRefusal(
            f"{listed}, a {secret.__name__} column, which a read DTO would send "
            f"as stars in place of its value: {drop}"
        )
    if wrapper.kind == "read":
        sent_by = _carried_serializer(model, name)
        serializer = (
            model.__pydantic_decorators__.field_serializers[sent_by]
            if sent_by
            else None
        )
        if serializer is not None and _takes_instance(serializer):
            raise DtoRefusal(
                f"{listed}, but {_instance_serializer_refusal(model, name, sent_by)}"
            )
        read_type, kept = _read_type(model, name)
        return DtoColumn(
            name=name,
            annotation=field_info.annotation,
            field=field_info,
            field_type=read_type,
            serializers=kept,
            field_serializer=_carried_serializer(model, name),
        )
    written, field_node = _write_field(model, name)
    return DtoColumn(
        name=name,
        annotation=field_info.annotation,
        field=field_info,
        field_type=_update_type(written) if wrapper.kind == "update" else written,
        input_type=field_node.input_type,
    )


def _update_type(written: Any) -> Any:
    """`written` admitting `None`, as an update field types a column it may leave unsent."""
    admits_none = typing.get_origin(written) in (
        typing.Union,
        types.UnionType,
    ) and type(None) in typing.get_args(written)
    return written if admits_none else typing.Union[written, None]


def _relation_fix(
    relation: object, wrapper: _Wrapper, name: str, row: str, drop: str
) -> str:
    """The fix for a relation listed in a column lambda, by relation and DTO kind.

    Only a forward relation has a foreign-key column on this table, and a
    read DTO nests forward relations only, so a reverse or many-to-many
    relation is removed from any DTO.
    """
    if not isinstance(relation, ForwardRelation):
        if wrapper.kind == "read":
            return (
                f"{drop}; a read DTO nests forward relations only, so read these "
                "rows from the related model's own DTO"
            )
        return f"{drop}; a {wrapper.kind} DTO sets this table's own columns only"
    foreign_key = f"{row}.{relation.fk_column}"
    if wrapper.kind == "read":
        return (
            f'nest it with Read(..., nested={{"{name}": "<a read DTO of the '
            f'related model>"}}), or list its foreign-key column {foreign_key}'
        )
    return f"list its foreign-key column {foreign_key} instead"


def column(model: type[Model], name: str) -> Any:
    """Return a model field's definition with its database options left behind.

    A generated DTO class points each field at the model through this call,
    so the field's type checks, its constraints (`max_length=120`, an
    `annotated_types` bound, `StringConstraints`) and its default are read
    from the model when the generated file is imported. A DTO checks the
    shape of a request and the model checks the rules of a row, so no
    function that validates, transforms or serializes a value is carried:
    not a `@field_validator`, `@model_validator` or `@field_serializer`,
    and not an `AfterValidator`, `BeforeValidator`, `WrapValidator`,
    `PlainValidator`, `PlainSerializer` or `WrapSerializer` in the column's
    `Annotated` metadata or inside a `type` alias it names. Each validator
    runs once, on the model, when the row is built or patched, and a
    serializer is carried by a read DTO alone. A required field uses this call inside `Annotated`, a
    defaulted one as the default.

    Args:
        model: The model that declares the field.
        name: The field's name on the model.

    Returns:
        A new `FieldInfo` built from the model's field, without the
            options `Field()` keeps for the database and without its
            validator and serializer functions.

    Raises:
        KeyError: `model` has no field called `name`.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import BaseModel

        from ferro import Field, Model
        from ferro.dto import column


        class Article(Model):
            id: int | None = Field(default=None, primary_key=True)
            title: str = Field(unique=True, max_length=120)
            tags: list[str] = Field(default_factory=list)


        class ArticleWrite(BaseModel):
            title: Annotated[str, column(Article, "title")]
            tags: list[str] = column(Article, "tags")


        schema = ArticleWrite.model_json_schema()["properties"]["title"]
        assert schema == {"maxLength": 120, "title": "Title", "type": "string"}
        assert ArticleWrite(title="On sorting").tags == []
        ```
    """
    declared = model.model_fields[name]
    return _rebuilt(declared, _carried_metadata(model, name))


def _carried_metadata(model: type[Model], name: str) -> list[Any]:
    """The field's metadata a write or update DTO field carries: its constraints alone.

    A column whose input type is taken from a validator over the node the
    field's own constraints apply to carries none: they were written for the
    value after that validator.
    """
    if _write_field(model, name)[1].took_input:
        return []
    return [
        item
        for item in model.model_fields[name].metadata
        if not isinstance(item, FerroField) and _WRITE.keeps(item)
    ]


_NO_INPUT_TYPE = object()
"""What `_node_input` returns for a node whose validators declare no input."""


def _node_input(validators: list[tuple[str, Any]]) -> Any:
    """The input type one node's validators declare, as pydantic's JSON schema shows it.

    `validators` lists the node's before, wrap and plain validators
    innermost first, each as its mode and its `json_schema_input_type`.
    Walking from the one that runs first inward, the first before or wrap
    validator that sets an input type gives it; one that does not passes the
    question inward. A plain validator replaces everything inside it, so it
    ends the walk: its own input type when set (pydantic's default for it is
    `Any`), else none, and the node keeps its declared type.
    """
    for mode, given in reversed(validators):
        if mode == "plain":
            return _NO_INPUT_TYPE if given is Any else given
        if given is not PydanticUndefined:
            return given
    return _NO_INPUT_TYPE


_INPUT_MODES = {
    BeforeValidator: "before",
    WrapValidator: "wrap",
    PlainValidator: "plain",
}
"""Each `Annotated` validator class that runs before the type check, by mode."""


def _validator_items(items: Iterable[Any]) -> list[tuple[str, Any]]:
    """The before, wrap and plain validators among a node's `Annotated` items, in order."""
    return [
        (_INPUT_MODES[type(item)], item.json_schema_input_type)
        for item in items
        if type(item) in _INPUT_MODES
    ]


def _field_validators(model: type[Model], name: str) -> list[tuple[str, Any]]:
    """The validators of a field's outermost node, innermost first.

    That node is the field's own `Annotated` items, which pydantic applies
    first, then the model's `@field_validator`s over the field (one over
    `"*"` included) in the order the model declares them, each wrapping
    what came before, so the last declared runs first.
    """
    validators = _validator_items(model.model_fields[name].metadata)
    for decorator in model.__pydantic_decorators__.field_validators.values():
        info = decorator.info
        if (name in info.fields or "*" in info.fields) and info.mode != "after":
            validators.append((info.mode, info.json_schema_input_type))
    return validators


def fingerprint(dtos: Iterable[Dto]) -> str:
    """Return a digest of the source `ferro dto sync` writes for `dtos`.

    The digest is taken over the generated file's text apart from the
    `require_current` call that holds it and the comment above that call. So it changes exactly when a line of the
    file would: a DTO's name, kind, model, order or columns, a field's type,
    whether it is required, a nested target and whether it may be `None`,
    or the field serializer a read field says it sends through. A constraint or a default
    value is read from the model at import, so changing one changes no line
    and needs no new file.

    Args:
        dtos: The DTOs of one models module, in the order the file lists
            them.

    Returns:
        A hex digest, the same in every process for the same declarations.

    Raises:
        DtoRefusal: A DTO cannot be written as source; the message names
            the fix.
    """
    from ._dto_source import source_digest

    return source_digest(list(dtos))


def module_dtos(module_name: str) -> list[Dto]:
    """Return the DTOs a models module's models declare, in the order its file lists them.

    Args:
        module_name: The models module's dotted name, such as `articles`.

    Returns:
        Each registered model of the module in registration order, and each
            of its DTOs in declaration order; empty when none declares one.

    Raises:
        DtoRefusal: A declaration is refused; the message names the fix.
    """
    from .registry import REGISTRY

    return [
        dto
        for model in REGISTRY.models().values()
        if isinstance(model, type) and model.__module__ == module_name
        for dto in resolve(model).values()
    ]


def require_current(module_name: str, fingerprint: str, *targets: str) -> None:
    """Refuse a generated file whose models' DTOs no longer give its fingerprint.

    `ferro dto sync` writes this call right after each generated file's
    header, ahead of its imports, so a file written from an older
    declaration is refused before it imports a model or builds a class, and
    never serves a request. It imports the models module, and the models
    modules its nested fields point into, before it reads the DTOs.

    Args:
        module_name: The models module the file was written from.
        fingerprint: What [`fingerprint`][ferro.dto.fingerprint] gave the
            module's DTOs when the file was written.
        *targets: The other models modules whose models the file's nested
            fields point at.

    Raises:
        ImportError: The module's DTOs changed since the file was written,
            one of the modules is gone, or the module declares no DTO any
            more; the message names the file and what to do.
    """
    from ._dto_source import dtos_path

    for name in (module_name, *targets):
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as missing:
            if missing.name is None or not (
                name == missing.name or name.startswith(missing.name + ".")
            ):
                raise
            generated = f"{module_name}{DTOS_SUFFIX}"
            if name == module_name:
                # Sync writes no file for a models module it cannot import.
                raise ImportError(
                    f"{generated} was written from the DTOs declared in "
                    f"{module_name}, which no longer imports, so sync cannot "
                    f"write it again; delete {generated.rsplit('.', 1)[-1]}.py "
                    f"and stop importing it"
                ) from missing
            raise ImportError(
                f"{module_name}{DTOS_SUFFIX} is stale: it was written from models "
                f"in {name}, which no longer imports; run `ferro dto sync` to "
                f"write it again"
            ) from missing
    generated = dtos_path(module_name)
    dtos = module_dtos(module_name)
    if dtos and _fingerprint_of(dtos) == fingerprint:
        return
    if not dtos:
        raise ImportError(
            f"{generated} was written from the DTOs declared in {module_name}, "
            f"which declares none any more; stop importing it, then run `ferro "
            f"dto sync`, which removes {generated}"
        )
    declaring = ", ".join(sorted({dto.model.__name__ for dto in dtos}))
    raise ImportError(
        f"{generated} is stale: the DTOs declared in {module_name} (on "
        f"{declaring}) changed since it was written; run `ferro dto sync` to "
        f"write it again"
    )


_fingerprint_of = fingerprint
"""`fingerprint`, for `require_current`, whose parameter takes the name."""


_FIELD_ATTRIBUTES = tuple(
    name
    for name in inspect.signature(PydanticField).parameters
    if name in FieldInfo.__slots__
)
"""Every `Field()` argument a `FieldInfo` keeps as an attribute: its default, alias, title and the rest."""


def _rebuilt(declared: FieldInfo, metadata: list[Any], **settings: Any) -> FieldInfo:
    """A new `FieldInfo` with `declared`'s attributes, `settings` over them, and `metadata`.

    It is built through `Field()` and `FieldInfo.from_annotation`, never by
    assigning onto a copy: a copy's assigned default is lost on some
    Pydantic versions when the DTO class is built.
    """
    attributes = {name: getattr(declared, name) for name in _FIELD_ATTRIBUTES}
    # Typed Any: from_annotation reads an Annotated form, though its
    # signature says type[Any].
    annotated: Any = Annotated[
        Any, *metadata, PydanticField(**{**attributes, **settings})
    ]
    return FieldInfo.from_annotation(annotated)


def update_column(model: type[Model], name: str) -> Any:
    """Return a model field's definition for an update DTO, with no value by default.

    A generated update class types each field `<type> | None` and points it
    at the model through this call, so a field the client leaves out is
    unset. A null clears a nullable column. For a column the model declares
    non-nullable, the field refuses a null, and its JSON schema has no
    `null`.

    Args:
        model: The model that declares the field.
        name: The field's name on the model.

    Returns:
        What [`column`][ferro.dto.column] returns for the field, with no
            default value, and refusing a null where the column is not
            nullable.

    Raises:
        KeyError: `model` has no field called `name`.

    Examples:
        ```python {test=run prelude=reference}
        from pydantic import BaseModel, ValidationError

        from ferro import Field, Model
        from ferro.dto import update_column


        class Article(Model):
            id: int | None = Field(default=None, primary_key=True)
            title: str
            summary: str | None = None


        class ArticleUpdate(BaseModel):
            title: str | None = update_column(Article, "title")
            summary: str | None = update_column(Article, "summary")


        assert ArticleUpdate().model_dump(exclude_unset=True) == {}
        assert ArticleUpdate(summary=None).model_fields_set == {"summary"}
        try:
            ArticleUpdate(title=None)
        except ValidationError as refused:
            assert refused.errors()[0]["loc"] == ("title",)
        else:
            raise AssertionError("a null title is refused")
        ```
    """
    metadata = _carried_metadata(model, name)
    if not field_facts(model, name).nullable:
        # Last in the metadata, so the outermost validator: it runs first.
        metadata.append(_NotNull())
    return _rebuilt(
        model.model_fields[name],
        metadata,
        default=PydanticUndefined,
        # A factory, not `default=None`: the JSON schema then shows no
        # default, since leaving a field out leaves the column as it was.
        default_factory=_unset,
        # The None an omitted field gets means "not sent", so no rule checks
        # it, whatever the model says about validating defaults.
        validate_default=False,
    )


def _unset() -> None:
    """The value of an update field the client left out."""
    return None


class _NotNull:
    """An update field's refusal of a null, for a column that is not nullable."""

    def __get_pydantic_core_schema__(
        self, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_before_validator_function(
            _refuse_null, handler(source)
        )

    def __get_pydantic_json_schema__(
        self, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        shown = handler(schema)
        if {"type": "null"} not in shown.get("anyOf", ()):
            return shown
        kept = [item for item in shown["anyOf"] if item != {"type": "null"}]
        rest = {key: value for key, value in shown.items() if key != "anyOf"}
        return {**kept[0], **rest} if len(kept) == 1 else {"anyOf": kept, **rest}


def _refuse_null(value: Any) -> Any:
    if value is None:
        raise PydanticCustomError(
            "null_refused",
            "Input should not be null: the column is not nullable, so leave the "
            "field out to keep its value",
        )
    return value


def serializers(model: type[Model], name: str) -> Any:
    """Return the serializers in a model field's `Annotated` metadata, and nothing else.

    A generated read class types a field whose metadata holds a serializer
    `Annotated[<type>, serializers(Model, "name")]`, so the value is sent
    the way the model sends it. No constraint, validator or default comes
    with it: a read DTO checks types only.

    Args:
        model: The model that declares the field.
        name: The field's name on the model.

    Returns:
        A `FieldInfo` holding only the field's `PlainSerializer` and
            `WrapSerializer` items, wherever they sit in its read type, with
            no default.

    Raises:
        KeyError: `model` has no field called `name`.
        DtoRefusal: The field's type cannot be a read type, such as one
            holding two different serializers; the message names the fix.

    Examples:
        ```python {test=run prelude=reference}
        from decimal import Decimal
        from typing import Annotated

        from pydantic import BaseModel, PlainSerializer

        from ferro import Field, Model
        from ferro.dto import serializers


        class Invoice(Model):
            id: int | None = Field(default=None, primary_key=True)
            total: Annotated[Decimal, PlainSerializer(str)] = Field(gt=0)


        class InvoiceRead(BaseModel):
            total: Annotated[Decimal, serializers(Invoice, "total")]


        assert InvoiceRead(total=Decimal("-1")).model_dump() == {"total": "-1"}
        ```
    """
    _, kept = _read_type(model, name)
    # Typed Any: from_annotation reads an Annotated form, though its
    # signature says type[Any].
    annotated: Any = Annotated[Any, *kept, PydanticField()]
    return FieldInfo.from_annotation(annotated)


def _carried_serializer(model: type[Model], name: str) -> str | None:
    """The name of the model's `@field_serializer` that sends the field, if any.

    Pydantic sends a field through the last field serializer declared over
    it, by name or by `"*"`, so a read field carries that one.
    """
    names = [
        key
        for key, serializer in model.__pydantic_decorators__.field_serializers.items()
        if name in serializer.info.fields or "*" in serializer.info.fields
    ]
    return names[-1] if names else None


def serializer_of(model: type[Model], name: str) -> Any:
    """Return the model's `@field_serializer` over a field, for a read DTO's field.

    A generated read class types a field the model sends through a field
    serializer `Annotated[<type>, serializer_of(Model, "name")]`, so the DTO
    sends the value the way the model does. A serializer that takes `self`
    may read columns the DTO does not hold, so it is refused.

    Args:
        model: The model that declares the field.
        name: The field's name on the model.

    Returns:
        An `Annotated` item that sends the field through the model's field
            serializer.

    Raises:
        KeyError: The model declares no field serializer over `name`.
        DtoRefusal: The serializer takes `self`; the message names the fix.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import BaseModel, field_serializer

        from ferro import Field, Model
        from ferro.dto import serializer_of


        class Lamp(Model):
            id: int | None = Field(default=None, primary_key=True)
            watts: int

            @field_serializer("watts")
            @staticmethod
            def show_watts(watts: int) -> str:
                return f"{watts} W"


        class LampRead(BaseModel):
            watts: Annotated[int, serializer_of(Lamp, "watts")]


        assert LampRead(watts=40).model_dump() == {"watts": "40 W"}
        ```
    """
    carried = _carried_serializer(model, name)
    if carried is None:
        raise KeyError(f"{model.__name__} declares no field serializer over {name}")
    serializer = model.__pydantic_decorators__.field_serializers[carried]
    if _takes_instance(serializer):
        raise DtoRefusal(_instance_serializer_refusal(model, name, carried))
    info = serializer.info
    kind = WrapSerializer if info.mode == "wrap" else PlainSerializer
    return kind(serializer.func, return_type=info.return_type, when_used=info.when_used)


def _takes_instance(serializer: Any) -> bool:
    """Whether a field serializer receives the instance, as pydantic reads it: a first parameter named `self`."""
    try:
        parameters = list(inspect.signature(serializer.func).parameters)
    except (TypeError, ValueError):
        return False
    return bool(parameters) and parameters[0] == "self"


def _instance_serializer_refusal(model: type[Model], name: str, method: str) -> str:
    """Why a read DTO cannot carry a field serializer that receives the instance, and the fix."""
    return (
        f"{model.__name__}.{method} sends {name} and receives the instance as "
        "self, so it may read a column the read DTO does not list; write it "
        "without self, as a @staticmethod taking the value, or put the "
        f"serializer in the column's type, as `{name}: Annotated[<type>, "
        "PlainSerializer(<function>)]`"
    )


_SERIALIZERS = (PlainSerializer, WrapSerializer)

_VALIDATORS = (AfterValidator, BeforeValidator, PlainValidator, WrapValidator)


@dataclass(frozen=True)
class _ItemRule:
    """Which of a column's `Annotated` items a field keeps, and how its refusals say so."""

    keeps: Callable[[Any], bool]
    """Whether the field keeps an `Annotated` item."""
    left: str
    """What the kind leaves behind, as a refusal names it."""
    named: str
    """The DTOs the rule is for, as a refusal names them."""
    fix: str
    """Where the left-behind item goes instead, as a refusal says it."""
    takes_input: bool = False
    """Whether a node whose validator declares `json_schema_input_type` becomes that type."""


_READ = _ItemRule(
    keeps=lambda item: isinstance(item, _SERIALIZERS),
    left="a constraint",
    named="a read DTO",
    fix="check the rule in a field validator on the model",
)
"""A read field checks types only and keeps the serializers, which say how a value is sent."""

_WRITE = _ItemRule(
    keeps=lambda item: not isinstance(item, (*_VALIDATORS, *_SERIALIZERS)),
    left="a validator or serializer",
    named="a write or update DTO",
    fix="put the function on the model's field, as `Annotated[<alias>, "
    "AfterValidator(<function>)]`",
    takes_input=True,
)
"""A write or update field checks a request's shape: its constraints, no user function."""

_INPUT = _ItemRule(
    keeps=lambda item: False,
    left="a constraint, validator or serializer",
    named="a write or update DTO",
    fix="declare the input type without it, and check the rule on the model's field",
)
"""A field typed by a declared input type keeps none of its `Annotated` items."""


_WRITE_FIELDS: weakref.WeakKeyDictionary[type, dict[str, tuple[Any, _FieldNode]]] = (
    weakref.WeakKeyDictionary()
)
"""Each model's write fields as the walk resolved them, by field name."""


def _write_field(model: type[Model], name: str) -> tuple[Any, _FieldNode]:
    """Return a write or update field's type and the walk's report, resolving each column once.

    The resolver and `column` / `update_column`, which a generated file
    calls when it is imported, read the same resolution.

    Raises:
        DtoRefusal: See `_walk_write_field`.
    """
    resolved = _WRITE_FIELDS.setdefault(model, {})
    if name not in resolved:
        resolved[name] = _walk_write_field(model, name)
    return resolved[name]


def _walk_write_field(model: type[Model], name: str) -> tuple[Any, _FieldNode]:
    """Return the type a write or update DTO gives a column, and the walk's report on the field's node.

    The one decision of what such a field checks, made by one walk over the
    column's type: every validator and serializer function is left behind,
    at any depth, and the constraints are kept. A node whose validator
    declares `json_schema_input_type` becomes that type with none of its own
    `Annotated` items, since they apply to the value after the validator.
    The field's own `Annotated` items and the model's `@field_validator`s
    over it are the walk's outermost node. The field's own constraints are
    dropped when they apply to the node whose input type is taken: the field
    itself, its type through `type` aliases, or any member of its union,
    since pydantic checks the field's constraints after the union whichever
    member took the value; a node deeper inside, such as a container's
    item, leaves them on the field.

    Raises:
        DtoRefusal: Leaving the function behind leaves a constraint inside
            the type, which the generated file cannot spell; the message
            names the fix.
    """
    declared = model.model_fields[name]
    where = f"{model.__name__}.{name}"
    accepted = _node_input(_field_validators(model, name))
    if accepted is not _NO_INPUT_TYPE:
        written = _type_only(accepted, where, (), set(), _INPUT)
        return written, _FieldNode(took_input=True, input_type=accepted)
    field_node = _FieldNode()
    written = _type_only(declared.annotation, where, (), set(), _WRITE, field_node)
    if written != declared.annotation and _annotated_items(written):
        raise DtoRefusal(
            f"{where}: the field's type {declared.annotation!r} holds a validator "
            "or serializer beside a constraint, and a write or update DTO keeps "
            "the constraint without the function; give the constraint its own "
            "`type` statement, as `type Title = Annotated[str, "
            "StringConstraints(max_length=120)]`, and put the function on the "
            "model's field, as `title: Annotated[Title, AfterValidator(<function>)]`"
        )
    return written, field_node


def _read_type(model: type[Model], name: str) -> tuple[Any, tuple[Any, ...]]:
    """Return the type a read DTO gives a column, and the serializers it keeps.

    The one decision of what a read field checks: the column's type with
    every constraint and validator left behind, at any depth (on the field,
    inside a `type` alias, inside a container or an alias's argument), and
    the key without `None`. A `type` alias keeps its name only when its
    expansion, arguments substituted, already is that read type. Each
    serializer stays where it sat, in an `Annotated` the generated file
    writes with `serializers(Model, "name")`.

    Raises:
        DtoRefusal: The type cannot be written as a read type; the message
            names the fix.
    """
    declared = model.model_fields[name]
    where = f"{model.__name__}.{name}"
    key = _FieldNode(drop_none=field_facts(model, name).primary_key)
    read = _type_only(declared.annotation, where, (), set(), _READ, key)
    on_field = [item for item in declared.metadata if isinstance(item, _SERIALIZERS)]
    if on_field:
        read = Annotated[read, *on_field]
    found = _annotated_items(read)
    if any(serializers != found[0] for serializers in found):
        raise DtoRefusal(
            f"{where}: the field's type {declared.annotation!r} holds two "
            "different serializers, and a read DTO names one set of serializers "
            "per field; give each its own `type` statement that holds the "
            "serializer and no constraint, as `type Money = Annotated[Decimal, "
            "PlainSerializer(str)]`, and use those names in the field's type"
        )
    return read, found[0] if found else ()


@dataclass
class _FieldNode:
    """The walk's report on the node a field's own constraints apply to."""

    took_input: bool = False
    """Whether that node took the input type its validator declares."""
    input_type: Any = None
    """The input type it took, as declared."""
    drop_none: bool = False
    """Whether the walk takes `None` out of that node's union: a read DTO's key."""


def _type_only(
    annotation: Any,
    where: str,
    seen: tuple[Any, ...],
    recursed: set[Any],
    rule: _ItemRule,
    field_node: _FieldNode | None = None,
) -> Any:
    """`annotation` with every `Annotated` item `rule` does not keep left behind, at any depth.

    A `type` alias, generic or not, is expanded with its arguments; it is
    returned by name only when nothing in the expansion was left behind.
    `field_node`, given while the walk stands on the node a field's own
    constraints apply to (the field's type, through its unions and `type`
    aliases, as pydantic applies them), records whether that node, or one of
    its union's members, took a declared input type, and with `drop_none`
    set the walk takes `None` out of that node's union, as a read DTO types
    its key.
    """
    alias, args = _alias(annotation)
    if alias is not None:
        # `seen` holds each alias with the arguments it was given while its
        # value is walked, so only a value that names itself again meets
        # itself: `Id[Id[int]]` walks `Id[int]` as a new node. Membership
        # is by equality, since an `Annotated` item need not be hashable.
        if annotation in seen:
            recursed.add(alias)
            return annotation
        inside = (*seen, annotation)
        defaults = [
            param.__default__
            for param in alias.__type_params__[len(args) :]
            if param.has_default()
        ]
        unchanged = all(
            _type_only(part, where, inside, recursed, rule) == part
            for part in (alias.__value__, *args, *defaults)
        )
        # Whether a key's alias holds None is read on its expansion, with its
        # arguments in place: `Id[int | None]` holds it, `Id`'s value does not.
        drops_none = False
        if field_node is not None and field_node.drop_none:
            for_key = _expand(
                alias, args, where, rule.named, "to take None out of the key's type"
            )
            drops_none = (
                _type_only(
                    for_key, where, inside, recursed, rule, _FieldNode(drop_none=True)
                )
                != for_key
            )
        if unchanged and not drops_none:
            return annotation
        if alias in recursed:
            raise DtoRefusal(
                f"{where}: the type alias {alias.__name__} refers to itself and "
                f"holds {rule.left}, so {rule.named} cannot write it without "
                f"that; declare `type {alias.__name__}` without it, and "
                f"{rule.fix}"
            )
        why = (
            f"to leave behind {rule.left} it holds"
            if not unchanged
            else "to take None out of the key's type"
        )
        expanded = _expand(alias, args, where, rule.named, why)
        return _type_only(expanded, where, inside, recursed, rule, field_node)
    origin = typing.get_origin(annotation)
    if origin is Annotated and rule.takes_input:
        accepted = _node_input(_validator_items(annotation.__metadata__))
        if accepted is not _NO_INPUT_TYPE:
            if field_node is not None:
                field_node.took_input = True
                field_node.input_type = accepted
            return _type_only(accepted, where, seen, recursed, _INPUT)
    if origin is Annotated:
        inner = _type_only(
            annotation.__origin__, where, seen, recursed, rule, field_node
        )
        kept = [item for item in annotation.__metadata__ if rule.keeps(item)]
        return Annotated[inner, *kept] if kept else inner
    args = typing.get_args(annotation)
    if origin is None or origin is Literal or not args:
        return annotation
    # A field's own constraints apply to its union's value after the member
    # that took it ran its validators (pydantic checks them after the union,
    # on any member), so a member that takes a declared input type takes the
    # field's constraints off the DTO. Through any other container they stay.
    is_union = origin in (typing.Union, types.UnionType)
    if is_union and field_node is not None and field_node.drop_none:
        members = tuple(
            _type_only(arg, where, seen, recursed, rule, field_node)
            for arg in args
            if arg is not type(None)
        )
        if members == args:
            return annotation
        return members[0] if len(members) == 1 else typing.Union[members]
    if is_union and field_node is not None:
        members = [arg for arg in args if arg is not type(None)]
        reports = [_FieldNode() for _ in members]
        walked = iter(
            _type_only(arg, where, seen, recursed, rule, report)
            for arg, report in zip(members, reports, strict=True)
        )
        rebuilt = tuple(arg if arg is type(None) else next(walked) for arg in args)
        if any(report.took_input for report in reports):
            field_node.took_input = True
            if len(members) == 1:
                field_node.input_type = reports[0].input_type
    else:
        rebuilt = tuple(_type_only(arg, where, seen, recursed, rule) for arg in args)
    if rebuilt == args:
        return annotation
    if origin in (typing.Union, types.UnionType):
        return typing.Union[rebuilt]
    return origin[rebuilt]


def _alias(annotation: Any) -> tuple[typing.TypeAliasType | None, tuple[Any, ...]]:
    """The `type` alias `annotation` names, and the arguments it gives it."""
    if isinstance(annotation, typing.TypeAliasType):
        return annotation, ()
    origin = typing.get_origin(annotation)
    if isinstance(origin, typing.TypeAliasType):
        return origin, typing.get_args(annotation)
    return None, ()


def _expand(
    alias: typing.TypeAliasType, args: tuple[Any, ...], where: str, named: str, why: str
) -> Any:
    """The alias's value, each of its type parameters replaced by its own argument.

    `named` is the DTO the refusal names, such as "a read DTO", and `why`
    says what it spells the value out for.

    Raises:
        DtoRefusal: The alias's parameters are not plain type variables
            each given one argument (a `TypeVarTuple`, a `ParamSpec`, or a
            parameter left to its default), so its value is not spelled out.
    """
    value = alias.__value__
    params = alias.__type_params__
    if not params:
        return value
    if len(args) != len(params) or not all(
        isinstance(param, typing.TypeVar) for param in params
    ):
        names = ", ".join(param.__name__ for param in params)
        raise DtoRefusal(
            f"{where}: the type alias {alias.__name__}[{names}] is given "
            f"{len(args)} argument(s), and {named} spells its value out only "
            "when each parameter is a plain type variable given its own "
            f"argument, {why}; spell the type "
            f"out on the field, as {alias.__name__}'s value with each argument "
            "in place"
        )
    by_param = dict(zip(params, args, strict=True))
    if isinstance(value, typing.TypeVar):
        return by_param[value]
    needed = getattr(value, "__parameters__", ())
    if not needed:
        return value
    return value[tuple(by_param[param] for param in needed)]


def _annotated_items(annotation: Any) -> list[tuple[Any, ...]]:
    """The items of each `Annotated` form in a type, outside any alias it names."""
    if _alias(annotation)[0] is not None:
        return []
    found = []
    if typing.get_origin(annotation) is Annotated:
        found.append(tuple(annotation.__metadata__))
        annotation = annotation.__origin__
    for arg in typing.get_args(annotation):
        found += _annotated_items(arg)
    return found


_VALUE_SETTINGS = frozenset(
    {
        "str_strip_whitespace",
        "str_to_lower",
        "str_to_upper",
        "str_min_length",
        "str_max_length",
        "allow_inf_nan",
        "coerce_numbers_to_str",
        "revalidate_instances",
    }
)
"""The model settings that constrain or change a value, which a read class leaves behind.

A read class checks types only, so a row saved before one of these was set
still reads as it was stored. `revalidate_instances` would run a nested
model's own validators on a stored value again.
"""


def config(
    model: type[Model], *, kind: DtoKind = "write", **settings: Any
) -> ConfigDict:
    """Return a model's own Pydantic settings for a DTO class, with `settings` over them.

    A generated DTO class takes its `model_config` from here, so a setting
    the model declares, such as `str_strip_whitespace=True`, treats a DTO's
    input as it treats the model's. The four settings every Ferro model
    carries (`from_attributes`, `use_attribute_docstrings`,
    `arbitrary_types_allowed` and `extra`) are left out. A read class is
    built from attributes and checks types only, so it also leaves out
    every setting that constrains or changes a value (`str_max_length`,
    `str_strip_whitespace` and the like); one that shapes the class or its
    output, such as an alias generator or a serialization setting, stays.

    Args:
        model: The model whose settings to copy.
        kind: The kind of DTO the class is: `"read"` sets
            `from_attributes=True` and leaves out the value settings;
            `"write"` and `"update"` copy every setting.
        **settings: Settings the DTO's kind sets over the copy, such as
            `extra="forbid"` for a write DTO.

    Returns:
        The model's settings without the four, updated with `settings`.

    Examples:
        ```python {test=run prelude=reference}
        from pydantic import ConfigDict

        from ferro import Field, Model
        from ferro.dto import config


        class Article(Model):
            model_config = ConfigDict(str_strip_whitespace=True)

            id: int | None = Field(default=None, primary_key=True)


        assert config(Article, extra="forbid") == {
            "str_strip_whitespace": True,
            "extra": "forbid",
        }
        ```
    """
    from .models import Model

    left_out = Model.model_config.keys() | (_VALUE_SETTINGS if kind == "read" else ())
    own = {
        key: value for key, value in model.model_config.items() if key not in left_out
    }
    if kind == "read":
        own["from_attributes"] = True
    return ConfigDict(**{**own, **settings})
