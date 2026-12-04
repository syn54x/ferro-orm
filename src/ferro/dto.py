"""DTOs declared on a model in `__ferro_dtos__`, and the one resolver that reads them.

A model lists its read, write and update DTOs as wrappers around a column
lambda. `resolve` turns that declaration into `Dto` values and raises every
refusal; `Model.dtos()` and the DTO generator both call it, so they cannot
disagree. It runs when the declaration is read, never at class definition.

A class `ferro dto sync` writes prints each field's type as the model
spells it and points at the model through `column` (`update_column`,
`read_column`) and `config`, so the type each field checks, its default
and the model's settings are taken from the model, by reference, when the
generated file is imported. A write or update field checks the column's
own type, a validator written in it included; a validator on the model
class runs on the model alone. A read field checks the type with every
constraint and validator left behind.
"""

from __future__ import annotations

import difflib
import importlib
import inspect
import keyword
import re
import sys
import types
import typing
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal

from annotated_types import BaseMetadata, GroupedMetadata
from pydantic import (
    AfterValidator,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    PlainSerializer,
    PlainValidator,
    Tag,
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
    """The field's type as the generated class prints it: the model's spelling, changed at the top only.

    A read DTO's key has no `None` and an update field gains `| None`; any
    other field is typed as the model annotates it, `type` alias names kept.
    """
    runtime_type: Any
    """The type the field checks, which the generated class takes from the model and never prints."""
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
        printed = field_info.annotation
        if facts.primary_key:
            printed = _without_none(printed, f"{model.__name__}.{name}")
        return DtoColumn(
            name=name,
            annotation=field_info.annotation,
            field=field_info,
            field_type=printed,
            runtime_type=_read_runtime(model, name),
            field_serializer=sent_by,
        )
    if wrapper.kind == "update":
        return DtoColumn(
            name=name,
            annotation=field_info.annotation,
            field=field_info,
            field_type=_update_type(field_info.annotation),
            runtime_type=_update_runtime(model, name),
        )
    return DtoColumn(
        name=name,
        annotation=field_info.annotation,
        field=field_info,
        field_type=field_info.annotation,
        runtime_type=_write_runtime(model, name),
    )


def _update_type(written: Any) -> Any:
    """`written` admitting `None` at its top, as an update field is printed: it may be left unsent."""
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
    """Return a write DTO field's definition, its type taken from the model's column.

    A generated write class points each field at the model through this
    call, so the field checks the column's own type when the generated file
    is imported, whatever type the file prints: its constraints
    (`max_length=120`, an `annotated_types` bound, `StringConstraints`),
    every validator written in the type (an `AfterValidator` in the
    column's `Annotated` metadata, inside a `type` alias, under `| None` or
    on a container's item) and its default. A validator on the model class,
    a `@field_validator` or `@model_validator`, is a rule of the row and
    runs on the model alone. No serializer is carried: a write DTO's dump
    is the value it holds. A validator in the type that takes `info` is
    refused, since the DTO validates the column without the row's other
    columns. A required field uses this call inside `Annotated`, a defaulted
    one as the default.

    Args:
        model: The model that declares the field.
        name: The field's name on the model.

    Returns:
        A new `FieldInfo` built from the model's field, without the
            options `Field()` keeps for the database, whose type is the
            column's type without its serializers.

    Raises:
        KeyError: `model` has no field called `name`.
        DtoRefusal: A `@field_validator` over the column declares the input
            it takes, which a DTO cannot run, a serializer sits where it
            cannot be left behind, or a validator in the column's type takes
            `info`; the message names the fix.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import AfterValidator, BaseModel

        from ferro import Field, Model
        from ferro.dto import column


        class Article(Model):
            id: int | None = Field(default=None, primary_key=True)
            title: Annotated[str, AfterValidator(str.strip)] = Field(
                unique=True, max_length=120
            )
            tags: list[str] = Field(default_factory=list)


        class ArticleWrite(BaseModel):
            title: Annotated[str, column(Article, "title")]
            tags: list[str] = column(Article, "tags")


        schema = ArticleWrite.model_json_schema()["properties"]["title"]
        assert schema == {"maxLength": 120, "title": "Title", "type": "string"}
        assert ArticleWrite(title=" On sorting ").title == "On sorting"
        assert ArticleWrite(title="On sorting").tags == []
        ```
    """
    return _rebuilt(model.model_fields[name], [_Runtime(_write_runtime(model, name))])


def fingerprint(dtos: Iterable[Dto]) -> str:
    """Return a digest of the source `ferro dto sync` writes for `dtos`.

    The digest is taken over a line naming the file's format and the
    generated file's text, apart from the `require_current` call that holds
    it and the comment above that call. So it changes exactly when a line
    of the file would: a DTO's name, kind, model, order or columns, a
    field's printed type, whether it is required, a nested target and
    whether it may be `None`, or the field serializer a read field says it
    sends through. A constraint, a validator, a default value or the body of
    a `type` alias is taken from the model at import, so changing one
    changes no line and needs no new file. A file written under an earlier
    format reads as stale once.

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


_OUTPUT_ATTRIBUTES = frozenset({"serialization_alias", "exclude", "exclude_if"})
"""The `Field()` arguments that shape only how a model sends a value out.

A write or update field leaves them behind, so the body's dump holds what
the client sent. A read field keeps them, so it sends a row as the model
does.
"""


def _rebuilt(declared: FieldInfo, metadata: list[Any], **settings: Any) -> FieldInfo:
    """A new write or update `FieldInfo`: `declared`'s attributes but its output ones, `settings` over them, and `metadata`.

    It is built through `Field()` and `FieldInfo.from_annotation`, never by
    assigning onto a copy: a copy's assigned default is lost on some
    Pydantic versions when the DTO class is built.
    """
    attributes = {
        name: getattr(declared, name)
        for name in _FIELD_ATTRIBUTES
        # The discriminator rides in the checked type (`_discriminated`).
        if name not in _OUTPUT_ATTRIBUTES and name != "discriminator"
    }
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
            default value, taking a null where the column is nullable and
            refusing one, before any validator in the type runs, where it
            is not.

    Raises:
        KeyError: `model` has no field called `name`.
        DtoRefusal: As [`column`][ferro.dto.column] raises it.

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
    return _rebuilt(
        model.model_fields[name],
        [_Runtime(_update_runtime(model, name))],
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


def read_column(model: type[Model], name: str) -> Any:
    """Return a read DTO field's marker, which gives the field its type from the model's column.

    A generated read class types each field `Annotated[<type>, read_column(Model,
    "name")]`, so the field checks the column's type with every constraint
    and validator left behind, at any depth, and the key without `None`: a
    read DTO checks types only, and a row saved before a rule was added
    still reads. Each serializer stays where it sat, a field the model
    sends through a `@field_serializer` is sent through it, and the field
    keeps the model field's output settings (`exclude`, `exclude_if`,
    `serialization_alias`), so a row is sent the way the model sends it: a
    column the model excludes is read and never sent.

    Args:
        model: The model that declares the field.
        name: The field's name on the model.

    Returns:
        A required `FieldInfo` holding the model field's output settings,
            whose type is the read type, whatever type the class prints.

    Raises:
        KeyError: `model` has no field called `name`.
        DtoRefusal: The column's type cannot be a read type, such as a
            constraint inside a `type` alias that refers to itself; the
            message names the fix.

    Examples:
        ```python {test=run prelude=reference}
        from decimal import Decimal
        from typing import Annotated

        from pydantic import BaseModel, PlainSerializer

        from ferro import Field, Model
        from ferro.dto import read_column


        class Invoice(Model):
            id: int | None = Field(default=None, primary_key=True)
            total: Annotated[Decimal, PlainSerializer(str)] = Field(gt=0)


        class InvoiceRead(BaseModel):
            total: Annotated[Decimal, read_column(Invoice, "total")]


        assert InvoiceRead(total=Decimal("-1")).model_dump() == {"total": "-1"}
        ```
    """
    declared = model.model_fields[name]
    output = {name: getattr(declared, name) for name in _OUTPUT_ATTRIBUTES}
    # Typed Any: from_annotation reads an Annotated form, though its
    # signature says type[Any].
    annotated: Any = Annotated[
        Any, _Runtime(_read_runtime(model, name)), PydanticField(**output)
    ]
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

_CONSTRAINTS = (BaseMetadata, GroupedMetadata, FieldInfo)
"""What a constraint in `Annotated` metadata is: an `annotated_types` bound, a group of them, or `Field(...)`."""


def _read_item(item: Any) -> Any:
    """What a read field keeps of one `Annotated` item, or `None` for nothing.

    A serializer is kept as it is. A validator or a constraint is left
    behind. An item that builds its own schema, such as the encoder in
    `Base64Bytes`, both validates and serializes: the read field keeps how
    it sends a value and not how it reads one, since a stored value is
    already what the item made it. Anything else (a docstring, a JSON
    schema note) checks nothing and is kept. A union's `Tag` and
    `Discriminator`, and the discriminator of a `Field(...)` in the type,
    select which member reads a stored value, so they are kept too.
    """
    if isinstance(item, (*_SERIALIZERS, Tag, Discriminator)):
        return item
    if isinstance(item, FieldInfo) and item.discriminator is not None:
        return PydanticField(discriminator=item.discriminator)
    if isinstance(item, (*_VALIDATORS, *_CONSTRAINTS)):
        return None
    if hasattr(item, "__get_pydantic_core_schema__"):
        return _SendsAs(item)
    return item


def _write_item(item: Any) -> Any:
    """What a write or update field keeps of one `Annotated` item: all but a serializer."""
    return None if isinstance(item, _SERIALIZERS) else item


class _SendsAs:
    """An `Annotated` item that sends a value as `item` does and reads it as the type alone."""

    __slots__ = ("item",)

    def __init__(self, item: Any) -> None:
        self.item = item
        """The item whose serialization the field keeps."""

    def __repr__(self) -> str:
        return f"_SendsAs({self.item!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _SendsAs) and other.item == self.item

    def __hash__(self) -> int:
        try:
            return hash((_SendsAs, self.item))
        except TypeError:
            return hash(_SendsAs)

    def __get_pydantic_core_schema__(
        self, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        schema = handler(source)
        sends = handler.generate_schema(Annotated[source, self.item]).get(
            "serialization"
        )
        if sends is None:
            return schema
        return typing.cast(core_schema.CoreSchema, {**schema, "serialization": sends})

    def __get_pydantic_json_schema__(
        self, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        shown = handler(schema)
        own = getattr(self.item, "__get_pydantic_json_schema__", None)
        if handler.mode != "serialization" or own is None:
            return shown
        return own(schema, handler)


class _Runtime:
    """An `Annotated` item: the field checks `runtime`, whatever type the file prints.

    The generated file prints a column's type for a reader and a type
    checker, as the model spells it; the type the field checks is taken
    from the model here, by reference, and never printed.
    """

    __slots__ = ("runtime",)

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        """The type the field checks."""

    def __repr__(self) -> str:
        return f"_Runtime({self.runtime!r})"

    def __get_pydantic_core_schema__(
        self, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return handler.generate_schema(self.runtime)


def _write_runtime(model: type[Model], name: str) -> Any:
    """The type a write field checks: the column's own type and metadata, less its serializers.

    A validator written in the type is part of the type and runs on the DTO
    as on the model. A validator on the model class does not, so one that
    declares the input it takes is refused: the DTO would refuse that input.
    A validator in the type that takes `info` is refused too, since the DTO
    validates the column without the row's other columns. A serializer is
    left behind, so the DTO dumps the value it holds; the type is walked only
    when it holds one.

    Raises:
        DtoRefusal: A `@field_validator` over the column declares
            `json_schema_input_type`, a serializer sits where the walk cannot
            leave it behind, or a validator in the column's type takes
            `info`; the message names the fix.
    """
    declared = model.model_fields[name]
    where = f"{model.__name__}.{name}"
    for method, decorator in model.__pydantic_decorators__.field_validators.items():
        info = decorator.info
        over = name in info.fields or "*" in info.fields
        if over and info.json_schema_input_type not in (PydanticUndefined, Any):
            raise DtoRefusal(
                f"{where}: {model.__name__}.{method} declares the input it takes "
                "(json_schema_input_type), and a write or update DTO runs no "
                "validator of the model class, so it would refuse that input; "
                "move the validator into the column's type, as "
                f"`{name}: Annotated[<type>, BeforeValidator(<function>, "
                "json_schema_input_type=<input type>)]`"
            )
    kept = [item for item in declared.metadata if not isinstance(item, FerroField)]
    _refuse_info_validator(
        model,
        name,
        Annotated[declared.annotation, *kept] if kept else declared.annotation,
    )
    walk = _Walk(
        where,
        keep=_write_item,
        left="a serializer",
        named="a write or update DTO",
        fix=f"send the value through a @field_serializer on {model.__name__}",
    )
    stripped = walk(declared.annotation)
    # A type that holds no serializer stays the model's own object, unwalked.
    annotation = stripped if walk.changed else declared.annotation
    metadata = [item for item in kept if not isinstance(item, _SERIALIZERS)]
    annotation = _discriminated(annotation, declared)
    return Annotated[annotation, *metadata] if metadata else annotation


def _refuse_info_validator(model: type[Model], name: str, annotation: Any) -> None:
    """Refuse a write or update column whose type holds a validator that takes `info`.

    The DTO validates the column without the row's other columns, so
    `info.data` is not the row, and a rule over another column fails on a
    request with a `KeyError` naming no fix. The validator's signature is
    read, not its body, so one that reads only `info.context` is refused
    too. A NamedTuple's fields are walked, since their validators are handed
    the row's `info.data` on the model; a TypedDict's, a dataclass's or a
    nested model's are not, since theirs see that class's own fields on the
    model and the DTO alike.

    Raises:
        DtoRefusal: Such a validator sits where the model hands it the row's
            columns; the message names the column, the validator and the fix.
    """
    where = f"{model.__name__}.{name}"
    found: list[Any] = []

    met: list[Any] = []

    def note(item: Any) -> Any:
        if isinstance(item, _VALIDATORS) and _takes_info(item):
            found.append(item.func)
        return item

    def fields_of(cls: Any) -> None:
        # A NamedTuple's field validator is handed the row's info.data on the
        # model and nothing on the DTO. A TypedDict's, dataclass's or nested
        # model's sees its own fields on both, so it is not walked.
        if cls in met or not (
            isinstance(cls, type) and issubclass(cls, tuple) and hasattr(cls, "_fields")
        ):
            return
        met.append(cls)
        for hint in typing.get_type_hints(cls, include_extras=True).values():
            walk(hint)

    walk = _Walk(
        where, keep=note, left="", named="a write or update DTO", fix="", leaf=fields_of
    )
    walk(annotation)
    if found:
        shown = getattr(found[0], "__qualname__", repr(found[0]))
        raise DtoRefusal(
            f"{where}: the column's type holds {shown}, a validator that takes "
            "info, and a write or update DTO validates the column without the "
            "row's other columns, so info.data is not the row; move a rule over "
            f"other columns to a @model_validator on {model.__name__}, or drop the "
            "info parameter if the validator does not need it"
        )


def _takes_info(validator: Any) -> bool:
    """Whether a validator's function takes `info`, as Pydantic reads its positional parameters."""
    try:
        parameters = inspect.signature(validator.func).parameters.values()
    except (TypeError, ValueError):
        return False
    positional = [
        parameter
        for parameter in parameters
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and parameter.default is inspect.Parameter.empty
    ]
    return len(positional) == (3 if isinstance(validator, WrapValidator) else 2)


def _discriminated(annotation: Any, declared: FieldInfo) -> Any:
    """`annotation` with the field's `Field(discriminator=...)` in it, where the DTO's checked type keeps it.

    Pydantic applies a field's discriminator to the schema it builds from the
    field's own annotation, which a DTO field replaces with the type it takes
    from the model, so the discriminator moves into that type. It goes in as
    `Field(discriminator=...)`, which Pydantic applies to the built schema
    of the type as it does for the model's field, so every spelling the
    model takes (a `type` alias, a callable `Discriminator`) works the same.
    Every other `Field()` option Pydantic applies to the type is already in
    the field's metadata.
    """
    tag = declared.discriminator
    if tag is None:
        return annotation
    return Annotated[annotation, PydanticField(discriminator=tag)]


def _update_runtime(model: type[Model], name: str) -> Any:
    """The type an update field checks: the write field's, admitting `None` where the column does.

    A null clears a nullable column; for any other column the field refuses
    it before the type runs, so a validator in the type never meets it.
    """
    runtime = typing.Union[_write_runtime(model, name), None]
    if field_facts(model, name).nullable:
        return runtime
    return Annotated[runtime, _NotNull()]


def _read_runtime(model: type[Model], name: str) -> Any:
    """The type a read field checks: the column's type with only its serializers, the key without `None`.

    Raises:
        DtoRefusal: The type cannot be a read type; the message names the fix.
    """
    declared = model.model_fields[name]
    where = f"{model.__name__}.{name}"
    walk = _Walk(
        where,
        keep=_read_item,
        left="a constraint or validator",
        named="a read DTO",
        fix="check the rule in a field validator on the model",
    )
    bare = _discriminated(walk(declared.annotation), declared)
    if field_facts(model, name).primary_key:
        bare = _without_none(bare, where)
    sends = [
        kept
        for item in declared.metadata
        if not isinstance(item, FerroField) and (kept := _read_item(item)) is not None
    ]
    if _carried_serializer(model, name) is not None:
        sends.append(serializer_of(model, name))
    return Annotated[bare, *sends] if sends else bare


def _without_none(annotation: Any, where: str) -> Any:
    """`annotation` without `None` at its top: out of its union, through `Annotated` and `type` aliases.

    A read DTO's key holds a saved row's key, never `None`. An alias keeps
    its name when its value holds no `None` at its top.

    Raises:
        DtoRefusal: An alias on the way is one whose value cannot be spelled
            out with its arguments; the message names the fix.
    """
    alias, args = _alias(annotation)
    if alias is not None:
        expanded = _expand(
            alias, args, where, "a read DTO", "to take None out of the key's type"
        )
        without = _without_none(expanded, where)
        return annotation if without == expanded else without
    origin = typing.get_origin(annotation)
    if origin is Annotated:
        inner = _without_none(annotation.__origin__, where)
        return Annotated[inner, *annotation.__metadata__]
    if origin not in (typing.Union, types.UnionType):
        return annotation
    members = tuple(
        _without_none(arg, where)
        for arg in typing.get_args(annotation)
        if arg is not type(None)
    )
    return typing.Union[members]


_CONTAINERS = (list, tuple, dict)
"""The generic classes a walk rebuilds with an item left behind inside, each one the DTO grid proves."""


@dataclass
class _Walk:
    """One walk over a column's type that leaves behind each `Annotated` item `keep` refuses.

    The result is a runtime type and is never printed, so a `type` alias is
    spelled out with its arguments in place. The walk rebuilds only what the
    DTO grid proves it rebuilds right: `Annotated`, a union, `list`, `tuple`,
    `dict`, and a `type` alias whose parameters are plain type variables,
    each given its own argument. Leaving an item behind anywhere else, or
    inside an alias that refers to itself, is refused, naming the fix; an
    alias that refers to itself and holds nothing to leave behind is kept by
    name.
    """

    where: str
    """The model's field, as `Model.name`, which a refusal names."""
    keep: Callable[[Any], Any]
    """What the walk keeps of an `Annotated` item: the item, what stands in for it, or `None`."""
    left: str
    """What the walk leaves behind, as a refusal names it."""
    named: str
    """The DTOs the walk is for, as a refusal names them."""
    fix: str
    """Where the left-behind item goes instead, as a refusal says it."""
    changed: int = 0
    """How many `Annotated` items the walk has left behind or replaced so far."""
    recursed: list[Any] = field(default_factory=list)
    """Each alias, with its arguments, that the walk met inside its own value."""
    leaf: Callable[[Any], None] | None = None
    """Called with each type the walk reaches and does not take apart, such as a class."""

    def __call__(self, annotation: Any, inside: tuple[Any, ...] = ()) -> Any:
        alias, args = _alias(annotation)
        if alias is not None:
            return self._alias(annotation, alias, args, inside)
        origin = typing.get_origin(annotation)
        if origin is Annotated:
            inner = self(annotation.__origin__, inside)
            kept = []
            for item in annotation.__metadata__:
                stays = self.keep(item)
                self.changed += stays is not item
                if stays is not None:
                    kept.append(stays)
            return Annotated[inner, *kept] if kept else inner
        args = typing.get_args(annotation)
        if origin is None or origin is Literal or not args:
            if self.leaf is not None:
                self.leaf(annotation)
            return annotation
        before = self.changed
        rebuilt = tuple(self(arg, inside) for arg in args)
        if origin in (typing.Union, types.UnionType):
            return typing.Union[rebuilt]
        if origin in _CONTAINERS:
            return origin[rebuilt]
        if self.changed > before:
            raise DtoRefusal(
                f"{self.where}: the column's type holds {self.left} inside "
                f"{_spelled(annotation)}, and {self.named} leaves one behind only "
                "inside a list, tuple, dict, union or type alias; declare the "
                f"item type without it, and {self.fix}"
            )
        return annotation

    def _alias(
        self,
        annotation: Any,
        alias: typing.TypeAliasType,
        args: tuple[Any, ...],
        inside: tuple[Any, ...],
    ) -> Any:
        # `inside` holds each alias with the arguments it was given while its
        # value is walked, so `Id[Id[int]]` walks `Id[int]` as a new node and
        # only a value that names itself again meets itself. Membership is
        # by equality, since an `Annotated` item need not be hashable.
        if annotation in inside:
            self.recursed.append(annotation)
            return annotation
        before = self.changed
        within = (*inside, annotation)
        params = alias.__type_params__
        if not _spells_out(alias, args):
            defaults = [param.__default__ for param in params if param.has_default()]
            for part in (alias.__value__, *args, *defaults):
                self(part, within)
            if self.changed > before:
                raise DtoRefusal(
                    f"{self.where}: the type alias {alias.__name__} holds "
                    f"{self.left}, which {self.named} leaves behind, and its value "
                    "is spelled out only when each parameter is a plain type "
                    "variable given its own argument; spell the type out on the "
                    f"field, as {alias.__name__}'s value with each argument in place"
                )
            return annotation
        walked = self(_expand(alias, args, self.where, self.named, ""), within)
        if annotation in self.recursed and self.changed > before:
            raise DtoRefusal(
                f"{self.where}: the type alias {alias.__name__} refers to itself "
                f"and holds {self.left}, which {self.named} leaves behind; "
                f"declare `type {alias.__name__}` without it, and {self.fix}"
            )
        return walked


_ADDRESS = re.compile(
    r"<(?:function|built-in function|method) ([^\s>]+) at 0x[0-9a-f]+>"
)
"""A function's `repr`, which carries its address in memory."""


def _spelled(annotation: Any) -> str:
    """A type as a person wrote it, for a refusal: the same text on every run.

    A function in an `Annotated` item is spelled by its qualified name, not
    by the `repr` that carries its address.
    """
    if typing.get_origin(annotation) is None and isinstance(annotation, type):
        return annotation.__name__
    return _ADDRESS.sub(r"\1", repr(annotation).replace("typing.", ""))


def _alias(annotation: Any) -> tuple[typing.TypeAliasType | None, tuple[Any, ...]]:
    """The `type` alias `annotation` names, and the arguments it gives it."""
    if isinstance(annotation, typing.TypeAliasType):
        return annotation, ()
    origin = typing.get_origin(annotation)
    if isinstance(origin, typing.TypeAliasType):
        return origin, typing.get_args(annotation)
    return None, ()


def _spells_out(alias: typing.TypeAliasType, args: tuple[Any, ...]) -> bool:
    """Whether each of the alias's parameters is a plain type variable given its own argument."""
    params = alias.__type_params__
    return len(args) == len(params) and all(
        isinstance(param, typing.TypeVar) for param in params
    )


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
    if not _spells_out(alias, args):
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
