"""PROTOTYPE (throwaway, Epic #1074): register Ferro once on a FastAPI app.

The body needs nothing: `body: ArticleCreate` is read as the JSON body. This
only turns a model `ValidationError` raised by `create_instance` into
FastAPI's own 422, each `loc` under `"body"`.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError


def install(app: FastAPI) -> None:
    """Answer a model `ValidationError` from a route as FastAPI's 422."""

    async def refused(request: Request, error: Exception) -> Any:
        assert isinstance(error, ValidationError)
        errors = [
            {**e, "loc": ("body", *e["loc"])} for e in error.errors(include_url=False)
        ]
        return await request_validation_exception_handler(
            request, RequestValidationError(errors)
        )

    app.add_exception_handler(ValidationError, refused)
