"""How `Model.from_dto` and `Model.patch` read a Pydantic body: by the values it holds, never by a dump.

`held_values` is the one reader. Each field the body sets and its class
declares is read as the attribute the body holds; a key the class does not
declare never reaches the row. A value is handed to the model as held, a
nested model as the instance it is, unless the field's type holds one of
Pydantic's encoded types (`ENCODED`), whose held value its own validation
would refuse or decode a second time. Only then is the type walked beside
the value, and the held value written back in the input form its type takes.

Before the values are handed over, the body's own class validates them once
more, and every sent field must come back equal to what the body holds. A
value its own type would change on the way to the row (a validator that
does not return its own output unchanged, a type that decodes twice) is
refused, naming the fix, where it would otherwise be stored changed.
"""

from __future__ import annotations

import dataclasses
import types
import typing
from typing import TYPE_CHECKING, Annotated, Any, Literal

import pydantic_core
from pydantic import BaseModel, EncodedBytes, EncodedStr, Json, ValidationError
from pydantic.aliases import AliasChoices
from pydantic.fields import FieldInfo
from pydantic.types import _SecretBase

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
        Each field the body sets and its class declares, mapped to the
        value to hand to the model.

    Raises:
        TypeError: A set field's value cannot be written back as input, or
            does not validate back to itself; the message names the fix.
    """
    cls = type(body)
    fields = cls.model_fields
    values: dict[str, Any] = {}
    for name in sorted(body.model_fields_set):
        field = fields.get(name)
        if field is None:
            # A key the class does not declare (extra="allow") is not a field
            # the DTO lists, so it never reaches the row.
            continue
        held = getattr(body, name)
        checked = _checked_type(field)
        try:
            values[name] = _input(checked, held, False) if _encodes(checked) else held
        except _Unreadable as unreadable:
            raise TypeError(
                f"{by} cannot read {cls.__name__}.{name}: {unreadable.reason}. "
                f"{unreadable.fix}"
            ) from None
    if values:
        _refuse_changed(body, values, by, model)
    return values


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
    """Refuse a body that, validated again from `values`, is not the body.

    The body's class validates the values once more, as one input, the way
    it validated the client's; each sent field must come back as it is held,
    or the row would hold a value the client's body does not.
    """
    cls = type(body)
    fields = cls.model_fields
    named = cls.__name__
    try:
        keyed = {
            _input_key(cls, name, fields[name]): value for name, value in values.items()
        }
        again = cls.model_validate(keyed)
    except Exception as error:
        # Raised here, never by the model, where it would read as the client's
        # mistake: the client sent values the DTO took. A validator may raise
        # anything on a value it was not written for, so nothing escapes as a
        # crash naming no fix.
        if isinstance(error, ValidationError):
            said = error.errors(include_url=False)[0]["msg"]
        elif isinstance(error, _Unreadable):
            said = error.reason
        else:
            said = f"{type(error).__name__}: {error}"
        inside_json = any(
            _encodes(_checked_type(fields[name]), kinds=(Json,)) for name in values
        )
        raise TypeError(
            f"{by} cannot read {named}: {named} does not validate the values it "
            f"holds again ({said}). {_fixes(model)} If the body was built with "
            "model_construct, build it by validating its input instead."
            + (
                " A model inside Json[...] whose input is not its fields cannot be "
                "written back: declare the column with the model outside "
                "Json[...], which keeps it as the instance it is."
                if inside_json
                else ""
            )
        ) from error
    for name in values:
        held, got = getattr(body, name), getattr(again, name)
        if got is held:
            continue
        try:
            same = got == held
        except Exception:
            same = None
        if not isinstance(same, bool):
            shown = type(held).__name__
            raise TypeError(
                f"{by} cannot read {named}.{name}: it holds a {shown}, whose == "
                f"does not answer True or False, so {by} cannot check the value "
                f"reads back unchanged. Give {shown} an __eq__ that returns a bool."
            ) from None
        if same:
            continue
        if type(held).__eq__ is object.__eq__:
            shown = type(held).__name__
            raise TypeError(
                f"{by} cannot read {named}.{name}: it holds a {shown}, which "
                f"defines no __eq__, and its type reads it back as a new {shown}, "
                f"so {by} cannot check the value reads back unchanged. Give "
                f"{shown} an __eq__ that compares its values."
            )
        raise TypeError(
            f"{by} cannot read {named}.{name}: it holds {held!r}, and its own type "
            f"reads that back as {got!r}, so the row would hold a value the body "
            f"does not. {_fixes(model)}"
        )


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


def _encodes(
    annotation: Any, seen: tuple[Any, ...] = (), kinds: tuple[type, ...] = ENCODED
) -> bool:
    """Whether a held value of this type has a value of one of `kinds` in it, outside any model.

    A nested model or dataclass is handed over as the instance it is, which
    its validation takes without reading its fields again, so the walk stops
    there.
    """
    if annotation is Json:
        return Json in kinds
    origin = typing.get_origin(annotation)
    alias = origin if isinstance(origin, typing.TypeAliasType) else annotation
    if isinstance(alias, typing.TypeAliasType):
        if any(annotation == met for met in seen):
            return False
        within = (*seen, annotation)
        try:
            return _encodes(_unaliased(annotation), within, kinds)
        except _Unreadable:
            # Not spelled out: look everywhere an encoded type could sit, and
            # let the walk refuse it if one does.
            defaults = [p.__default__ for p in alias.__type_params__ if p.has_default()]
            parts = (alias.__value__, *typing.get_args(annotation), *defaults)
            return any(_encodes(part, within, kinds) for part in parts)
    if origin is Annotated:
        return any(
            isinstance(item, kinds) for item in annotation.__metadata__
        ) or _encodes(annotation.__origin__, seen, kinds)
    if origin is Literal:
        return False
    if typing.is_typeddict(annotation) or _is_named_tuple(annotation):
        if annotation in seen:
            return False
        return any(
            _encodes(hint, (*seen, annotation), kinds)
            for hint in _hints(annotation).values()
        )
    return any(_encodes(arg, seen, kinds) for arg in typing.get_args(annotation))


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
                    f"it holds {value!r} where its type decodes {wanted.__name__}",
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
        f"it holds {value!r}, which {len(fits)} members of {shown} could have made, "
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
    if isinstance(value, _SecretBase):
        return _plain(value.get_secret_value())
    return value


def _input_key(cls: type[BaseModel], name: str, field: FieldInfo) -> str:
    """The key `cls`'s validation reads the field from."""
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
