"""A route function whose parameters are named and typed when the router is built."""

import inspect
from collections.abc import Callable, Collection, Sequence
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])


def with_parameters(
    fn: F,
    parameters: dict[str, Any],
    returns: Any,
    defaults: dict[str, Any] | None = None,
) -> F:
    """Give `fn`, which takes `**kwargs`, keyword parameters a framework reads as declared.

    A router names its path parameter after the model's primary key, and
    its list's query parameters after the resource's filter columns, which
    only the resource knows. FastAPI reads a route's parameters from its
    signature, and Litestar from its signature and its annotations, so both
    are set. A parameter named in `defaults` is optional, with that default.
    """
    defaults = defaults or {}
    fn.__signature__ = inspect.Signature(  # ty: ignore[unresolved-attribute]
        [
            inspect.Parameter(
                name,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=annotation,
                default=defaults.get(name, inspect.Parameter.empty),
            )
            for name, annotation in parameters.items()
        ],
        return_annotation=returns,
    )
    fn.__annotations__ = {**parameters, "return": returns}
    return fn


def argument_names(columns: Sequence[str], taken: Collection[str]) -> dict[str, str]:
    """Name a handler argument for each filter column's query parameter.

    An argument takes its column's name, which a framework's own validation
    error shows the client, unless `taken` holds it: then `_` is appended
    until the name is free.

    Returns:
        Each argument's name, mapped to its column.
    """
    names: dict[str, str] = {}
    for column in columns:
        name = column
        while name in taken or name in names or (name != column and name in columns):
            name += "_"
        names[name] = column
    return names
