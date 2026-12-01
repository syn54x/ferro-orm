"""The primary-key accessor `Model.pk` and the stated key type `Model[K]`.

`Model` is generic for type checkers only. At runtime `Model[str]` is a
`_Keyed`, whose `__mro_entries__` gives back `Model`, because a real
`Generic` would make Pydantic build a class per key type.
"""

from typing import TYPE_CHECKING, Any, Protocol, TypeVar, overload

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
            raise RuntimeError(
                f"Model {owner.__name__} does not define a primary key. "
                "Declare one with Field(primary_key=True)."
            )
        value = getattr(inst, key)
        if value is None:
            from .query.nodes import _snake

            raise RuntimeError(
                f"{owner.__name__}.pk has no value: {key} is None until the row "
                f"is saved. Call `await {_snake(owner.__name__)}.save()` first."
            )
        return value


class _Keyed:
    """What `Model[str]` is at runtime: the stated key type, and no class."""

    def __init__(self, origin: type, key: Any) -> None:
        self.origin = origin
        self.key = key

    def __mro_entries__(self, bases: tuple) -> tuple:
        return (self.origin,)


class _CheckerGeneric:
    """`CheckerGeneric[K]` at runtime: a base that adds nothing to the class."""

    def __getitem__(self, key: Any) -> "_CheckerGeneric":
        return self

    def __mro_entries__(self, bases: tuple) -> tuple:
        return ()


if not TYPE_CHECKING:
    CheckerGeneric = _CheckerGeneric()
