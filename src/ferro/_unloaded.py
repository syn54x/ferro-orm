"""The unloaded state of a model instance (ADR-0063), owned in one place.

A forward relation nothing loaded reads as an unloaded instance: a real
instance of its model that holds only its primary key. The Rust hydrator
builds and marks it; every Python site tests, refuses and fills it through
this module, so the marker's name and the layout the hydrator writes are
known here alone.
"""

from collections.abc import Mapping
from typing import Any

from .exceptions import InstanceNotLoaded

#: The `__dict__` key the hydrator sets on an unloaded instance (the Rust
#: `hydration::UNLOADED_MARKER`). Its value is `(model, path, found_no_row)`:
#: the model and relation path the instance was first read through, and
#: whether an include looked for its row and found none.
MARKER = "__ferro_unloaded"


def is_unloaded(instance: object) -> bool:
    """Whether `instance` holds only its primary key."""
    return MARKER in instance.__dict__


def require_loaded(instance: object) -> None:
    """Raise the refusal when `instance` is unloaded."""
    if MARKER in instance.__dict__:
        raise refusal(instance)


def refusal(instance: Any) -> InstanceNotLoaded:
    """The refusal of an unloaded instance, naming how to load it."""
    from .relations import _snake

    model, path, found_no_row = instance.__dict__[MARKER]
    cls = type(instance)
    pk = cls.__ferro_pk__
    held = f"{cls.__name__}({pk}={instance.__dict__[pk]!r}) is not loaded"
    parameter = _snake(model)
    relation = f"{parameter}.{path}"
    if found_no_row:
        return InstanceNotLoaded(
            f"{held}: the query that included {relation} found no row with that "
            "key, so the row was deleted or row security hides it from this "
            "connection; restore the row or this connection's access to it, "
            f"then await {relation}.load()"
        )
    return InstanceNotLoaded(
        f"{held}. Read it after include(lambda {parameter}: {relation}) or "
        f"await {relation}.load()"
    )


class _Tag:
    """The unnamed value an unloaded instance prints after its key."""

    def __repr__(self) -> str:
        return "unloaded"


def repr_args(instance: Any) -> list[tuple[str | None, Any]]:
    """The key an unloaded instance holds, then the `unloaded` tag.

    Pydantic builds `repr`, `str` and the rich repr from these pairs, so none
    of them reads another column.
    """
    pk = type(instance).__ferro_pk__
    return [(pk, instance.__dict__[pk]), (None, _Tag())]


def fill(
    instance: Any, columns: Mapping[str, Any], markers: Mapping[str, Any]
) -> None:
    """Write a row's decoded `columns` into `instance`, in place.

    `instance.__dict__` comes out as a fresh hydration lays it out: the
    declared fields in declaration order, then the connection and persisted
    `markers`, then what else it cached (its loaded relations). An unloaded
    instance is complete afterwards and runs `model_post_init(None)` once,
    when its class sets one, keeping the private defaults it already holds;
    a complete instance runs nothing. The hydrator fills an instance the
    session holds the same way.
    """
    state = instance.__dict__
    was_unloaded = MARKER in state
    fields = {
        name: columns[name] for name in type(instance).model_fields if name in columns
    }
    kept = {
        name: value
        for name, value in state.items()
        if name != MARKER and name not in fields and name not in markers
    }
    state.clear()
    state.update(fields)
    state.update(markers)
    state.update(kept)
    object.__setattr__(instance, "__pydantic_fields_set__", set(fields))
    if was_unloaded and type(instance).__pydantic_post_init__:
        instance.model_post_init(None)
