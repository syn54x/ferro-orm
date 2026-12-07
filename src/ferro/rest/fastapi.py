"""Prototype for #1103: a FastAPI route body from a model input, one import.

Throwaway. `install(app)` registers Ferro once per app; `body(model_input)` is a dependency that documents the body from
`model_input.json_schema()` (nested definitions hoisted into components as
`<Name>-In`), hands `accept` the raw bytes, and answers a refusal, from the
key check or from the model, as FastAPI's own 422 at ("body", ...).
"""


from contextlib import asynccontextmanager
from typing import Annotated, Any, get_args

from fastapi import Body, Depends, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from pydantic_core import core_schema as cs


def _walk(node: Any, fix) -> Any:
    if isinstance(node, dict):
        return {key: _walk(fix(key, value), fix) for key, value in node.items()}
    if isinstance(node, list):
        return [_walk(value, fix) for value in node]
    return node


def _doc_type(name: str, schema: dict[str, Any]) -> type:
    defs = schema.pop("$defs", {})

    def literal(body: dict[str, Any], title: str | None = None):
        def js(_core: Any, handler: Any) -> dict[str, Any]:
            refs = {
                f"#/$defs/{d}": handler(cs.definition_reference_schema(f"{d}-In"))["$ref"]
                for d in defs
            }

            def fix(key: str, value: Any) -> Any:
                if key == "$ref" and value in refs:
                    return refs[value]
                if key == "mapping":
                    return {k: refs.get(v, v) for k, v in value.items()}
                return value

            out = _walk(body, fix)
            if title:
                out["title"] = title
            return out

        return js

    class _Doc:
        @classmethod
        def __get_pydantic_core_schema__(cls, _source: Any, _handler: Any) -> Any:
            keep = {"ferro_body_definition": True}  # a ref with metadata is never inlined
            return cs.definitions_schema(
                cs.union_schema(
                    [cs.any_schema()]
                    + [cs.definition_reference_schema(f"{d}-In", metadata=keep) for d in defs],
                    ref=name,
                    metadata={"pydantic_js_functions": [literal(schema)]},
                ),
                [
                    cs.any_schema(
                        ref=f"{d}-In",
                        metadata={"pydantic_js_functions": [literal(b, f"{d}-In")]},
                    )
                    for d, b in defs.items()
                ],
            )

    return _Doc


_INSTALLED = "ferro_rest_installed"


def _refusals(request: Request) -> list:
    if not hasattr(request.state, "ferro_body_refusals"):
        request.state.ferro_body_refusals = []
    return request.state.ferro_body_refusals


def body(model_input: Any) -> Any:
    doc = _doc_type(model_input.name, model_input.json_schema())

    async def dependency(request: Request, _body: Annotated[doc, Body()]):
        if not getattr(request.app.state, _INSTALLED, False):
            raise RuntimeError(
                f"The route {request.url.path} takes a Ferro body ({model_input.name}) but "
                "its app was never registered: call ferro.rest.fastapi.install(app) once "
                "after creating the app."
            )
        if not getattr(request.app.state, "ferro_rest_checked", False):
            raise RuntimeError(
                f"The route {request.url.path} takes a Ferro body ({model_input.name}) but "
                "the app is serving it without Ferro's startup check. Either its lifespan "
                "was set after ferro.rest.fastapi.install(app): call install(app) last, "
                "after the lifespan and every exception handler; or it is served without "
                "running its lifespan: with TestClient, use `with TestClient(app) as client:`."
            )
        try:
            data = model_input.accept(await request.body())
        except ValidationError as error:
            _refusals(request).append(error)
            raise
        for method in ("create_instance", "update_instance"):
            bound = getattr(data, method)

            def wrapped(*args: Any, _bound=bound, **kwargs: Any) -> Any:
                try:
                    return _bound(*args, **kwargs)
                except ValidationError as error:
                    _refusals(request).append(error)
                    raise

            setattr(data, method, wrapped)
        return data

    dependency.__ferro_model_input__ = model_input  # type: ignore[attr-defined]
    return Depends(dependency)


def _body_inputs(app: Any) -> list[tuple[Any, Any]]:
    found = []

    def visit(dependant: Any, route: Any) -> None:
        model_input = getattr(dependant.call, "__ferro_model_input__", None)
        if model_input is not None:
            found.append((route, model_input))
        for sub in dependant.dependencies:
            visit(sub, route)

    for route in app.routes:
        if hasattr(route, "dependant"):
            visit(route.dependant, route)
    return found


def _app_classes(app: Any, name: str) -> list[str]:
    seen: set = set()
    hits: list[str] = []

    def visit(tp: Any) -> None:
        if isinstance(tp, type) and issubclass(tp, BaseModel):
            if tp in seen:
                return
            seen.add(tp)
            if tp.__name__ == name:
                hits.append(f"{tp.__module__}.{tp.__qualname__}")
            for field in tp.model_fields.values():
                visit(field.annotation)
        for arg in get_args(tp):
            visit(arg)

    for route in app.routes:
        visit(getattr(route, "response_model", None))
        dependant = getattr(route, "dependant", None)
        for param in getattr(dependant, "body_params", []) if dependant else []:
            visit(param.field_info.annotation)
    return hits


def _check_document(app: Any, document: dict[str, Any]) -> None:
    schemas = document.get("components", {}).get("schemas", {})
    nested: dict[str, tuple[Any, Any]] = {}
    for route, model_input in _body_inputs(app):
        name = model_input.name
        ref = None
        for path_item in document.get("paths", {}).values():
            for operation in path_item.values():
                if operation.get("operationId") == route.operation_id or (
                    operation.get("operationId") == route.unique_id
                ):
                    content = operation.get("requestBody", {}).get("content", {})
                    ref = content.get("application/json", {}).get("schema", {}).get("$ref")
        if ref != f"#/components/schemas/{name}":
            classes = ", ".join(_app_classes(app, name)) or "another schema"
            raise TypeError(
                f"The OpenAPI schema name {name!r}, the body of the DTO {name} on "
                f"{model_input.model.__name__}, is also the name of {classes}, a "
                f"different schema. Rename the DTO in "
                f"{model_input.model.__name__}.__ferro_dtos__, or rename that class."
            )
        for definition, value in model_input.json_schema().get("$defs", {}).items():
            component = f"{definition}-In"
            if component in nested and nested[component][1] != value:
                first = nested[component][0]
                raise TypeError(
                    f"The OpenAPI schema name {component!r} is nested in the body of the DTO "
                    f"{first.name} on {first.model.__name__} and in the body of the DTO "
                    f"{name} on {model_input.model.__name__}, as two different schemas. "
                    f"Rename one of the two {definition} classes."
                )
            nested[component] = (model_input, value)


def install(app: Any) -> None:
    setattr(app.state, _INSTALLED, True)
    build = app.openapi

    def openapi() -> dict[str, Any]:
        document = build()
        _check_document(app, document)
        return document

    app.openapi = openapi
    inner = app.router.lifespan_context
    own = app.exception_handlers.get(ValidationError)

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
        app.state.ferro_rest_checked = True
        async with inner(running) as state:
            yield state

    app.router.lifespan_context = lifespan

    async def refused(request: Request, error: Exception) -> Any:
        if not any(error is seen for seen in _refusals(request)):
            if own is not None:
                return await own(request, error)
            raise error
        handler = app.exception_handlers.get(
            RequestValidationError, request_validation_exception_handler
        )
        return await handler(
            request,
            RequestValidationError(
                [{**e, "loc": ("body", *e["loc"])} for e in error.errors(include_url=False)]
            ),
        )

    app.add_exception_handler(ValidationError, refused)
