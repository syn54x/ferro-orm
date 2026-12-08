"""Pydantic's validators, with a way to leave one out of a fetch.

Each name here is Pydantic's own validator of the same name plus one
keyword, `skip_on_load`. See
[Validators on a nested model](../guide/models-and-fields.md#validators-on-a-nested-model).
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any, Literal, NamedTuple

import pydantic
from pydantic import ValidationInfo
from pydantic_core import PydanticUndefined

from ._stored_json import LOADING
from .serializers import _positional_count

# Pydantic's decorators are overloaded on the function's shape, which a wrapper
# built at runtime cannot state; called untyped.
_pydantic: Any = pydantic


class Wrapped(NamedTuple):
    """The user's function a load-skipping wrapper runs."""

    function: Callable[..., Any]
    """The function the user wrote."""
    takes_info: bool
    """Whether it reads `info`; the wrapper always takes it, to read the load marker."""


_WRAPPED = "__ferro_wrapped__"
"""The attribute a load-skipping wrapper keeps the user's function in."""


def _wraps(wrapper: Callable[..., Any], function: Any, takes_info: bool) -> None:
    """Mark `wrapper` as running the user's `function`."""
    setattr(wrapper, _WRAPPED, Wrapped(function, takes_info))


def wrapped(validator: Any) -> Wrapped | None:
    """Return the user's function a load-skipping wrapper runs.

    Args:
        validator: A validator function as a core schema holds it, bound or
            not.

    Returns:
        The user's function and whether it reads `info`; `None` for any
            validator Ferro did not wrap.
    """
    return getattr(getattr(validator, "__func__", validator), _WRAPPED, None)


def _loading(info: ValidationInfo) -> bool:
    """Say whether `info` belongs to Ferro's read of a stored value."""
    return info.context is LOADING


def _class_function(function: Any) -> tuple[Callable[..., Any], bool]:
    """Return the plain function and whether it takes the class first.

    Pydantic reads a decorated validator the same way: a `classmethod`, or a
    function whose first parameter is named `cls`, is called with the class.
    """
    if isinstance(function, classmethod):
        return function.__func__, True
    if isinstance(function, staticmethod):
        return function.__func__, False
    try:
        first = next(iter(inspect.signature(function).parameters), None)
    except (ValueError, TypeError):
        first = None
    return function, first == "cls"


def _skipping(function: Any, mode: str, *, handled: bool) -> Any:
    """Build the class-level validator that leaves `function` out of a load.

    Args:
        function: The user's validator, as written for Pydantic.
        mode: The mode it was declared in: `before`, `after`, `plain` or
            `wrap`.
        handled: Whether the returned validator receives a handler (it is
            registered in `wrap` mode).

    Returns:
        A `classmethod` for Pydantic to register.
    """
    raw, takes_class = _class_function(function)
    own = 1 if takes_class else 0
    wrapped = mode == "wrap"
    takes_info = _positional_count(raw) - own > (2 if wrapped else 1)

    def run(cls: Any, value: Any, handler: Any, info: ValidationInfo) -> Any:
        arguments = [cls] if takes_class else []
        arguments.append(value)
        if wrapped:
            arguments.append(handler)
        if takes_info:
            arguments.append(info)
        return raw(*arguments)

    def with_handler(cls: Any, value: Any, handler: Any, info: ValidationInfo) -> Any:
        if _loading(info):
            return handler(value)
        return run(cls, value, handler, info)

    def without_handler(cls: Any, value: Any, info: ValidationInfo) -> Any:
        if _loading(info):
            return value
        return run(cls, value, None, info)

    _wraps(with_handler, raw, takes_info)
    _wraps(without_handler, raw, takes_info)
    return classmethod(with_handler) if handled else classmethod(without_handler)


def field_validator(
    field: str,
    /,
    *fields: str,
    mode: Literal["before", "after", "wrap", "plain"] = "after",
    check_fields: bool | None = None,
    json_schema_input_type: Any = PydanticUndefined,
    skip_on_load: bool = False,
) -> Callable[[Any], Any]:
    """Decorate a class method that validates one or more fields.

    Pydantic's `field_validator` with one more keyword. The decorated
    function is written as for Pydantic, with or without an `info` argument.

    Args:
        field: The name of the first field the function validates.
        *fields: The names of further fields.
        mode: When the function runs: `"after"` or `"before"` the field's
            own validation, `"wrap"` around it or `"plain"` in place of it.
        check_fields: Whether to check that the named fields exist.
        json_schema_input_type: The input type the JSON schema shows, for
            the `before`, `plain` and `wrap` modes.
        skip_on_load: Leave the function out when Ferro loads a stored
            value. An `after` or `before` validator is passed over, a `wrap`
            validator's handler runs alone, and for a `plain` validator the
            declared type validates. Every other validation still calls it.

    Returns:
        The decorator.

    Examples:
        ```python {test=run prelude=reference}
        import hashlib

        from pydantic import BaseModel

        from ferro import field_validator


        class Account(BaseModel):
            pin: str

            @field_validator("pin", skip_on_load=True)
            @classmethod
            def hash_pin(cls, pin: str) -> str:
                return hashlib.sha1(pin.encode()).hexdigest()[:8]


        assert Account(pin="1234").pin == "7110eda4"
        ```
    """
    if not skip_on_load:
        return _pydantic.field_validator(
            field,
            *fields,
            mode=mode,
            check_fields=check_fields,
            json_schema_input_type=json_schema_input_type,
        )
    handled = mode in ("wrap", "plain")

    def wrap(function: Any) -> Any:
        return _pydantic.field_validator(
            field,
            *fields,
            mode="wrap" if handled else mode,
            check_fields=check_fields,
            json_schema_input_type=json_schema_input_type,
        )(_skipping(function, mode, handled=handled))

    return wrap


def model_validator(
    *, mode: Literal["wrap", "before", "after"], skip_on_load: bool = False
) -> Any:
    """Decorate a method that validates the whole model.

    Pydantic's `model_validator` with one more keyword. The decorated
    function is written as for Pydantic: an instance method in `after`
    mode, a class method in `before` and `wrap` mode.

    Args:
        mode: When the function runs: `"before"` or `"after"` the model's
            own validation, or `"wrap"` around it.
        skip_on_load: Leave the function out when Ferro loads a stored
            value. A `before` or `after` validator is passed over and a
            `wrap` validator's handler runs alone. Every other validation
            still calls it.

    Returns:
        The decorator.

    Examples:
        ```python {test=run prelude=reference}
        from pydantic import BaseModel

        from ferro import model_validator


        class Span(BaseModel):
            low: int
            high: int

            @model_validator(mode="after", skip_on_load=True)
            def widen(self) -> "Span":
                self.high += 1
                return self


        assert Span(low=1, high=2).high == 3
        ```
    """
    decorate = _pydantic.model_validator(mode=mode)
    if not skip_on_load:
        return decorate
    if mode != "after":
        return lambda function: decorate(
            _skipping(function, mode, handled=mode == "wrap")
        )

    def wrap(method: Any) -> Any:
        takes_info = _positional_count(method) > 1

        def validate(self: Any, info: ValidationInfo) -> Any:
            if _loading(info):
                return self
            return method(self, info) if takes_info else method(self)

        _wraps(validate, method, takes_info)
        return decorate(validate)

    return wrap


def AfterValidator(  # noqa: N802
    func: Callable[..., Any], *, skip_on_load: bool = False
) -> Any:
    """Validate an annotated type with a function that runs after it.

    Pydantic's `AfterValidator` with one more keyword, used inside
    `Annotated[...]`.

    Args:
        func: The function, taking the validated value and optionally `info`.
        skip_on_load: Leave the function out when Ferro loads a stored
            value, which is then the value as the declared type validated
            it. Every other validation still calls it.

    Returns:
        The metadata to put in `Annotated[...]`.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import BaseModel

        from ferro import AfterValidator


        class Tag(BaseModel):
            label: Annotated[str, AfterValidator(lambda label: label + "!", skip_on_load=True)]


        assert Tag(label="new").label == "new!"
        ```
    """
    if not skip_on_load:
        return _pydantic.AfterValidator(func)
    takes_info = _positional_count(func) > 1

    def validate(value: Any, info: ValidationInfo) -> Any:
        if _loading(info):
            return value
        return func(value, info) if takes_info else func(value)

    _wraps(validate, func, takes_info)
    return _pydantic.AfterValidator(validate)


def BeforeValidator(  # noqa: N802
    func: Callable[..., Any],
    json_schema_input_type: Any = PydanticUndefined,
    *,
    skip_on_load: bool = False,
) -> Any:
    """Validate an annotated type with a function that runs before it.

    Pydantic's `BeforeValidator` with one more keyword, used inside
    `Annotated[...]`.

    Args:
        func: The function, taking the input and optionally `info`.
        json_schema_input_type: The input type the JSON schema shows.
        skip_on_load: Leave the function out when Ferro loads a stored
            value, which then goes to the declared type's validation
            unchanged. Every other validation still calls it.

    Returns:
        The metadata to put in `Annotated[...]`.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import BaseModel

        from ferro import BeforeValidator


        class Tag(BaseModel):
            label: Annotated[str, BeforeValidator(lambda label: f"#{label}", skip_on_load=True)]


        assert Tag(label="new").label == "#new"
        ```
    """
    if not skip_on_load:
        return _pydantic.BeforeValidator(func, json_schema_input_type)
    takes_info = _positional_count(func) > 1

    def validate(value: Any, info: ValidationInfo) -> Any:
        if _loading(info):
            return value
        return func(value, info) if takes_info else func(value)

    _wraps(validate, func, takes_info)
    return _pydantic.BeforeValidator(validate, json_schema_input_type)


def PlainValidator(  # noqa: N802
    func: Callable[..., Any],
    json_schema_input_type: Any = Any,
    *,
    skip_on_load: bool = False,
) -> Any:
    """Validate an annotated type with a function in place of its own validation.

    Pydantic's `PlainValidator` with one more keyword, used inside
    `Annotated[...]`.

    Args:
        func: The function, taking the input and optionally `info`.
        json_schema_input_type: The input type the JSON schema shows.
        skip_on_load: Leave the function out when Ferro loads a stored
            value, which the declared type then validates as if no validator
            were on it. Every other validation still calls the function, and
            never the declared type's validation.

    Returns:
        The metadata to put in `Annotated[...]`.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import BaseModel

        from ferro import PlainValidator


        class Count(BaseModel):
            doubled: Annotated[int, PlainValidator(lambda n: int(n) * 2, skip_on_load=True)]


        assert Count(doubled="2").doubled == 4
        ```
    """
    if not skip_on_load:
        return _pydantic.PlainValidator(func, json_schema_input_type)
    takes_info = _positional_count(func) > 1

    def validate(value: Any, handler: Any, info: ValidationInfo) -> Any:
        if _loading(info):
            return handler(value)
        return func(value, info) if takes_info else func(value)

    _wraps(validate, func, takes_info)
    return _pydantic.WrapValidator(validate, json_schema_input_type)


def WrapValidator(  # noqa: N802
    func: Callable[..., Any],
    json_schema_input_type: Any = PydanticUndefined,
    *,
    skip_on_load: bool = False,
) -> Any:
    """Validate an annotated type with a function that receives a handler.

    Pydantic's `WrapValidator` with one more keyword, used inside
    `Annotated[...]`.

    Args:
        func: The function, taking the input, the handler that validates
            the declared type, and optionally `info`.
        json_schema_input_type: The input type the JSON schema shows.
        skip_on_load: Leave the function out when Ferro loads a stored
            value, which the handler alone then validates. Every other
            validation still calls it.

    Returns:
        The metadata to put in `Annotated[...]`.

    Examples:
        ```python {test=run prelude=reference}
        from typing import Annotated

        from pydantic import BaseModel

        from ferro import WrapValidator


        class Tag(BaseModel):
            label: Annotated[
                str,
                WrapValidator(lambda label, handler: handler(label).upper(), skip_on_load=True),
            ]


        assert Tag(label="new").label == "NEW"
        ```
    """
    if not skip_on_load:
        return _pydantic.WrapValidator(func, json_schema_input_type)
    takes_info = _positional_count(func) > 2

    def validate(value: Any, handler: Any, info: ValidationInfo) -> Any:
        if _loading(info):
            return handler(value)
        return func(value, handler, info) if takes_info else func(value, handler)

    _wraps(validate, func, takes_info)
    return _pydantic.WrapValidator(validate, json_schema_input_type)
