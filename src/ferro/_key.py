"""The primary-key accessor `Model.pk` and the stated key type `Model[K]`.

`Model` is generic for type checkers only. At runtime `Model[str]` is a
`_Keyed`, a generic alias that gives back `Model` as a base, because a real
`Generic` would make Pydantic build a class per key type.
"""

from types import GenericAlias, UnionType
from typing import (
    TYPE_CHECKING,
    Any,
    Protocol,
    TypeVar,
    Union,
    get_args,
    get_origin,
    overload,
)

if TYPE_CHECKING:
    from typing import Generic as CheckerGeneric

    from .models import Model


class _Unstated:
    """What `__ferro_key__` must return for a model to be read by its `id` field.

    A model that states its key type returns that type, which is no
    `_Unstated`, so neither `id` protocol matches it.
    """


# The default is `Any`, so a bare `Model` annotation takes every model, stated or not.
K = TypeVar("K", default=Any)
I = TypeVar("I")  # noqa: E741


class _HasId(Protocol[I]):
    """An unstated model whose key is an optional field named `id`."""

    id: I | None

    def __ferro_key__(self) -> _Unstated: ...


class _HasPlainId(Protocol[I]):
    """An unstated model whose key is a field named `id` that is never `None`."""

    id: I

    def __ferro_key__(self) -> _Unstated: ...


class _NoKeyValue(RuntimeError, AttributeError):
    """`pk` has no value to return.

    Also an `AttributeError`, so `hasattr(instance, "pk")` is `False` and
    `inspect.getmembers(instance)` passes over it.
    """


class _Pk:
    """The descriptor behind `Model.pk`; its overloads are the order a checker tries."""

    @overload
    def __get__(self, inst: None, owner: type) -> "_Pk": ...
    @overload
    def __get__(self, inst: _HasId[I], owner: type) -> I: ...
    @overload
    def __get__(self, inst: _HasPlainId[I], owner: type) -> I: ...
    @overload
    def __get__(self, inst: "Model[K]", owner: type) -> K: ...
    def __get__(self, inst: Any, owner: Any) -> Any:
        if inst is None:
            return self
        key = owner.__ferro_pk__
        if key is None:
            raise _NoKeyValue(
                f"Model {owner.__name__} does not define a primary key. "
                "Declare one with Field(primary_key=True)."
            )
        value = getattr(inst, key)
        if value is None:
            from .query.nodes import _snake

            raise _NoKeyValue(
                f"{owner.__name__}.pk has no value: {key} is None until the row "
                f"is saved. Call `await {_snake(owner.__name__)}.save()` first."
            )
        return value


def key_type_text(key_type: Any) -> str:
    """A key type as it is written inside `Model[...]`: `str`, `tuple[int, str]`."""
    if get_origin(key_type) in (Union, UnionType):
        return " | ".join(key_type_text(member) for member in get_args(key_type))
    if isinstance(key_type, type) and not get_args(key_type):
        return key_type.__name__
    return repr(key_type)


class _Keyed(GenericAlias):
    """What `Model[str]` is at runtime: a generic alias of `Model`, and no class.

    As a base it gives back `Model`, and as an annotation Pydantic reads it
    as `Model`, both as `types.GenericAlias` does them.
    """

    def __getattribute__(self, name: str) -> Any:
        # A generic alias reads every other attribute from its origin, so
        # this one cannot be a method: Pydantic is sent to `Model` itself.
        if name == "__get_pydantic_core_schema__":
            return lambda source, handler: handler(self.__origin__)
        return super().__getattribute__(name)

    def __repr__(self) -> str:
        return f"{self.__origin__.__name__}[{', '.join(map(key_type_text, self.__args__))}]"


class _CheckerGeneric:
    """`CheckerGeneric[K]` at runtime: a base that adds nothing to the class."""

    def __getitem__(self, key: Any) -> "_CheckerGeneric":
        return self

    def __mro_entries__(self, bases: tuple) -> tuple:
        return ()


if not TYPE_CHECKING:
    CheckerGeneric = _CheckerGeneric()
