"""PROTOTYPE (throwaway, #1103): register Ferro once on a FastAPI app.

A route takes the DTO class itself, `body: ArticleCreate`. `install(app)`:

- answers a `ValidationError` raised out of `create_instance` / `update_instance`
  as FastAPI's 422 at ("body", ...), and passes every other one to the handler
  the app had before (or lets it be a 500);
- rewrites the document so a body's nested definitions are `<Name>-In`, and
  refuses a schema-name clash, at startup (wrapped lifespan) and from
  `app.openapi()`;
- refuses the first request to a body route when the app runs without that
  startup check (a lifespan set later, or no lifespan run).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from collections.abc import Mapping
from typing import Any, get_args

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ValidationError
from starlette.routing import Match

from ferro.model_input import ModelInput
from ferro.rest._openapi import (
    SchemaNameClash,
    clash_message,
    collect_input_components,
    owner_of_body,
    owner_of_class,
)

_PREFIX = "#/components/schemas/"
_INPUT_METHODS = frozenset({"create_instance", "update_instance"})


def _model_input(annotation: Any) -> type | None:
    if isinstance(annotation, type) and issubclass(annotation, ModelInput):
        return annotation
    return next(filter(None, map(_model_input, get_args(annotation))), None)


def _bodies(route: Any) -> list[type]:
    found: list[type] = []

    def visit(dependant: Any) -> None:
        for param in dependant.body_params:
            if (cls := _model_input(param.field_info.annotation)) is not None:
                found.append(cls)
        for sub in dependant.dependencies:
            visit(sub)

    if isinstance(route, APIRoute):
        visit(route.dependant)
    return found


def _model_input_frame(error: BaseException) -> Any:
    """The create/update frame of a model input the error was raised out of."""
    tb = error.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        if frame.f_code.co_name in _INPUT_METHODS and isinstance(
            frame.f_locals.get("self"), ModelInput
        ):
            return frame
        tb = tb.tb_next
    return None


def _client_input(error: dict[str, Any], body: Any, server: dict[str, Any]) -> dict[str, Any]:
    """Show the client's body where an error's input is the merged row."""
    sent = error.get("input")
    if isinstance(sent, Mapping) and any(
        sent.get(key) is value for key, value in server.items()
    ):
        return {**error, "input": dict(body)}
    return error


def _app_classes(app: FastAPI, name: str) -> list[type]:
    seen: set = set()
    hits: list[type] = []

    def visit(tp: Any) -> None:
        if isinstance(tp, type) and issubclass(tp, BaseModel) and tp not in seen:
            seen.add(tp)
            if tp.__name__ == name:
                hits.append(tp)
            for field in tp.model_fields.values():
                visit(field.annotation)
        for arg in get_args(tp):
            visit(arg)

    for route in app.routes:
        if isinstance(route, APIRoute):
            visit(route.response_model)
            for param in route.dependant.body_params:
                visit(param.field_info.annotation)
    return hits


def _refs(node: Any) -> set[str]:
    found: set[str] = set()
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if key == "$ref" and isinstance(value, str) and value.startswith(_PREFIX):
                    found.add(value[len(_PREFIX) :])
                elif key == "mapping" and isinstance(value, dict):
                    found.update(v[len(_PREFIX) :] for v in value.values() if v.startswith(_PREFIX))
                else:
                    stack.append(value)
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _reachable(document: dict[str, Any]) -> set[str]:
    schemas = document.get("components", {}).get("schemas", {})
    seen: set[str] = set()
    todo = _refs(document.get("paths", {})) | _refs(document.get("webhooks", {}))
    while todo:
        name = todo.pop()
        if name not in seen and name in schemas:
            seen.add(name)
            todo |= _refs(schemas[name])
    return seen


def _rewrite(app: FastAPI, document: dict[str, Any]) -> None:
    routes = [(route, cls) for route in app.routes for cls in _bodies(route)]
    try:
        components = collect_input_components(dict.fromkeys(cls for _, cls in routes))
    except SchemaNameClash as clash:
        raise TypeError(str(clash)) from None
    schemas = document.setdefault("components", {}).setdefault("schemas", {})
    for route, cls in routes:
        for path_item in document.get("paths", {}).values():
            for operation in path_item.values():
                if operation.get("operationId") != route.unique_id:
                    continue
                content = operation.get("requestBody", {}).get("content", {})
                ref = content.get("application/json", {}).get("schema", {}).get("$ref")
                if ref != f"{_PREFIX}{cls.__name__}":
                    others = [c for c in _app_classes(app, cls.__name__)]
                    second = owner_of_class(others[0]) if others else "another schema"
                    raise TypeError(clash_message(cls.__name__, owner_of_body(cls), second))
    before = _reachable(document)
    schemas.update(components)
    for name in before - _reachable(document):
        schemas.pop(name, None)


_INSTALLED = "ferro_rest_installed"
_CHECKED = "ferro_rest_checked"


class _Guard:
    """Refuse a body route's request while the app has not run Ferro's check."""

    def __init__(self, app: Any, owner: FastAPI) -> None:
        self.app, self.owner = app, owner

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and not getattr(self.owner.state, _CHECKED, False):
            for route in self.owner.router.routes:
                if route.matches(scope)[0] is Match.FULL and _bodies(route):
                    raise RuntimeError(
                        f"The route {scope['path']} takes a Ferro body ("
                        f"{_bodies(route)[0].__name__}) but the app is serving it without "
                        "Ferro's startup check. Either its lifespan was set after "
                        "ferro.rest.fastapi.install(app): call install(app) last, after the "
                        "lifespan and every exception handler; or it is served without "
                        "running its lifespan: with TestClient, use "
                        "`with TestClient(app) as client:`."
                    )
        await self.app(scope, receive, send)


def install(app: FastAPI) -> None:
    setattr(app.state, _INSTALLED, True)
    build = app.openapi

    def openapi() -> dict[str, Any]:
        document = build()
        _rewrite(app, document)
        return document

    app.openapi = openapi  # type: ignore[method-assign]
    own = app.exception_handlers.get(ValidationError)

    async def refused(request: Request, error: Exception) -> Any:
        frame = _model_input_frame(error)
        if frame is None:
            if own is not None:
                return await own(request, error)
            raise error
        assert isinstance(error, ValidationError)
        body, server = frame.f_locals["self"], frame.f_locals.get("server_values", {})
        handler = app.exception_handlers.get(
            RequestValidationError, request_validation_exception_handler
        )
        return await handler(
            request,
            RequestValidationError(
                [
                    _client_input({**e, "loc": ("body", *e["loc"])}, body, server)
                    for e in error.errors(include_url=False)
                ]
            ),
        )

    app.add_exception_handler(ValidationError, refused)
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(running: Any):
        if app.exception_handlers.get(ValidationError) is not refused:
            raise TypeError(
                "A pydantic ValidationError handler was added to the app after "
                "ferro.rest.fastapi.install(app), replacing Ferro's. Add it before "
                "ferro.rest.fastapi.install(app); Ferro passes it every error that is not "
                "a Ferro body's."
            )
        openapi()  # refuse a clash before the app serves anything
        setattr(app.state, _CHECKED, True)
        async with inner(running) as state:
            yield state

    app.router.lifespan_context = lifespan
    app.add_middleware(_Guard, owner=app)
