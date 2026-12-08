"""Register Ferro on a FastAPI app."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, get_args

from pydantic import BaseModel, ValidationError

try:
    from fastapi import FastAPI, Request
    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError
    from fastapi.routing import APIRoute
    from starlette.routing import BaseRoute, Match
    from starlette.types import ASGIApp, Receive, Scope, Send
except ImportError as missing:
    raise ImportError(
        'ferro.rest.fastapi needs FastAPI. Install it with: pip install "ferro-orm[fastapi]"'
    ) from missing

from ferro.model_input import _ModelBody, _ModelBodyMeta, refused_by_model_input
from ferro.rest._openapi import (
    SchemaNameClash,
    clash_message,
    collect_input_components,
    owner_of_body,
    owner_of_class,
)

_PREFIX = "#/components/schemas/"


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


def _referenced(node: Any) -> set[str]:
    """The component names a part of the document points at."""
    found: set[str] = set()
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if key == "$ref" and isinstance(value, str):
                    found.add(value.removeprefix(_PREFIX))
                elif key == "mapping" and isinstance(value, dict):
                    found.update(ref.removeprefix(_PREFIX) for ref in value.values())
                else:
                    stack.append(value)
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _reachable(document: dict[str, Any]) -> set[str]:
    """The components the document's paths and webhooks reach, directly or not."""
    schemas = document.get("components", {}).get("schemas", {})
    seen: set[str] = set()
    todo = _referenced(document.get("paths", {})) | _referenced(
        document.get("webhooks", {})
    )
    while todo:
        name = todo.pop()
        if name not in seen and name in schemas:
            seen.add(name)
            todo |= _referenced(schemas[name])
    return seen


def _app_class_named(app: FastAPI, name: str) -> type | None:
    """The class among the routes' response and body models that FastAPI names `name`."""
    seen: set[int] = set()
    todo: list[Any] = []
    for route in app.routes:
        if isinstance(route, APIRoute):
            todo.append(route.response_model)
            todo.extend(response.get("model") for response in route.responses.values())
            dependants = [route.dependant]
            while dependants:
                dependant = dependants.pop()
                todo.extend(param.field_info.annotation for param in dependant.body_params)
                dependants.extend(dependant.dependencies)
    while todo:
        annotation = todo.pop()
        if id(annotation) in seen:
            continue
        seen.add(id(annotation))
        todo.extend(get_args(annotation))
        if not isinstance(annotation, type) or isinstance(annotation, _ModelBodyMeta):
            continue
        if annotation.__name__ == name:
            return annotation
        if issubclass(annotation, BaseModel):
            todo.extend(field.annotation for field in annotation.model_fields.values())
    return None


def _document_input_bodies(app: FastAPI, document: dict[str, Any]) -> None:
    """Put each model input body's own components in the document, refusing a clash."""
    bodies = dict.fromkeys(body for route in app.routes for body in _bodies(route))
    try:
        components = collect_input_components(bodies)
    except SchemaNameClash as clash:
        raise TypeError(str(clash)) from None
    schemas = document.setdefault("components", {}).setdefault("schemas", {})
    for body in bodies:
        # FastAPI names a body after its class, and on a name another schema
        # shares, names both after their modules instead.
        if body.dto_name not in schemas:
            other = _app_class_named(app, body.__name__)
            raise TypeError(
                clash_message(
                    body.dto_name,
                    owner_of_body(body),
                    owner_of_class(other) if other else "another schema of the app",
                )
            )
    before = _reachable(document)
    schemas.update(components)
    for name in before - _reachable(document):
        del schemas[name]


def install(app: FastAPI) -> None:
    own = app.exception_handlers.get(ValidationError)
    build = app.openapi

    def openapi() -> dict[str, Any]:
        document = build()
        _document_input_bodies(app, document)
        return document

    app.openapi = openapi  # ty: ignore[invalid-assignment]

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
        openapi()  # a schema-name clash stops the app before it serves anything
        checked.append(True)
        async with inner(running) as state:
            yield state

    checked: list[bool] = []
    app.router.lifespan_context = lifespan
    app.add_middleware(_StartupCheckGuard, owner=app, checked=checked)
