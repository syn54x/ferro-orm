"""How `Model.from_dto` and `Model.patch` read a Pydantic body: by the values it holds, never by a dump.

`held_values` is the one reader. Each field the body sets is read as the
attribute the body holds; a set key its DTO does not list (an extra, or a
field a subclass of a generated DTO adds) is refused, naming the fix. A value is handed to the model as held, a
nested model as the instance it is, unless the field's type holds one of
Pydantic's encoded types (`ENCODED`), whose held value its own validation
would refuse or decode a second time. Only then is the type walked beside
the value, and the held value written back in the input form its type takes.

Before the values are handed over, the body's own class validates a copy of
them once more, and every sent field must come back equal to what the body
holds, compared with the held value as it was. A value its own type would
change on the way to the row (a validator that does not return its own
output unchanged, one that changes its input in place, a type that decodes
twice) is refused, naming the fix, where it would otherwise be stored
changed. A refusal names the field and its type, never the value.
"""

from __future__ import annotations

import collections
import collections.abc
import copy
import dataclasses
import datetime
import enum
import types
import typing
import weakref
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import PurePath
from typing import TYPE_CHECKING, Annotated, Any, Literal

import pydantic_core
from pydantic import BaseModel, EncodedBytes, EncodedStr, Json, ValidationError
from pydantic.aliases import AliasChoices
from pydantic.fields import FieldInfo
from uuid import UUID

from ._bind_payload import unwrap_secret

if TYPE_CHECKING:
    from .models import Model

ENCODED = (Json, EncodedBytes, EncodedStr)
"""Pydantic's types whose held value is not the input they take. The closed list.

`Json[...]` and bare `Json` hold the parsed value and take JSON text.
`EncodedBytes` and `EncodedStr` (so `Base64Bytes`, `Base64Str`,
`Base64UrlBytes`, `Base64UrlStr`, and any encoder written to
`EncoderProtocol`) hold the decoded value and take the encoded one.
`tests/test_body_closed_list.py` classifies every public name of
`pydantic.types` and `pydantic.networks`, and fails for one it has not seen.
"""

_UNIONS = (typing.Union, types.UnionType)
_WRAPPERS = (typing.Required, typing.NotRequired, typing.ReadOnly)
_WALKED = (
    "Annotated, a union, list, set, frozenset, tuple, dict, a TypedDict, a "
    "NamedTuple or a type alias"
)


class _Unreadable(Exception):
    """A held value the reader cannot write back as input: why, and the fix."""

    def __init__(self, reason: str, fix: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fix = fix


def held_values(body: BaseModel, by: str, model: type[Model]) -> dict[str, Any]:
    """Return the fields `body` sets, by field name, each in the form the column's type takes as input.

    Args:
        body: The Pydantic object a caller passes to `from_dto` or `patch`.
        by: The call, as a refusal names it, such as `"patch()"`.
        model: The model the row belongs to, which a refusal names.

    Returns:
        Each field the body sets, mapped to the value to hand to the model.

    Raises:
        TypeError: A set field is one the body's DTO does not list, or its
            value cannot be written back as input, or does not validate
            back to itself; the message names the field, its type and the
            fix, and never the value.
    """
    try:
        return _held_values(body, by, model)
    except RecursionError:
        # A value that contains itself has no end for the walk or the check.
        raise TypeError(
            f"{by} cannot read {type(body).__name__}: a value it holds contains "
            f"itself, so {by} cannot check that it reads back unchanged. Hold "
            "a value that does not contain itself, such as a copy without the "
            "loop."
        ) from None


def _held_values(body: BaseModel, by: str, model: type[Model]) -> dict[str, Any]:
    cls = type(body)
    fields = cls.model_fields
    named = cls.__name__
    listed = _listed(cls)
    values: dict[str, Any] = {}
    for name in sorted(body.model_fields_set):
        if name not in listed:
            raise TypeError(_unlisted(cls, name, listed, model, by))
        field = fields[name]
        held = getattr(body, name)
        if name in _iterating(cls) and _holds_iterator(held):
            raise TypeError(
                f"{by} cannot read {named}.{name}: it holds an iterator, which can "
                f"be read once, so {by} cannot both check it and hand it to "
                f"{model.__name__}. Declare the column as a list, as list[int] in "
                "place of Iterable[int]."
            )
        checked = _checked_type(field)
        try:
            values[name] = (
                _input(checked, held, False) if name in _encoding(cls) else held
            )
        except _Unreadable as unreadable:
            raise TypeError(
                f"{by} cannot read {named}.{name}: {unreadable.reason}. "
                f"{unreadable.fix}"
            ) from None
    if values:
        _refuse_changed(body, values, by, model)
    return values


def _listed(cls: type[BaseModel]) -> dict[str, FieldInfo]:
    """The fields a body of class `cls` may send: those of the DTO class `ferro dto sync` wrote, or of `cls` itself.

    A subclass of a generated DTO inherits its `__ferro_dto__`; the fields it
    adds are not ones the model's declaration lists.
    """
    owner = next((c for c in cls.__mro__ if "__ferro_dto__" in c.__dict__), cls)
    return owner.model_fields


def _unlisted(
    cls: type[BaseModel],
    name: str,
    listed: dict[str, FieldInfo],
    model: type[Model],
    by: str,
) -> str:
    """The refusal of a set field `name` that the body's DTO does not list, naming the fix."""
    sends = ", ".join(listed) or "no field"
    where = f"{by} cannot read {cls.__name__}.{name}"
    if name not in cls.model_fields:
        return (
            f"{where}: {cls.__name__} does not declare {name}, a key it took as "
            f"an extra, so the body sends a field its class does not list. Send "
            f"only the fields {cls.__name__} lists: {sends}."
        )
    owner = next(c for c in cls.__mro__ if "__ferro_dto__" in c.__dict__)
    if name in model.model_fields:
        fix = (
            f"List {name} in {model.__name__}'s declaration of {owner.__name__} "
            f"and run ferro dto sync, or drop {name} from {cls.__name__}"
        )
    else:
        fix = f"{model.__name__} has no column {name}: drop it from {cls.__name__}"
    return (
        f"{where}: {cls.__name__} adds {name} to {owner.__name__}, the DTO "
        f"ferro dto sync writes, which lists {sends}. {fix}."
    )


_INSTANCE_TYPES = frozenset({"model_type", "dataclass_type"})
"""Pydantic's error types for a value that is not an instance of the model or dataclass class a field takes."""


def refuse_foreign_instance(
    error: ValidationError,
    body: BaseModel,
    values: dict[str, Any],
    model: type[Model],
    by: str,
) -> None:
    """Raise the reader's refusal when `model` refused an instance the body held, of a class it does not take there.

    The body hands a nested model or dataclass over as the instance it is,
    and Pydantic takes an instance only of the class a field declares, so the
    model would refuse it with an error that reads as the client's mistake.
    The refusal is raised only when every entry of `error` is such an
    instance: a `model_type` or `dataclass_type` entry whose `input` is the
    very object the body held. A union reports that entry for each member the
    instance is not, so one entry alone does not say no member took it; a
    member that took its class and refused it for another reason leaves an
    entry of another type, and the model's error then stands, whole. So a
    foreign instance that arrives beside another error shows the model's
    error first, and this refusal once that error is gone. A foreign nested
    instance in a union that also has a non-class member (`Shade | int`,
    `Shade | list[int]`) gets the model's own `ValidationError`, because
    Pydantic reports that member's entry too and the reader translates only
    when every entry is a foreign-instance entry.

    Args:
        error: What the model raised validating `values`.
        body: The Pydantic object the values were read from.
        values: The values handed to the model, as `held_values` returned them.
        model: The model that refused them.
        by: The call, as a refusal names it.

    Raises:
        TypeError: Every entry of `error` is such an instance; the message
            names the field, where in it, the class and the two fixes, never
            the value.
    """
    held = {id(item) for item in _instances(values.values())}
    entries = error.errors(include_url=False)
    if all(
        entry["type"] in _INSTANCE_TYPES and id(entry["input"]) in held
        for entry in entries
    ):
        entry = entries[0]
        loc = entry["loc"]
        name = _field_named(model, loc[0]) if loc else ""
        where = ".".join(str(part) for part in loc)
        named = type(body).__name__
        raise TypeError(
            f"{by} cannot read {named}.{name}: it holds a "
            f"{type(entry['input']).__name__} at {where}, a class "
            f"{model.__name__}.{name}'s type does not take there, and the reader "
            "hands a nested value over as the instance it is. Declare "
            f"{named}.{name} with the class {model.__name__}.{name} declares, or "
            f"pass {by.removesuffix('()')} a mapping."
        ) from None


def _instances(values: Any) -> Iterator[Any]:
    """Each model or dataclass instance in `values`, at any depth, the instances themselves included."""
    for value in values:
        if isinstance(value, BaseModel):
            yield value
            yield from _instances(value.__dict__.values())
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            yield value
            yield from _instances(
                getattr(value, f.name) for f in dataclasses.fields(value)
            )
        elif isinstance(value, dict):
            yield from _instances(value.values())
        elif isinstance(value, (list, tuple, set, frozenset, collections.deque)):
            yield from _instances(value)


def _field_named(model: type[BaseModel], key: Any) -> str:
    """The field of `model` an error's first location names, by name or by the alias validation reads."""
    if key in model.model_fields:
        return key
    for name, field in model.model_fields.items():
        if key in (field.alias, field.validation_alias):
            return name
    return str(key)


_ITERATING: weakref.WeakKeyDictionary[type, frozenset[str]] = (
    weakref.WeakKeyDictionary()
)
"""Per body class, the fields whose type could hold an iterator, decided once."""

_ITERABLES = (
    collections.abc.Iterable,
    collections.abc.Iterator,
    collections.abc.Generator,
)

_ENCODING: weakref.WeakKeyDictionary[type, frozenset[str]] = weakref.WeakKeyDictionary()
"""Per body class, the fields whose type holds an encoded type, decided once."""


def _encoding(cls: type[BaseModel]) -> frozenset[str]:
    """The fields of `cls` whose checked type holds one of `ENCODED`, so whose value is written back."""
    found = _ENCODING.get(cls)
    if found is None:
        found = frozenset(
            name
            for name, field in cls.model_fields.items()
            if _encodes(_checked_type(field))
        )
        _ENCODING[cls] = found
    return found


def _iterating(cls: type[BaseModel]) -> frozenset[str]:
    """The fields of `cls` whose checked type could hold an iterator, so whose value is scanned for one."""
    found = _ITERATING.get(cls)
    if found is None:
        found = frozenset(
            name
            for name, field in cls.model_fields.items()
            if _may_iterate(_checked_type(field))
        )
        _ITERATING[cls] = found
    return found


def _may_iterate(annotation: Any) -> bool:
    """Whether a value of this type could hold an iterator: an `Iterable`, an `Any`, or a type the walk cannot read."""
    for part in _types_within(annotation, prune=lambda part: False):
        if (
            part is _UNREADABLE
            or part in (Any, object)
            or isinstance(part, typing.TypeVar)
            or (typing.get_origin(part) or part) in _ITERABLES
        ):
            return True
    return False


_UNREADABLE = object()
"""What `_components` gives for a type it cannot read, which every walk treats as the widest case."""


def _is_instance_class(part: Any) -> bool:
    """Whether `part` is a model or dataclass class, whose value is handed over as the instance it is."""
    return isinstance(part, type) and (
        issubclass(part, BaseModel) or dataclasses.is_dataclass(part)
    )


def _components(annotation: Any) -> tuple[Any, ...]:
    """The types directly inside `annotation`: the one place that says which types sit inside which.

    `Annotated`'s base, a generic's arguments (a union's members among
    them), an alias's value, and the fields of a dataclass, TypedDict,
    NamedTuple or model. A container with no arguments holds `Any`.
    """
    try:
        from .dto import _alias

        alias, args = _alias(annotation)
        if alias is not None:
            try:
                return (_unaliased(annotation),)
            except _Unreadable:
                # Not spelled out: everything an argument could stand for.
                defaults = [
                    p.__default__ for p in alias.__type_params__ if p.has_default()
                ]
                return (alias.__value__, *args, *defaults)
        origin = typing.get_origin(annotation)
        if origin is Annotated:
            return (annotation.__origin__,)
        if origin is Literal:
            return ()
        if origin is not None:
            args = tuple(
                arg for arg in typing.get_args(annotation) if arg is not Ellipsis
            )
            return args or (Any,)
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            return tuple(
                _checked_type(field) for field in annotation.model_fields.values()
            )
        if (
            typing.is_typeddict(annotation)
            or _is_named_tuple(annotation)
            or dataclasses.is_dataclass(annotation)
        ):
            return tuple(_hints(annotation).values())
        if (
            isinstance(annotation, type)
            and issubclass(annotation, collections.abc.Collection)
            and not issubclass(annotation, (str, bytes, bytearray))
        ):
            return (Any,)
        return ()
    except Exception:
        return (_UNREADABLE,)


def _types_within(annotation: Any, prune: Callable[[Any], bool]) -> Iterator[Any]:
    """Each type inside `annotation`, itself first, depth first, through `_components`.

    Below a type `prune` accepts, nothing is walked. Each class and alias is
    walked once, remembered as the object itself, so a type that refers to
    itself ends.
    """
    met: list[Any] = []
    pending = [annotation]
    while pending:
        part = pending.pop()
        named = isinstance(part, (type, typing.TypeAliasType)) or isinstance(
            typing.get_origin(part), typing.TypeAliasType
        )
        if named:
            if any(part is old or part == old for old in met):
                continue
            met.append(part)
        yield part
        if part is not _UNREADABLE and not prune(part):
            pending.extend(reversed(_components(part)))


def _holds_iterator(value: Any) -> bool:
    """Whether `value` is, or holds anywhere inside it, an iterator, which checking it would use up."""
    if isinstance(value, Iterator):
        return True
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_holds_iterator(item) for item in value)
    if isinstance(value, dict):
        return any(_holds_iterator(item) for item in value.values())
    if isinstance(value, BaseModel):
        return any(_holds_iterator(item) for item in value.__dict__.values())
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return any(
            _holds_iterator(getattr(value, field.name))
            for field in dataclasses.fields(value)
        )
    return False


def model_input(model: type[Model], values: dict[str, Any], by: str) -> dict[str, Any]:
    """Return `values` keyed as `model`'s own validation reads each column.

    Args:
        model: The model the row is built as.
        values: Each column's value, by field name, as `held_values` returns them.
        by: The call, as a refusal names it.

    Returns:
        The keywords to build `model` with.

    Raises:
        TypeError: A column is read from a path, which no keyword spells;
            the message names the fix.
    """
    fields = model.model_fields
    keyed: dict[str, Any] = {}
    for name, value in values.items():
        try:
            keyed[_input_key(model, name, fields[name])] = value
        except _Unreadable:
            raise TypeError(
                f"{by} cannot build {model.__name__}: it reads {name} from a path, "
                "which no keyword spells. Read "
                f"{model.__name__}.{name} from a single key, as "
                "validation_alias='<key>', or set validate_by_name=True in "
                f"{model.__name__}'s model_config."
            ) from None
    return keyed


_ATOMS = (
    type(None),
    bool,
    int,
    float,
    complex,
    str,
    bytes,
    Decimal,
    datetime.date,
    datetime.time,
    datetime.timedelta,
    UUID,
    enum.Enum,
    PurePath,
)
"""Values no validator can change in place, so the check validates them as they are, with no copy."""


def _fixes(model: type[Model]) -> str:
    """The two fixes for a value that does not validate back to itself."""
    return (
        "Make the validator in the column's type return its own output "
        "unchanged, or move the rule to a @field_validator on "
        f"{model.__name__}, which runs once, on the model."
    )


def _refuse_changed(
    body: BaseModel, values: dict[str, Any], by: str, model: type[Model]
) -> None:
    """Refuse a body whose values, validated again by its own class, do not come back as held.

    The check validates a copy of each value, never the value the body
    holds, so a validator that changes its input in place cannot change the
    caller's body or hide its change; each result is compared with the held
    value as it is. A value whose `__deepcopy__` returns itself is taken at
    its word as unchangeable, so it is checked as held, uncopied.
    """
    cls = type(body)
    fields = cls.model_fields
    named = cls.__name__
    copies: dict[str, Any] = {}
    for name, value in values.items():
        try:
            copies[name] = value if isinstance(value, _ATOMS) else copy.deepcopy(value)
        except Exception:
            shown = type(value).__name__
            raise TypeError(
                f"{by} cannot read {named}.{name}: it holds a {shown} that "
                f"copy.deepcopy cannot copy, so {by} cannot check that the value "
                "reads back unchanged without risking the body's own value. Make "
                f"{shown} copyable (define __deepcopy__), or declare the column "
                "with a type that is."
            ) from None
    try:
        # Keyed by field name, so a field read from a path needs no key spelled.
        again = cls.model_validate(copies, by_name=True)
    except Exception as error:
        # Raised here, never by the model, where it would read as the client's
        # mistake: the client sent values the DTO took. A validator may raise
        # anything on a value it was not written for, so nothing escapes as a
        # crash naming no fix; the value itself is never printed.
        where, said = named, type(error).__name__
        if isinstance(error, ValidationError):
            first = error.errors(include_url=False)[0]
            said = first["type"]
            if first["loc"] and first["loc"][0] in fields:
                where = f"{named}.{first['loc'][0]}"
        inside_json = any(
            _encodes(_checked_type(fields[name]), kinds=(Json,)) for name in values
        )
        raise TypeError(
            f"{by} cannot read {where}: its own type refuses the value it holds "
            f"when it validates it again ({said}). {_fixes(model)} If the body "
            "was built with model_construct, build it by validating its input "
            "instead."
            + (
                " A model inside Json[...] whose input is not its fields cannot be "
                "written back: declare the column with the model outside "
                "Json[...], which keeps it as the instance it is."
                if inside_json
                else ""
            )
            # Not chained: a ValidationError's text carries the input value.
        ) from None
    for name in values:
        held, got = getattr(body, name), getattr(again, name)
        try:
            # Only a plain True passes here; NaN, a non-bool answer or a
            # raising == go to the walk, which decides and names the reason.
            if (held == got) is True:
                continue
        except Exception:
            pass
        found = _difference(held, got)
        if found is None:
            continue
        kind, shown = found
        if kind == "no_eq":
            raise TypeError(
                f"{by} cannot read {named}.{name}: it holds a {shown}, which "
                f"defines no __eq__, so {by} cannot check that the value reads "
                f"back unchanged. Give {shown} an __eq__ that compares its values, "
                f"or declare the column with a subclass of {shown} that defines one."
            )
        if kind == "new_object":
            raise TypeError(
                f"{by} cannot read {named}.{name}: it holds a {shown}, which "
                "defines no __eq__, and its own type hands back a different "
                f"{shown} when it validates it again, so {by} cannot check that "
                f"the value reads back unchanged. Make the validator in the "
                f"column's type return the {shown} it is given, or move the rule "
                f"to a @field_validator on {model.__name__}, which runs once, on "
                "the model."
            )
        if kind == "bad_eq":
            raise TypeError(
                f"{by} cannot read {named}.{name}: it holds a {shown}, whose == "
                f"does not answer True or False, so {by} cannot check that the "
                f"value reads back unchanged. Give {shown} an __eq__ that returns "
                "a bool."
            )
        raise TypeError(
            f"{by} cannot read {named}.{name}: the {type(getattr(body, name)).__name__} "
            "it holds comes back changed when its own type validates it again, so "
            f"the row would hold a value the body does not. {_fixes(model)}"
        )


def _difference(held: Any, got: Any) -> tuple[str, str] | None:
    """How `got` differs from `held`: None for the same value, else why, with the class that decides it.

    A model, a list, a tuple and a dict are compared item by item; a leaf
    with its own `==`, which must answer True or False. A float or Decimal
    NaN is the same value as a NaN of its type, at any depth. A value whose
    class defines no `__eq__` is compared by identity only when
    `copy.deepcopy` hands back the value itself, as for a `ZoneInfo`.
    """
    if type(held) is type(got):
        if isinstance(held, (list, tuple)):
            if len(held) != len(got):
                return ("changed", type(held).__name__)
            for left, right in zip(held, got):
                if (found := _difference(left, right)) is not None:
                    return found
            return None
        if isinstance(held, dict):
            if held.keys() != got.keys():
                return ("changed", "dict")
            for key in held:
                if (found := _difference(held[key], got[key])) is not None:
                    return found
            return None
        if isinstance(held, BaseModel):
            return _difference(held.__dict__, got.__dict__) or _difference(
                held.__pydantic_extra__ or {}, got.__pydantic_extra__ or {}
            )
    shown = type(held).__name__
    # An enum member is its own value, so identity is its equality.
    if not isinstance(held, _ATOMS) and type(held).__eq__ is object.__eq__:
        # The check validated a copy; only a type that copies a value as
        # itself handed the validator this very object, unchangeable.
        if copy.deepcopy(held) is not held:
            return ("no_eq", shown)
        return None if got is held else ("new_object", shown)
    try:
        same = held == got
    except Exception:
        if isinstance(held, Decimal) and isinstance(got, Decimal):
            # A signalling NaN refuses ==; compare_total orders every Decimal.
            return None if held.compare_total(got) == 0 else ("changed", shown)
        return ("bad_eq", shown)
    if not isinstance(same, bool):
        return ("bad_eq", shown)
    if not same and type(held) is type(got) and isinstance(held, (float, Decimal)):
        same = held != held and got != got  # a NaN is its own value
    return None if same else ("changed", shown)


def _checked_type(field: FieldInfo) -> Any:
    """The type the body's field validated its value with.

    A generated DTO's field takes it from the model, through the marker in
    its metadata; any other body's field is its own annotation.
    """
    from .dto import _Runtime

    for item in field.metadata:
        if isinstance(item, _Runtime):
            return item.runtime
    if field.metadata:
        return Annotated[field.annotation, *field.metadata]
    return field.annotation


def _unaliased(annotation: Any) -> Any:
    """`annotation`, a `type` alias replaced by its value, each parameter by its argument or default.

    The result is walked and never printed, so a parameter left to its
    default is filled in here.
    """
    from .dto import _alias

    alias, args = _alias(annotation)
    while alias is not None:
        params = alias.__type_params__
        given = dict(zip(params, args))
        for param in params[len(args) :]:
            if isinstance(param, typing.TypeVar) and param.has_default():
                given[param] = param.__default__
        if len(given) != len(params) or not all(
            isinstance(param, typing.TypeVar) for param in params
        ):
            raise _Unreadable(
                f"its type holds an encoded type inside the type alias "
                f"{alias.__name__}, whose value cannot be spelled out with its "
                "arguments",
                f"Spell the type out on the column, as {alias.__name__}'s value "
                "with each argument in place.",
            )
        annotation = alias.__value__
        if isinstance(annotation, typing.TypeVar):
            annotation = given[annotation]
        elif needed := getattr(annotation, "__parameters__", ()):
            annotation = annotation[tuple(given[param] for param in needed)]
        alias, args = _alias(annotation)
    return annotation


def _hints(cls: Any) -> dict[str, Any]:
    return typing.get_type_hints(cls, include_extras=True)


def _is_named_tuple(cls: Any) -> bool:
    return isinstance(cls, type) and issubclass(cls, tuple) and hasattr(cls, "_fields")


def _encodes(annotation: Any, kinds: tuple[type, ...] = ENCODED) -> bool:
    """Whether a held value of this type has a value of one of `kinds` in it, outside any model.

    A nested model or dataclass is handed over as the instance it is, which
    its validation takes without reading its fields again, so the walk stops
    there.
    """
    for part in _types_within(annotation, prune=_is_instance_class):
        if part is Json:
            if Json in kinds:
                return True
        elif typing.get_origin(part) is Annotated and any(
            isinstance(item, kinds) for item in part.__metadata__
        ):
            return True
    return False


def _admits(annotation: Any, value: Any) -> bool:
    """Whether `value` could be what a field of this type holds, by its outermost class."""
    annotation = _unaliased(annotation)
    if annotation is Any or annotation is Json:
        return True
    if annotation is None or annotation is type(None):
        return value is None
    origin = typing.get_origin(annotation)
    if origin is Annotated:
        return _admits(annotation.__origin__, value)
    if origin in _UNIONS:
        return any(_admits(arg, value) for arg in typing.get_args(annotation))
    if origin is Literal:
        return value in typing.get_args(annotation)
    cls = origin or annotation
    if typing.is_typeddict(cls):
        cls = dict
    return isinstance(value, cls) if isinstance(cls, type) else True


def _input(annotation: Any, value: Any, spell: bool) -> Any:
    """`value`, as a field of type `annotation` holds it, in the form the type's validation takes.

    With `spell`, the result is also plain data `pydantic_core.to_json` can
    write, for the inside of a `Json[...]`: a nested model is spelled as a
    dict of what it holds, under the key its validation reads each field
    from, since JSON text has no place for an instance.
    """
    annotation = _unaliased(annotation)
    if annotation is Json:
        annotation = Json[Any]
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin in _WRAPPERS:
        return _input(args[0], value, spell)
    if origin is Annotated:
        items = annotation.__metadata__
        # The last item validated last, so it is written back first.
        for at in range(len(items) - 1, -1, -1):
            item = items[at]
            if not isinstance(item, ENCODED):
                continue
            rest = Annotated[annotation.__origin__, *items[:at]] if at else args[0]
            if isinstance(item, Json):
                return _json_text(_input(rest, value, True))
            wanted = bytes if isinstance(item, EncodedBytes) else str
            if not isinstance(value, wanted):
                raise _Unreadable(
                    f"it holds a {type(value).__name__} where its type decodes "
                    f"{wanted.__name__}",
                    "Build the body by validating its input, not with "
                    "model_construct or an assignment of another type.",
                )
            encode = item.encode if isinstance(item, EncodedBytes) else item.encode_str
            return _input(rest, encode(value), spell)
        return _input(annotation.__origin__, value, spell)
    if origin in _UNIONS:
        return _input(_member(annotation, args, value), value, spell)
    if origin in (list, set, frozenset) and isinstance(value, (list, set, frozenset)):
        written = [_input(args[0], item, spell) for item in value]
        return written if spell or origin is list else origin(written)
    if origin is tuple and isinstance(value, tuple):
        each = (
            [args[0]] * len(value)
            if len(args) == 2 and args[1] is Ellipsis
            else list(args)
        )
        if len(each) == len(value):
            written = [_input(t, item, spell) for t, item in zip(each, value)]
            return written if spell else tuple(written)
    if origin is dict and isinstance(value, dict):
        return {
            _input(args[0], key, spell): _input(args[1], item, spell)
            for key, item in value.items()
        }
    if typing.is_typeddict(annotation) and isinstance(value, dict):
        hints = _hints(annotation)
        return {
            key: _input(hints.get(key, Any), item, spell) for key, item in value.items()
        }
    if _is_named_tuple(annotation) and isinstance(value, annotation):
        hints = _hints(annotation)
        return {
            key: _input(hints.get(key, Any), getattr(value, key), spell)
            for key in annotation._fields
        }
    if _encodes(annotation):
        shown = repr(annotation).replace("typing.", "")
        raise _Unreadable(
            f"its type holds an encoded type (Json, or EncodedBytes and "
            f"EncodedStr such as Base64Bytes) inside {shown}, and the reader "
            f"writes such a value back only through {_WALKED}",
            "Declare the column with one of those around the encoded type, as "
            "list[Base64Bytes] in place of Sequence[Base64Bytes].",
        )
    return _plain(value) if spell else value


def _member(annotation: Any, members: tuple[Any, ...], value: Any) -> Any:
    """The union member whose validation made `value`, or `Any` when no member needs writing back."""
    if value is None and type(None) in members:
        return type(None)
    fits = [member for member in members if _admits(member, value)]
    if len(fits) == 1:
        return fits[0]
    if not any(_encodes(member) for member in fits or members):
        # Nothing here needs writing back, whichever member made the value.
        return Any
    shown = repr(annotation).replace("typing.", "")
    raise _Unreadable(
        f"it holds a {type(value).__name__}, which {len(fits)} members of {shown} "
        "could have made, "
        "and one of them is an encoded type, so the input that made it cannot "
        "be told",
        "Declare the union so that no two of its members hold the same class of "
        "value, as Base64Bytes | int in place of Base64Bytes | bytes.",
    )


def _plain(value: Any) -> Any:
    """`value` as data `to_json` writes the way validation reads it back: models spelled out, secrets unmasked."""
    if isinstance(value, BaseModel):
        cls = type(value)
        spelled = {
            _input_key(cls, name, field): _input(
                _checked_type(field), value.__dict__[name], True
            )
            for name, field in cls.model_fields.items()
            if name in value.__dict__
        }
        return spelled | _plain(value.__pydantic_extra__ or {})
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        hints = _hints(type(value))
        return {
            f.name: _input(hints.get(f.name, Any), getattr(value, f.name), True)
            for f in dataclasses.fields(value)
        }
    if isinstance(value, dict):
        return {_plain(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    unwrapped = unwrap_secret(value)
    return value if unwrapped is value else _plain(unwrapped)


def _input_key(cls: type[BaseModel], name: str, field: FieldInfo) -> str:
    """The key `cls`'s validation reads the field from, for a model inside `Json[...]`."""
    config = cls.model_config
    alias = (
        field.validation_alias if field.validation_alias is not None else field.alias
    )
    if (
        alias is None
        or config.get("validate_by_name")
        or config.get("populate_by_name")
    ):
        return name
    if isinstance(alias, AliasChoices):
        alias = next((c for c in alias.choices if isinstance(c, str)), alias)
    if isinstance(alias, str):
        return alias
    raise _Unreadable(
        f"it holds a {cls.__name__} whose {name} is read from {alias!r}, a path "
        "no single key spells",
        f"Read {cls.__name__}.{name} from a single key, or hold the model outside "
        "Json[...], which keeps it as the instance it is.",
    )


def _json_text(plain: Any) -> str:
    try:
        return pydantic_core.to_json(plain).decode()
    except pydantic_core.PydanticSerializationError as error:
        raise _Unreadable(
            f"it holds a value inside Json[...] that cannot be written as JSON "
            f"text ({error})",
            "Keep the value inside Json[...] to data JSON can write, or hold it "
            "outside Json[...].",
        ) from None
