"""Pydantic's serializers, with a way to leave one out of what `save()` stores.

Each name here is Pydantic's own serializer of the same name plus one
keyword, `skip_on_save`. See
[Serializers on a nested model](../guide/models-and-fields.md#serializers-on-a-nested-model).
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any, Literal

import pydantic
from pydantic import SerializationInfo
from pydantic_core import PydanticUndefined

from ._stored_json import SAVING

WhenUsed = Literal["always", "unless-none", "json", "json-unless-none"]

# Pydantic's decorators are overloaded on the function's shape, which a wrapper
# built at runtime cannot state; called untyped.
_pydantic: Any = pydantic


def _saving(info: SerializationInfo) -> bool:
    """Say whether `info` belongs to a dump Ferro is making for storage."""
    return info.context is SAVING


def _positional_count(function: Callable[..., Any]) -> int:
    """Count the positional parameters `function` requires, as Pydantic does.

    Pydantic decides whether to pass `info` from this count; a callable
    whose signature cannot be read (a builtin such as `int`) takes one.
    """
    try:
        parameters = list(inspect.signature(function).parameters.values())
    except (ValueError, TypeError):
        return 1
    positional = (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )
    return sum(
        1
        for index, parameter in enumerate(parameters)
        if parameter.kind in positional
        and (index == 0 or parameter.default is inspect.Parameter.empty)
    )


def _unbound(function: Any) -> tuple[Callable[..., Any], bool]:
    """Return the plain function and whether it takes the model first.

    Pydantic reads a decorated function the same way: one whose first
    parameter is named `self` is a method, any other is called without the
    model.
    """
    raw = function.__func__ if isinstance(function, staticmethod) else function
    try:
        first = next(iter(inspect.signature(raw).parameters), None)
    except (ValueError, TypeError):
        first = None
    return raw, first == "self"


def field_serializer(
    *fields: str,
    mode: Literal["plain", "wrap"] = "plain",
    return_type: Any = PydanticUndefined,
    when_used: WhenUsed = "always",
    check_fields: bool | None = None,
    skip_on_save: bool = False,
) -> Callable[[Any], Any]:
    """Decorate a method that serializes one or more fields.

    Pydantic's `field_serializer` with one more keyword. The decorated
    function is written as for Pydantic, with or without an `info` argument.

    Args:
        *fields: The names of the fields the function serializes.
        mode: `"plain"` to replace the field's serialization, `"wrap"` to
            receive a handler that runs it.
        return_type: The type the function returns, when it has no return
            annotation.
        when_used: When the function runs: `"always"`, `"unless-none"`,
            `"json"` or `"json-unless-none"`.
        check_fields: Whether to check that the named fields exist.
        skip_on_save: Leave the function out of what a write stores. The
            field is then stored as its declared type serializes with no
            serializer on it, and every other dump still calls the function.

    Returns:
        The decorator.

    Examples:
        ```python {test=run prelude=reference}
        from pydantic import BaseModel

        from ferro import field_serializer


        class Card(BaseModel):
            number: str

            @field_serializer("number", skip_on_save=True)
            def mask(self, number: str) -> str:
                return "****" + number[-4:]


        assert Card(number="4111111111111111").model_dump() == {"number": "****1111"}
        ```
    """
    decorate = _pydantic.field_serializer(
        *fields,
        mode=mode,
        return_type=return_type,
        when_used=when_used,
        check_fields=check_fields,
    )
    if not skip_on_save:
        return decorate

    def wrap(function: Any) -> Any:
        raw, is_method = _unbound(function)
        own = 1 if is_method else 0
        given = _positional_count(raw) - own
        handled = mode == "wrap"
        takes_info = given > (2 if handled else 1)

        def serialize(self: Any, value: Any, handler: Any, info: SerializationInfo):
            if _saving(info):
                return handler(value)
            arguments = [self] if is_method else []
            arguments.append(value)
            if handled:
                arguments.append(handler)
            if takes_info:
                arguments.append(info)
            return raw(*arguments)

        return _pydantic.field_serializer(
            *fields,
            mode="wrap",
            return_type=return_type,
            when_used=when_used,
            check_fields=check_fields,
        )(serialize)

    return wrap


def model_serializer(
    function: Any = None,
    /,
    *,
    mode: Literal["plain", "wrap"] = "plain",
    when_used: WhenUsed = "always",
    return_type: Any = PydanticUndefined,
    skip_on_save: bool = False,
) -> Any:
    """Decorate a method that serializes the whole model.

    Pydantic's `model_serializer` with one more keyword. It is used bare
    (`@model_serializer`) or called (`@model_serializer(mode="wrap")`), and
    the decorated function is written as for Pydantic.

    Args:
        function: The method, when the decorator is used bare.
        mode: `"plain"` to replace the model's serialization, `"wrap"` to
            receive a handler that runs it.
        when_used: When the function runs: `"always"`, `"unless-none"`,
            `"json"` or `"json-unless-none"`.
        return_type: The type the function returns, when it has no return
            annotation.
        skip_on_save: Leave the function out of what a write stores. The
            model is then stored as it serializes with no model serializer
            on it, and every other dump still calls the function.

    Returns:
        The decorated method, or the decorator when called with keywords.

    Examples:
        ```python {test=run prelude=reference}
        from pydantic import BaseModel

        from ferro import model_serializer


        class Point(BaseModel):
            x: int
            y: int

            @model_serializer(skip_on_save=True)
            def as_text(self) -> str:
                return f"{self.x},{self.y}"


        assert Point(x=1, y=2).model_dump() == "1,2"
        ```
    """
    if not skip_on_save:
        decorate = _pydantic.model_serializer(
            mode=mode, when_used=when_used, return_type=return_type
        )
        return decorate if function is None else decorate(function)

    def wrap(method: Any) -> Any:
        handled = mode == "wrap"
        takes_info = _positional_count(method) > (2 if handled else 1)

        def serialize(self: Any, handler: Any, info: SerializationInfo):
            if _saving(info):
                return handler(self)
            arguments = [self]
            if handled:
                arguments.append(handler)
            if takes_info:
                arguments.append(info)
            return method(*arguments)

        return _pydantic.model_serializer(
            mode="wrap", when_used=when_used, return_type=return_type
        )(serialize)

    return wrap if function is None else wrap(function)


def PlainSerializer(  # noqa: N802
    func: Callable[..., Any],
    return_type: Any = PydanticUndefined,
    when_used: WhenUsed = "always",
    *,
    skip_on_save: bool = False,
) -> Any:
    """Serialize an annotated type with a function.

    Pydantic's `PlainSerializer` with one more keyword, used inside
    `Annotated[...]`.

    Args:
        func: The function, taking the value and optionally `info`.
        return_type: The type the function returns, when it has no return
            annotation.
        when_used: When the function runs: `"always"`, `"unless-none"`,
            `"json"` or `"json-unless-none"`.
        skip_on_save: Leave the function out of what a write stores. The
            value is then stored as its declared type serializes, and every
            other dump still calls the function.

    Returns:
        The metadata to put in `Annotated[...]`.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import BaseModel

        from ferro import PlainSerializer

        Masked = Annotated[
            str, PlainSerializer(lambda number: "****" + number[-4:], skip_on_save=True)
        ]


        class Card(BaseModel):
            number: Masked


        assert Card(number="4111111111111111").model_dump() == {"number": "****1111"}
        ```
    """
    if not skip_on_save:
        return _pydantic.PlainSerializer(func, return_type, when_used)
    takes_info = _positional_count(func) > 1

    def serialize(value: Any, handler: Any, info: SerializationInfo):
        if _saving(info):
            return handler(value)
        return func(value, info) if takes_info else func(value)

    return _pydantic.WrapSerializer(serialize, return_type, when_used)


def WrapSerializer(  # noqa: N802
    func: Callable[..., Any],
    return_type: Any = PydanticUndefined,
    when_used: WhenUsed = "always",
    *,
    skip_on_save: bool = False,
) -> Any:
    """Serialize an annotated type with a function that receives a handler.

    Pydantic's `WrapSerializer` with one more keyword, used inside
    `Annotated[...]`.

    Args:
        func: The function, taking the value, the handler that serializes
            the declared type, and optionally `info`.
        return_type: The type the function returns, when it has no return
            annotation.
        when_used: When the function runs: `"always"`, `"unless-none"`,
            `"json"` or `"json-unless-none"`.
        skip_on_save: Leave the function out of what a write stores. The
            value is then stored as the handler alone serializes it, and
            every other dump still calls the function.

    Returns:
        The metadata to put in `Annotated[...]`.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import BaseModel

        from ferro import WrapSerializer

        Shouted = Annotated[
            str,
            WrapSerializer(lambda tag, handler: handler(tag).upper(), skip_on_save=True),
        ]


        class Label(BaseModel):
            tag: Shouted


        assert Label(tag="new").model_dump() == {"tag": "NEW"}
        ```
    """
    if not skip_on_save:
        return _pydantic.WrapSerializer(func, return_type, when_used)
    takes_info = _positional_count(func) > 2

    def serialize(value: Any, handler: Any, info: SerializationInfo):
        if _saving(info):
            return handler(value)
        return func(value, handler, info) if takes_info else func(value, handler)

    return _pydantic.WrapSerializer(serialize, return_type, when_used)
