"""Marshal row values for the typed codec bind path (#162).

Produces a per-column value map where ``bytes``/``bytearray`` are preserved
verbatim (so non-UTF-8 binary survives) and every other value is canonicalized
exactly as pydantic's JSON mode produces it. This replaces the ``model_dump_json``
/ ``to_json`` string envelope in ``Model.save`` / ``bulk_create`` / ``Query.update``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Iterable, Iterator
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping

from pydantic import BaseModel, SecretBytes, SecretStr, TypeAdapter, ValidationError
from pydantic_core import PydanticSerializationError, to_json

from ._stored_json import stored_fields, stored_json
from .columns import retired_clause
from .exceptions import DataError

# Dumps any value the way pydantic's inference does, keeping datetime objects.
_INFERRED: TypeAdapter[Any] = TypeAdapter(Any)

_SAVE_COLUMN_CONTAINERS = (set, frozenset, list, tuple)
_SAVE_COLUMN_USAGE = {
    "only": 'Use only={"messages"}.',
    "exclude": 'Use exclude={"turns"}.',
}


def unwrap_secret(value: Any) -> Any:
    """Return the value a `SecretStr` / `SecretBytes` hides, or `value` as is.

    The one place every write path (``save``, ``bulk_create``, ``update`` and
    query literals) turns a secret into what the database stores: a secret
    type only protects display, so the column holds the real value. An
    unwrapped ``SecretBytes`` is ``bytes`` and takes the bytes path.
    """
    if isinstance(value, (SecretStr, SecretBytes)):
        return value.get_secret_value()
    return value


def secret_values_in(values: Iterable[object]) -> tuple[object, ...]:
    """Return what each `SecretStr` / `SecretBytes` among `values` hides.

    The one collector of an operation's secret values: a query's compile, a
    write and a raw statement each call it once. The statement log and a
    rendered statement mask a bound parameter equal to any of these.

    Args:
        values: The values about to be bound. A list, tuple or set among them
            is searched too, so a secret inside an `IN` list is found.

    Returns:
        The unwrapped value of every secret in `values`, in order; empty when
        there is none.
    """
    found: list[object] = []
    pending = list(values)
    pending.reverse()
    while pending:
        value = pending.pop()
        if isinstance(value, (SecretStr, SecretBytes)):
            found.append(unwrap_secret(value))
        elif isinstance(value, (list, tuple, set, frozenset)):
            pending.extend(reversed(list(value)))
    return tuple(found)


class DeferredSecretValues:
    """The secret values among some bound values, collected on first read.

    A write or a raw statement hands this to the engine, which reads it only
    when the statement log is on: the engine's one read of the log's switch
    decides whether anything is collected. Every read after the first sees
    the same tuple, so one collector can serve every statement an operation
    sends.
    """

    __slots__ = ("_found", "_values")

    def __init__(self, values: Iterable[object]) -> None:
        self._values: Iterable[object] | None = values
        self._found: tuple[object, ...] | None = None

    def __iter__(self) -> Iterator[object]:
        if self._found is None:
            self._found = secret_values_in(self._values or ())
            self._values = None
        return iter(self._found)


def deferred_secret_values(values: Iterable[object]) -> DeferredSecretValues:
    """Return a collector of the secret values in `values`, read any number of times.

    Args:
        values: The values about to be bound, read once, on the first
            iteration of the collector.

    Returns:
        The collector; iterating it yields the unwrapped value of every
        secret in `values`, in order, the same on every read.
    """
    return DeferredSecretValues(values)


def field_values(instances: Iterable[Any]) -> Iterator[object]:
    """Yield every field value of each model instance, in field order.

    Args:
        instances: The model instances about to be saved.

    Yields:
        Each instance's field values, as the instance holds them.
    """
    for instance in instances:
        for name in type(instance).model_fields:
            yield getattr(instance, name, None)


def _raw_bound_fields(instance: Any) -> dict[str, Any]:
    """Fields that bind raw rather than through the JSON dump, with that value.

    Value-driven, so ``bytes``, ``bytes | None`` and ``Any``-typed bytes are
    caught (as ``bytes``), and so is every secret (as its unwrapped value): a
    JSON dump would write its mask, and a field serializer whatever it returns.
    An encoded field (``Base64Bytes``) is left to the dump: its column stores
    the text its encoder writes, never the bytes it holds.
    """
    raw: dict[str, Any] = {}
    converters = getattr(type(instance), "_hydration_converters", {})
    for name in type(instance).model_fields:
        if converters.get(name, ("",))[0] == "encoded":
            continue
        value = getattr(instance, name, None)
        unwrapped = unwrap_secret(value)
        if isinstance(unwrapped, (bytes, bytearray)):
            raw[name] = bytes(unwrapped)
        elif unwrapped is not value:
            raw[name] = unwrapped
    return raw


def refuse_offset_seconds(value: Any, *, where: str = "") -> None:
    """Refuse a `datetime` or `time` whose UTC offset is not whole minutes.

    The stored text spells an offset to the minute, so such a value would be
    stored up to a minute off. The value is searched as pydantic dumps it,
    which turns models and dataclasses into dicts and keeps every `datetime`
    and `time`, so whatever a JSON column would store is checked: every key
    and value of a mapping and every item of any other collection. A
    container reached twice is searched once; one that holds itself cannot be
    stored as JSON and is refused.

    Args:
        value: The value about to be written or bound.
        where: A prefix naming the field, such as `"Message.pinned_at: "`.

    Raises:
        ValueError: The value, or one it holds, has such an offset, or the
            value refers to itself.
    """
    pending: list[tuple[Any, bool]] = [(_INFERRED.dump_python(value), False)]
    on_path: set[int] = set()
    searched: set[int] = set()
    while pending:
        item, leaving = pending.pop()
        if leaving:
            on_path.discard(id(item))
            searched.add(id(item))
            continue
        if isinstance(item, Mapping):
            children = [*item.keys(), *item.values()]
        elif isinstance(item, Collection) and not isinstance(
            item, (str, bytes, bytearray)
        ):
            children = list(item)
        else:
            children = None
        if children is not None:
            if id(item) in on_path:
                raise ValueError(
                    f"{where}the value refers to itself (a "
                    f"{type(item).__name__} inside it holds that same "
                    f"{type(item).__name__}), so it cannot be stored as JSON. "
                    "Break the cycle before the write, for example by storing "
                    "the parent's key instead of the parent."
                )
            if id(item) not in searched:
                on_path.add(id(item))
                pending.append((item, True))
                pending.extend((child, False) for child in children)
        elif isinstance(item, (datetime, time)):
            offset = item.utcoffset()
            if offset is not None and offset % timedelta(minutes=1):
                fix = (
                    "Convert it first: value.astimezone(timezone.utc)."
                    if isinstance(item, datetime)
                    else "Give it an offset in whole minutes, or no tzinfo."
                )
                raise ValueError(
                    f"{where}{item!r} has a UTC offset that is not a whole number "
                    "of minutes; the database stores an offset to the minute, so "
                    f"the value would be stored up to a minute off. {fix}"
                )


def canonicalize_wire_scalar(value: Any) -> Any:
    """Canonical JSON form for query and ``update()`` literals (I-13).

    The whole value is checked once by ``refuse_offset_seconds`` before any
    of it is converted.
    """
    refuse_offset_seconds(value)
    return _canonical_wire_value(value)


def _canonical_wire_value(value: Any) -> Any:
    """Convert one literal already checked by ``refuse_offset_seconds`` (I-13).

    A secret is unwrapped first (``unwrap_secret``), so a literal binds what
    ``save()`` wrote. ``datetime`` / ``date`` / ``time`` / UUID / Decimal go
    through pydantic ``to_json`` so they match ``save_bind_payload``.
    Containers recurse. Bytes, ``Enum``, int, str, bool, and ``None`` are
    unchanged. Any other object with ``isoformat`` raises — no silent
    ``datetime.isoformat()`` spelling (``…+00:00`` vs ``…Z`` on SQLite TEXT).
    """
    value = unwrap_secret(value)
    if isinstance(value, (bytes, bytearray)):
        return value
    if isinstance(value, Enum):
        return value
    if isinstance(value, (datetime, date, time, uuid.UUID, Decimal)):
        return json.loads(to_json(value))
    if isinstance(value, (list, tuple, set)):
        return [_canonical_wire_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _canonical_wire_value(item) for key, item in value.items()}
    if hasattr(value, "isoformat"):
        raise TypeError(
            f"{type(value).__name__} is not a query/update literal; "
            "datetime, date, and time are canonicalized. "
            "Other isoformat objects are rejected."
        )
    return value


def save_bind_payload(instance: Any) -> dict[str, Any]:
    """Column->value map for ``save``/``bulk_create``, in field order.

    Columns go through ``stored_fields`` (pydantic's JSON dump, keyed by field
    name, with the save marker set), except bytes and secret columns, which
    are bound raw: bytes verbatim, a secret as ``unwrap_secret`` gives it.

    The map is in field declaration order, so a statement lists its columns
    the same way on every call: the dump follows the instance's ``__dict__``,
    which a fetch fills in the ``SELECT``'s column order, and the raw columns
    are bound apart from it.
    """
    model_name = type(instance).__name__
    for name in type(instance).model_fields:
        refuse_offset_seconds(
            getattr(instance, name, None), where=f"{model_name}.{name}: "
        )
    raw = _raw_bound_fields(instance)
    # A generated column is the database's to write (ADR-0058): never bound.
    generated = getattr(type(instance), "__ferro_generated__", {})
    # A computed field is Python's, not a column: excluded, its property unread.
    computed = type(instance).model_computed_fields
    payload = stored_fields(instance, exclude=set(raw) | set(generated) | set(computed))
    ordered: dict[str, Any] = {}
    for name in type(instance).model_fields:
        if name in generated:
            continue
        if name in raw:
            ordered[name] = raw[name]
        elif name in payload:
            ordered[name] = payload[name]
    for name, value in payload.items():
        ordered.setdefault(name, value)
    return ordered


_SERIALIZER_FIX = (
    "If a serializer changes the value, import it from ferro in place of "
    "pydantic and pass skip_on_save=True. If a validator changes or rejects "
    "the value it is given, import it from ferro in place of pydantic and "
    "pass skip_on_load=True."
)


def _same(held: Any, back: Any) -> bool:
    """Say whether `back` holds what `held` does, as the column's type reads it.

    A model is its fields and extras, since no dump carries a private
    attribute. A list and a tuple hold the same items in the same order, and
    a set holds the items of any of the three: a value given in another
    container than the column declares reads back in the declared one.
    """
    if isinstance(held, BaseModel):
        return (
            type(held) is type(back)
            and all(
                _same(getattr(held, name, None), getattr(back, name, None))
                for name in type(held).model_fields
            )
            and _same(held.__pydantic_extra__ or {}, back.__pydantic_extra__ or {})
        )
    if isinstance(back, (set, frozenset)) and isinstance(held, (list, tuple)):
        try:
            return set(held) == back
        except TypeError:
            return False
    if isinstance(held, (list, tuple)) and isinstance(back, (list, tuple)):
        return len(held) == len(back) and all(map(_same, held, back))
    if isinstance(held, Mapping) and isinstance(back, Mapping):
        return held.keys() == back.keys() and all(
            _same(value, back[key]) for key, value in held.items()
        )
    return held == back


def _first_difference(
    held: Any, back: Any, path: str = "", field: Any = None
) -> tuple[str, Any, Any, Any]:
    """Find where a value held and its read-back first differ.

    Returns:
        The path to the difference, the value held there, the value read
        back there, and the `FieldInfo` of the nested field it is, if any.
    """
    if isinstance(held, BaseModel) and type(held) is type(back):
        for name, info in type(held).model_fields.items():
            ours, theirs = getattr(held, name, None), getattr(back, name, None)
            if not _same(ours, theirs):
                step = f"{path}.{name}" if path else name
                return _first_difference(ours, theirs, step, info)
    elif (
        isinstance(held, (list, tuple))
        and isinstance(back, (list, tuple))
        and len(held) == len(back)
    ):
        for index, (ours, theirs) in enumerate(zip(held, back)):
            if not _same(ours, theirs):
                return _first_difference(ours, theirs, f"{path}[{index}]", field)
    elif isinstance(held, Mapping) and isinstance(back, Mapping):
        for key in held.keys() & back.keys():
            if not _same(held[key], back[key]):
                return _first_difference(
                    held[key], back[key], f"{path}[{key!r}]", field
                )
    return path, held, back, field


def _a(value: Any) -> str:
    """Name the type of `value` with its article: `a str`, `an int`."""
    name = type(value).__name__
    return f"{'an' if name[0].lower() in 'aeiou' else 'a'} {name}"


def refuse_changed_stored_form(
    model_cls: type, column: str, held: Any, stored: Any
) -> None:
    """Refuse a write whose stored JSON would not read back as the value held.

    The one check of the pair a JSON column lives by: a write stores
    Pydantic's dump of the value and a fetch validates that dump, so a
    serializer's output, a field left out by `exclude=True` or a secret's mask
    would be what the row holds. Every write that sets a JSON column with a
    hydration converter calls this before its statement is sent.

    Args:
        model_cls: The model being written.
        column: The column being set.
        held: The value the caller holds for it.
        stored: The JSON-native value about to be stored for it.

    Raises:
        DataError: `stored`, read back through the column's hydration
            converter, does not hold what `held` does, or cannot be read.
            The message names the model, the column and the path to the
            difference, and never a value: a field a serializer masks is one
            its owner marked sensitive, and an error's text reaches logs.
    """
    converter = getattr(model_cls, "_hydration_converters", {}).get(column)
    if converter is None or converter[0] != "json" or stored == held:
        return
    refusal = f"{model_cls.__name__}.{column} would not read back as it was saved: "
    must = "The nested model must read back what it dumps."
    try:
        back = converter[1](stored)
    except ValidationError as error:
        first = error.errors(include_url=False, include_input=False)[0]
        at = ".".join(str(part) for part in first["loc"])
        raise DataError(
            f"{refusal}the stored JSON does not validate"
            f"{f' at {at}' if at else ''} ({first['type']}). "
            f"{_SERIALIZER_FIX} {must}"
        ) from None
    except Exception as error:  # a validator that raises on its own output
        raise DataError(
            f"{refusal}reading the stored JSON back raised "
            f"{type(error).__name__}. {_SERIALIZER_FIX} {must}"
        ) from None
    if _same(held, back):
        return
    path, ours, theirs, field = _first_difference(held, back)
    if isinstance(ours, (SecretStr, SecretBytes)):
        what = (
            f"the stored JSON holds the mask of the secret {path}, not its value. "
            "A secret inside a stored model has no stored form: declare the "
            f"secret as a column of its own on {model_cls.__name__}, where the "
            "real value is stored, or type the nested field str."
        )
    elif getattr(field, "exclude", None):
        what = (
            f"{path} is declared exclude=True, so the stored JSON leaves it "
            "out. An excluded field has no "
            "stored form: take exclude=True off the stored model and leave the "
            "field out of the response model."
        )
    else:
        what = (
            f"{f'{path} in ' if path else ''}the stored JSON does not read back "
            "as the value the instance holds."
        )
        if type(ours) is not type(theirs) and not isinstance(
            ours, (BaseModel, type(None))
        ):
            what += (
                f" If it was given as {_a(ours)} where the field "
                f"declares {_a(theirs)}, give it as {_a(theirs)}."
            )
    raise DataError(f"{refusal}{what} {_SERIALIZER_FIX} {must}")


def stored_as_held(instance: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Return `payload`, refusing a JSON column it would store changed.

    Args:
        instance: The instance being saved.
        payload: The columns the statement sets, as `save_bind_payload`
            built them and `only=` / `exclude=` narrowed them.

    Returns:
        `payload`, unchanged.

    Raises:
        DataError: A JSON column in `payload` would not read back as the
            instance holds it.
    """
    model_cls = type(instance)
    for name, (kind, _) in getattr(model_cls, "_hydration_converters", {}).items():
        if kind == "json" and name in payload:
            refuse_changed_stored_form(
                model_cls, name, getattr(instance, name, None), payload[name]
            )
    return payload


def normalize_save_columns(names: object, *, param: str) -> set[str]:
    """Collapse ``only=`` / ``exclude=`` to a set of column names.

    Bare ``str`` / ``bytes`` is rejected so ``only="messages"`` is not
    treated as an iterable of characters. The usage hint names the
    offending keyword.
    """
    usage = _SAVE_COLUMN_USAGE[param]
    if isinstance(names, (str, bytes)):
        raise TypeError(
            f"{param}= must be a set, frozenset, list, or tuple of column names, "
            f"not a string. {usage}"
        )
    if not isinstance(names, _SAVE_COLUMN_CONTAINERS):
        raise TypeError(
            f"{param}= must be a set, frozenset, list, or tuple of column names. "
            f"{usage}"
        )
    out: set[str] = set()
    for item in names:
        if not isinstance(item, str):
            raise TypeError(f"{param}= items must be str column names. {usage}")
        out.add(item)
    return out


def normalize_save_only(only: object) -> set[str]:
    """Collapse ``only=`` to a set of column names (set semantics)."""
    return normalize_save_columns(only, param="only")


def relation_key_columns(model_cls: type) -> dict[str, str | None]:
    """Relation field name → the foreign-key column of this table it reads.

    Every relation is declared in ``__ferro_relations__``; only a forward
    one reads a column of this table, and every other maps to ``None``.
    """
    return {
        name: getattr(relation, "fk_column", None)
        for name, relation in (
            getattr(model_cls, "__ferro_relations__", None) or {}
        ).items()
    }


def _validate_save_column_names(
    model_cls: type, names: set[str], *, param: str
) -> dict[str, Any]:
    """Reject relation / unknown names. Returns ``__ferro_columns__``."""
    columns = getattr(model_cls, "__ferro_columns__", {}) or {}
    legal = ", ".join(sorted(columns))
    relations = relation_key_columns(model_cls)
    for name in sorted(names):
        if name in relations:
            fk_column = relations[name]
            extra = f" Use the foreign-key column {fk_column!r}." if fk_column else ""
            raise ValueError(
                f"{name!r} is a relation, not a persisted column.{extra} "
                f"Legal persisted columns: {legal}."
            )
        if name not in columns:
            raise ValueError(
                f"Unknown column {name!r} in save({param}=...)."
                f"{retired_clause(model_cls, name)} "
                f"Legal persisted columns: {legal}."
            )
        inputs = getattr(model_cls, "__ferro_generated__", {}).get(name)
        if inputs is not None and param == "only":
            raise ValueError(
                f"save(only=...) names {name!r}, a generated column the database "
                f"computes from {', '.join(sorted(inputs))}: name those columns "
                "instead, and save() reads the new value back."
            )
    return columns


def _keep_write_set(
    payload: dict[str, Any],
    write: set[str],
    *,
    pk: str | None,
    param: str,
    legal: str,
) -> dict[str, Any]:
    keep = set(write)
    if pk is not None:
        keep.add(pk)
    missing = keep - payload.keys()
    if missing:
        raise ValueError(
            f"save({param}=...) bind payload is missing "
            f"{sorted(missing)!r}. Legal persisted columns: {legal}."
        )
    # The payload is in field order; a set's order changes with the hash seed.
    return {key: value for key, value in payload.items() if key in keep}


def save_writes_nothing(instance: Any, only: object) -> bool:
    """Tell whether `instance.save(only=only)` has no column to write.

    On a saved instance the primary key is never written, so an `only` that
    is empty or names only the primary key writes nothing: such a save sends
    no statement and returns. A mixin that sets a column of its own on every
    save adds that column to a non-empty `only` first and asks afterwards.
    Then `save(only={"id"})` writes the mixin's column, and only
    `save(only=set())` writes nothing and leaves the instance as the row
    holds it. Asked before the column is added, `{"id"}` answers `True` and
    the mixin would skip a save that should write its column.

    Args:
        instance: The model instance about to be saved.
        only: The value about to be passed as `save(only=...)`.

    Returns:
        `True` when the save would write nothing. `False` for `None`, which
            writes every column, for a set of names with a column to write,
            for an instance not saved yet, whose save inserts it or refuses
            `only=`, and for a value `save` refuses, which raises there.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import save_writes_nothing

        post = await Post.get(2)
        assert save_writes_nothing(post, set())
        assert save_writes_nothing(post, {"id"})
        assert not save_writes_nothing(post, {"views"})

        # A mixin that sets views on every save adds it to a non-empty only
        # first, then asks, so a key-only save still writes it.
        assert not save_writes_nothing(post, [*{"id"}, "views"])

        # A new instance inserts, and save refuses only= on it.
        assert not save_writes_nothing(Post(title="Draft", author_id=1), set())
        # save refuses a bare string and a name that is not a string.
        assert not save_writes_nothing(post, "title")
        assert not save_writes_nothing(post, [5])
        ```
    """
    from .models import _is_persisted  # models imports this module

    if not _is_persisted(instance):
        return False
    try:
        names = normalize_save_columns(only, param="only")
    except TypeError:
        return False
    return names <= {getattr(type(instance), "__ferro_pk__", None)}


def apply_save_only(
    instance: Any, payload: dict[str, Any], only: object
) -> dict[str, Any] | None:
    """Keep the ``only=`` columns plus the PK; drop every other bind key.

    ``save_bind_payload`` stays a full dump. This is the allowlist filter.
    Returns ``None`` when ``save_writes_nothing``, so ``save`` writes nothing.
    """
    names = normalize_save_columns(only, param="only")
    model_cls = type(instance)
    columns = _validate_save_column_names(model_cls, names, param="only")
    if save_writes_nothing(instance, names):
        return None
    pk = getattr(model_cls, "__ferro_pk__", None)
    legal = ", ".join(sorted(columns))
    return _keep_write_set(payload, names - {pk}, pk=pk, param="only", legal=legal)


def apply_save_exclude(
    instance: Any, payload: dict[str, Any], exclude: object
) -> dict[str, Any]:
    """Drop ``exclude=`` columns from the bind payload (PK is never SET).

    ``exclude=set()`` is a full write: the payload is returned unchanged.
    """
    names = normalize_save_columns(exclude, param="exclude")
    if not names:
        return payload

    model_cls = type(instance)
    columns = _validate_save_column_names(model_cls, names, param="exclude")
    pk = getattr(model_cls, "__ferro_pk__", None)
    legal = ", ".join(sorted(columns))

    generated = getattr(model_cls, "__ferro_generated__", {})
    write = {
        name
        for name in columns
        if name not in names and name != pk and name not in generated
    }
    if not write:
        raise ValueError(
            "save(exclude=...) produced an empty write-set "
            "(every non-primary-key column was excluded). "
            "Leave at least one persisted column to write."
        )
    return _keep_write_set(payload, write, pk=pk, param="exclude", legal=legal)


def update_bind_payload(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Column->value map for the literal operands of an ``update()`` recipe.

    These are the literals inside ``+`` / ``-`` arithmetic and a ``.merge()``
    patch, which are not a column's whole value, so no field validates them;
    a column's whole new value goes through ``update_stored_payload``. Every
    value goes through ``canonicalize_wire_scalar`` (which unwraps a
    secret as ``save()`` binds it), then ``stored_json`` (enums still
    stringify on this path). Bytes, an unwrapped ``SecretBytes`` included, are
    overlaid raw.
    """
    scalars = {key: canonicalize_wire_scalar(value) for key, value in fields.items()}
    non_bytes = {
        key: value
        for key, value in scalars.items()
        if not isinstance(value, (bytes, bytearray))
    }
    canonical = stored_json(non_bytes) if non_bytes else {}
    payload: dict[str, Any] = {}
    for key, value in scalars.items():
        payload[key] = (
            bytes(value) if isinstance(value, (bytes, bytearray)) else canonical[key]
        )
    return payload


def update_stored_payload(
    model_cls: type, validated: Mapping[str, Any]
) -> dict[str, Any]:
    """Column->value map for a query's `update()`, as `save()` writes each value.

    The values are dumped as `save_bind_payload` dumps an instance's, over
    an instance that holds only them: bytes and secret columns raw, every
    other column through `stored_fields`, so a field serializer, an encoded
    field's encoder and a serializer declared `skip_on_save=True` act as
    they do on a save.

    Args:
        model_cls: The model whose rows the query updates.
        validated: Each value the update sets, as `validate_update`
            returned it, by field name.

    Returns:
        The value to bind for each column in `validated`, in its order.

    Raises:
        ValueError: A `datetime` or `time` in a value has a UTC offset that
            is not a whole number of minutes.
        DataError: The update cannot store what `save()` would: a serializer
            reads a field the update does not set, which an update has no
            row to read, or the dump leaves a sent field out, as it does a
            field declared `exclude=True`. The message names the fields and
            the fix.
    """
    model = model_cls.__name__
    for name, value in validated.items():
        refuse_offset_seconds(value, where=f"{model}.{name}: ")
    # No model_construct: it runs model_post_init, and an update has no row.
    instance = model_cls.__new__(model_cls)
    object.__setattr__(instance, "__dict__", dict(validated))
    object.__setattr__(instance, "__pydantic_fields_set__", set(validated))
    object.__setattr__(instance, "__pydantic_extra__", None)
    object.__setattr__(instance, "__pydantic_private__", None)
    raw = {
        name: value
        for name, value in _raw_bound_fields(instance).items()
        if name in validated
    }
    unsent = set(model_cls.model_fields) - set(validated)
    computed = set(model_cls.model_computed_fields)
    try:
        dumped = stored_fields(instance, exclude=unsent | computed | set(raw))
    except PydanticSerializationError as error:
        read = _unsent_field_read(error, instance, unsent)
        if read is None:
            raise
        sent = ", ".join(f"{model}.{name}" for name in validated)
        raise DataError(
            f"update() cannot store {sent}: the model's serializer, dumping "
            f"{sent}, reads {model}.{read}, which the update does not set, and "
            "an update has no row to read it from. Declare the serializer "
            "through ferro (ferro.field_serializer or ferro.model_serializer) "
            "with skip_on_save=True, so the stored value is the field's own, "
            "or fetch the row and change it with patch(), which has the whole "
            "row."
        ) from None
    for name in validated:
        if name in raw or name in dumped:
            continue
        if model_cls.model_fields[name].exclude:
            raise DataError(
                f"update() cannot store {model}.{name}: {model}.{name} is "
                "declared exclude=True, so save() stores nothing for it and "
                "update() cannot either. To store it, take exclude=True off "
                "the field and leave the field out of the response model."
            )
        raise DataError(
            f"update() cannot store {model}.{name}: the model's serializer "
            "leaves it out of its dump, so save() stores nothing for it and "
            "update() cannot either. To store it, make the serializer keep "
            f"{name} in its dump."
        )
    return {name: raw[name] if name in raw else dumped[name] for name in validated}


def _unsent_field_read(
    error: BaseException, instance: Any, unsent: set[str]
) -> str | None:
    """Return the unsent field a serializer read on `instance`, when that is what `error` comes from.

    A dump over an update's stand-in instance, which holds only the sent
    fields, fails this way when a serializer reads another field. Any other
    failure gives `None`, so it is raised as it is.
    """
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if (
            isinstance(cause, AttributeError)
            and getattr(cause, "obj", None) is instance
            and cause.name in unsent
        ):
            return cause.name
        cause = cause.__cause__ or cause.__context__
    return None
