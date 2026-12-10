"""A route function whose parameters are named and typed when the router is built."""

import inspect
from collections.abc import Callable
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])


def with_parameters(fn: F, parameters: dict[str, Any], returns: Any) -> F:
    """Give `fn`, which takes `**kwargs`, keyword parameters a framework reads as declared.

    A router names its path parameter after the model's primary key, which
    only the resource knows. FastAPI reads a route's parameters from its
    signature, and Litestar from its signature and its annotations, so both
    are set.
    """
    fn.__signature__ = inspect.Signature(  # ty: ignore[unresolved-attribute]
        [
            inspect.Parameter(
                name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation
            )
            for name, annotation in parameters.items()
        ],
        return_annotation=returns,
    )
    fn.__annotations__ = {**parameters, "return": returns}
    return fn
