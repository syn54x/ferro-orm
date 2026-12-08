"""Register Ferro on a FastAPI app."""

from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from ferro.model_input import refused_by_model_input


def _as_sent(error: dict[str, Any], sent: Any) -> dict[str, Any]:
    """Show the client's own value where an error's input is a container.

    The model validated the client's values merged with the server values, so
    a container it reports (the row for a missing field or a model-level rule)
    may hold a server value. The client's value at the same place holds none.
    """
    if not isinstance(error.get("input"), Mapping):
        return error
    loc = error["loc"]
    node = sent
    for step in loc[:-1] if error["type"] == "missing" else loc:
        if isinstance(node, Mapping):
            # A step that is not a key is a union's tag: its value is this mapping.
            node = node.get(step, node)
        elif isinstance(node, list) and isinstance(step, int) and step < len(node):
            node = node[step]
        else:
            return error
    return {**error, "input": node}


def install(app: FastAPI) -> None:
    own = app.exception_handlers.get(ValidationError)

    async def answer(request: Request, error: Exception) -> Any:
        if not isinstance(error, ValidationError) or refused_by_model_input(error) is None:
            # Not Ferro's: the handler that would have taken it without Ferro's.
            if own is not None:
                return await own(request, error)
            for cls in type(error).__mro__[1:]:
                # Starlette answers an `Exception` handler itself, after a re-raise.
                if cls is Exception:
                    break
                if (handler := app.exception_handlers.get(cls)) is not None:
                    return await handler(request, error)
            raise error
        sent = await request.json()
        handler = app.exception_handlers.get(
            RequestValidationError, request_validation_exception_handler
        )
        return await handler(
            request,
            RequestValidationError(
                [
                    {**_as_sent(e, sent), "loc": ("body", *e["loc"])}
                    for e in error.errors(include_url=False)
                ]
            ),
        )

    app.add_exception_handler(ValidationError, answer)
