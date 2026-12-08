"""Register Ferro on a FastAPI app."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, get_args

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import ValidationError
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from ferro.model_input import _ModelBody, _ModelBodyMeta, refused_by_model_input


def _model_input(annotation: Any) -> type[_ModelBody[Any]] | None:
    """The model input class an annotation names, inside `Annotated` or `| None` too."""
    if isinstance(annotation, _ModelBodyMeta):
        return annotation
    return next(filter(None, map(_model_input, get_args(annotation))), None)


def _bodies(route: BaseRoute) -> list[type[_ModelBody[Any]]]:
    """The model input classes a route takes as its body, or a dependency's."""
    if not isinstance(route, APIRoute):
        return []
    found: list[type[_ModelBody[Any]]] = []
    dependants = [route.dependant]
    while dependants:
        dependant = dependants.pop()
        for param in dependant.body_params:
            if (body := _model_input(param.field_info.annotation)) is not None:
                found.append(body)
        dependants.extend(dependant.dependencies)
    return found


class _StartupCheckGuard:
    """Refuse a request to a model input route until Ferro's startup check has run."""

    def __init__(self, app: ASGIApp, owner: FastAPI, checked: list[bool]) -> None:
        self.app, self.owner, self.checked = app, owner, checked

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not self.checked:
            for route in self.owner.router.routes:
                if route.matches(scope)[0] is Match.FULL and _bodies(route):
                    raise RuntimeError(
                        f"{scope['path']} takes a model input body, and the app is "
                        "serving it without Ferro's startup check. Either the app's "
                        "lifespan was set after ferro.rest.fastapi.install(app): call "
                        "install(app) last, after the lifespan and every exception "
                        "handler. Or the app is served without running its lifespan: "
                        "with TestClient, write `with TestClient(app) as client:`."
                    )
        await self.app(scope, receive, send)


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
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(running: Any) -> AsyncIterator[Any]:
        if app.exception_handlers.get(ValidationError) is not answer:
            raise TypeError(
                "A pydantic ValidationError handler was added to the app after "
                "ferro.rest.fastapi.install(app), replacing Ferro's. Add it before "
                "ferro.rest.fastapi.install(app): Ferro passes it every "
                "ValidationError that is not a model input's refusal."
            )
        checked.append(True)
        async with inner(running) as state:
            yield state

    checked: list[bool] = []
    app.router.lifespan_context = lifespan
    app.add_middleware(_StartupCheckGuard, owner=app, checked=checked)
