"""Register Ferro on a FastAPI app whose hand-written routes take model inputs.

Install it with `pip install "ferro-orm[fastapi]"`, then call
[`install`][ferro.rest.fastapi.install] once per app.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
import threading
from typing import Any, get_args

from pydantic import BaseModel, ValidationError
from pydantic_core import ErrorDetails

try:
    from fastapi import FastAPI, Request
    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError
    from fastapi.routing import APIRoute
    from starlette.routing import BaseRoute
    from starlette.types import ASGIApp, Receive, Scope, Send
except ImportError as missing:
    raise ImportError(
        'ferro.rest.fastapi needs FastAPI. Install it with: pip install "ferro-orm[fastapi]"'
    ) from missing

from ferro.model_input import (
    _ModelBody,
    _ModelBodyMeta,
    refused_by_model_input,
    sent_key,
)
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


def _body_params(route: BaseRoute) -> list[tuple[str, type[_ModelBody[Any]]]]:
    """The route's model input body parameters, a dependency's included, by key."""
    if not isinstance(route, APIRoute):
        return []
    found: list[tuple[str, type[_ModelBody[Any]]]] = []
    dependants = [route.dependant]
    while dependants:
        dependant = dependants.pop()
        for param in dependant.body_params:
            if (body := _model_input(param.field_info.annotation)) is not None:
                found.append((param.alias, body))
        dependants.extend(dependant.dependencies)
    return found


def _bodies(route: BaseRoute) -> list[type[_ModelBody[Any]]]:
    """The model input classes a route takes as its body, or a dependency's."""
    return [body for _, body in _body_params(route)]


def _where_sent(
    route: Any, model_input: type[_ModelBody[Any]], sent: Any
) -> tuple[tuple[str, ...], Any]:
    """Where the refused body sits in the request: its `loc` prefix and its value.

    FastAPI reads a lone body as the whole request body, and embeds several
    under their parameters' names.
    """
    if not isinstance(route, APIRoute) or route.body_field is None:
        return ("body",), sent
    if _model_input(route.body_field.field_info.annotation) is not None:
        return ("body",), sent
    key = next((k for k, body in _body_params(route) if body is model_input), None)
    if key is None or not isinstance(sent, Mapping):
        return ("body",), sent
    return ("body", key), sent.get(key)


class _FirstRequestCheck:
    """Run Ferro's startup check on the first request, when no lifespan ran it.

    Starlette never runs a mounted app's lifespan, a lifespan set after
    `install` replaces Ferro's, and a test client outside `with` runs none.
    """

    def __init__(self, app: ASGIApp, check: Callable[[], None]) -> None:
        self.app, self.check = app, check

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            self.check()
        await self.app(scope, receive, send)


def _as_sent(
    error: ErrorDetails, model_input: type[_ModelBody[Any]], sent: Any
) -> ErrorDetails | None:
    """One of the model's errors placed at the key the client sent, or `None`.

    The model validated the client's values merged with the server values. An
    error at a field the client did not send is about a server value, so it is
    `None`, unless it is a key the DTO lists that nobody sent (a missing field).
    """
    loc = error["loc"]
    if not loc:
        return error
    key = sent_key(model_input, sent, loc[0]) if isinstance(sent, Mapping) else None
    if key is not None:
        return ErrorDetails(**{**error, "loc": (key, *loc[1:])})
    listed = any(loc[0] in keys for keys in model_input.__ferro_accepted__.values())
    return error if error["type"] == "missing" and len(loc) == 1 and listed else None


def _in_body(error: ErrorDetails, prefix: tuple[str, ...], sent: Any) -> dict[str, Any]:
    """One of the model's errors as a 422 entry: under `prefix`, showing what was sent.

    The entry's input is the client's own value at the error's place, read from
    the request and never from the model's error, which may hold a server
    value. A missing field's place is the mapping that lacks it.
    """
    node = sent
    loc = error["loc"]
    for step in loc[:-1] if error["type"] == "missing" else loc:
        if isinstance(node, Mapping):
            # A step that is not a key is a union's tag: its value is this mapping.
            node = node.get(step, node)
        elif isinstance(node, list) and isinstance(step, int) and step < len(node):
            node = node[step]
        else:
            break
    return {**error, "loc": (*prefix, *loc), "input": node}


async def _answer_with(
    handler: Callable[[Request, Exception], Any], request: Request, error: Exception
) -> Any:
    """Run an app's exception handler, which Starlette lets be sync or async."""
    response = handler(request, error)
    return await response if isinstance(response, Awaitable) else response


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


def _documented_routes(app: FastAPI) -> list[APIRoute]:
    """The routes and webhooks FastAPI writes into the OpenAPI document."""
    return [
        route
        for route in (*app.routes, *app.webhooks.routes)
        if isinstance(route, APIRoute) and route.include_in_schema
    ]


def _app_class_named(app: FastAPI, name: str) -> type | None:
    """The class among the routes' response and body models that FastAPI names `name`."""
    seen: set[int] = set()
    todo: list[Any] = []
    for route in _documented_routes(app):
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
    bodies = dict.fromkeys(
        body for route in _documented_routes(app) for body in _bodies(route)
    )
    try:
        components = collect_input_components(bodies)
    except SchemaNameClash as clash:
        raise TypeError(str(clash)) from None
    schemas = document.setdefault("components", {}).setdefault("schemas", {})
    for body in bodies:
        # FastAPI names a body after its class, and on a name another schema
        # shares, names both after their modules instead.
        if body.dto_name not in schemas:
            other = _app_class_named(app, body.dto_name)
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
    """Register Ferro on a FastAPI app whose routes take model inputs as bodies.

    A route takes a model input class itself as its body, `body: ArticleCreate`.
    Once installed, a model's refusal of that body, raised out of
    `create_instance` or `update_instance` and not caught by the route, is
    answered as FastAPI's own 422, each error at `("body", <field>)`, with the
    client's own value as its input. A refused value the client did not send
    came from the server, so it is a server error, never shown in a 422. Every
    other `ValidationError` goes to the handler the app registered before
    `install`, or stays a 500. The OpenAPI document gives each body under its
    DTO's name and each definition nested in it as `<Name>-In`, and the app
    refuses to start when two different schemas claim one name.

    Call it once per app, last: after the app's lifespan and every exception
    handler. Without it, a model's refusal is a 500 whose error names this
    call in its note.

    Args:
        app: The FastAPI app.

    Raises:
        TypeError: When the app starts, if a `ValidationError` handler was
            added after `install`, or two different schemas claim one
            OpenAPI name. An app whose lifespan does not run Ferro's (a
            mounted app, or one whose lifespan was set after `install`)
            raises it on its first request instead. The same clash is
            raised from `app.openapi()`.

    Examples:
        ```python {test=compile reason="needs a FastAPI app and a connected model"}
        from fastapi import FastAPI

        from ferro.rest.fastapi import install

        app = FastAPI()


        @app.post("/articles")
        async def create_article(body: ArticleCreate):
            article = body.create_instance(owner_id=9)
            await article.save()


        install(app)
        ```
    """
    own = app.exception_handlers.get(ValidationError)
    build = app.openapi

    def openapi() -> dict[str, Any]:
        document = build()
        _document_input_bodies(app, document)
        return document

    app.openapi = openapi  # ty: ignore[invalid-assignment]

    async def answer(request: Request, error: Exception) -> Any:
        model_input = refused_by_model_input(error)
        if not isinstance(error, ValidationError) or model_input is None:
            # Not Ferro's: the handler that would have taken it without Ferro's.
            if own is not None:
                return await _answer_with(own, request, error)
            for cls in type(error).__mro__[1:]:
                # Starlette answers an `Exception` handler itself, after a re-raise.
                if cls is Exception:
                    break
                if (handler := app.exception_handlers.get(cls)) is not None:
                    return await _answer_with(handler, request, error)
            raise error
        try:
            body = await request.json()
        except ValueError:
            body = {}  # a body built by hand, in a request that sent no JSON
        prefix, sent = _where_sent(request.scope.get("route"), model_input, body)
        errors = error.errors(include_url=False)
        placed = [_as_sent(e, model_input, sent) for e in errors]
        servers = [e for e, at in zip(errors, placed) if at is None]
        if servers:
            keys = ", ".join(dict.fromkeys(str(e["loc"][0]) for e in servers))
            raise RuntimeError(
                f"{model_input.dto_model.__name__} refused values the client did not "
                f"send, at {keys}, so they came from the server. Ferro answers this "
                "as a server error rather than show them to the client in a 422. Fix "
                f"the server values passed to {model_input.__name__}.create_instance()."
            ) from error
        refused = RequestValidationError(
            [_in_body(at, prefix, sent) for at in placed if at is not None]
        )
        handler = app.exception_handlers.get(
            RequestValidationError, request_validation_exception_handler
        )
        return await _answer_with(handler, request, refused)

    app.add_exception_handler(ValidationError, answer)
    inner = app.router.lifespan_context
    checked: list[bool] = []
    lock = threading.Lock()

    def check() -> None:
        """Refuse a late handler or a schema-name clash, once, before anything is served."""
        if checked:
            return
        with lock:
            if checked:
                return
            if app.exception_handlers.get(ValidationError) is not answer:
                raise TypeError(
                    "A pydantic ValidationError handler was added to the app after "
                    "ferro.rest.fastapi.install(app), replacing Ferro's. Add it "
                    "before ferro.rest.fastapi.install(app): Ferro passes it every "
                    "ValidationError that is not a model input's refusal."
                )
            openapi()
            checked.append(True)

    @asynccontextmanager
    async def lifespan(running: Any) -> AsyncIterator[Any]:
        check()
        async with inner(running) as state:
            yield state

    app.router.lifespan_context = lifespan
    app.add_middleware(_FirstRequestCheck, check=check)
