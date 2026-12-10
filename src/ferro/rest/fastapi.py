"""Serve a resource over FastAPI, and register Ferro on an app whose routes take model inputs.

Install it with `pip install "ferro-orm[fastapi]"`, then call
[`install`][ferro.rest.fastapi.install] once per app.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import copy
import threading
import weakref
from typing import Annotated, Any, get_args

from pydantic import BaseModel, TypeAdapter, ValidationError

try:
    from fastapi import APIRouter, FastAPI, Path, Query, Request
    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError
    from fastapi.openapi.utils import (
        validation_error_definition,
        validation_error_response_definition,
    )
    from fastapi.responses import JSONResponse
    import fastapi.routing
    from fastapi.routing import APIRoute
    from starlette.routing import BaseRoute
    from starlette.types import ASGIApp, Receive, Scope, Send
except ImportError as missing:
    raise ImportError(
        'ferro.rest.fastapi needs FastAPI. Install it with: pip install "ferro-orm[fastapi]"'
    ) from missing

from ferro.model_input import (
    ServerRefusal,
    _ModelBody,
    _ModelBodyMeta,
    classify_refusal,
)
from ferro.rest._openapi import (
    REF_PREFIX,
    SchemaNameClash,
    clash_message,
    collect_input_components,
    owner_of_body,
    owner_of_class,
)
from ferro.rest._page import Page
from ferro.rest._problems import PROBLEM_JSON, Problem, ProblemBody
from ferro.rest._session import route_session
from ferro.rest._signature import with_parameters
from ferro.rest.resource import MAX_LIMIT, Resource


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


def _where_sent(route: Any, model_input: type[_ModelBody[Any]]) -> tuple[str, ...]:
    """Where the refused body sits in the request: its `loc` prefix.

    FastAPI reads a lone body as the whole request body, and embeds several
    under their parameters' names.
    """
    if not isinstance(route, APIRoute) or route.body_field is None:
        return ("body",)
    if _model_input(route.body_field.field_info.annotation) is not None:
        return ("body",)
    key = next((k for k, body in _body_params(route) if body is model_input), None)
    return ("body",) if key is None else ("body", key)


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
                    found.add(value.removeprefix(REF_PREFIX))
                elif key == "mapping" and isinstance(value, dict):
                    found.update(ref.removeprefix(REF_PREFIX) for ref in value.values())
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


def _documented_operations(app: FastAPI) -> list[Any]:
    """The routes FastAPI writes into the document, each at its path in the app.

    FastAPI 0.165 keeps an included router's routes behind the router, and
    `iter_route_contexts` reads each at the path its prefixes give it, as
    FastAPI's own document does. An older FastAPI copies them into the app.
    """
    iterate = getattr(fastapi.routing, "iter_route_contexts", None)
    routes: list[Any] = list(iterate(app.routes)) if iterate else list(app.routes)
    return [
        route
        for route in routes
        if isinstance(getattr(route, "original_route", route), APIRoute)
        and route.include_in_schema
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

    It also answers every [`Problem`][ferro.rest.Problem] a route raises,
    a [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter]'s or your own, as
    its status and its body, as `application/problem+json`.

    Call it once per app, last: after the app's lifespan and every exception
    handler. Without it, a model's refusal is a 500 whose error names this
    call in its note, and a router's problem is a 500 whose error names it.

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
        _document_validation_bodies(app, document)
        return document

    app.openapi = openapi  # ty: ignore[invalid-assignment]

    async def answer(request: Request, error: Exception) -> Any:
        refusal = classify_refusal(error, 422)
        if refusal is None:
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
        if isinstance(refusal, ServerRefusal):
            raise RuntimeError(refusal.message) from error
        prefix = _where_sent(request.scope.get("route"), type(refusal.body))
        refused = RequestValidationError(
            [{**at, "loc": (*prefix, *at["loc"])} for at in refusal.errors]
        )
        handler = app.exception_handlers.get(
            RequestValidationError, request_validation_exception_handler
        )
        return await _answer_with(handler, request, refused)

    app.add_exception_handler(ValidationError, answer)
    app.add_exception_handler(Problem, _answer_problem)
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


async def _answer_problem(request: Request, problem: Exception) -> JSONResponse:
    """Answer a problem as its status and its body."""
    assert isinstance(problem, Problem)
    return JSONResponse(
        problem.body(), status_code=problem.status, media_type=PROBLEM_JSON
    )


def _problem_response(description: str) -> dict[str, Any]:
    """An OpenAPI response whose content is a problem body alone."""
    schema = TypeAdapter(ProblemBody).json_schema()
    return {"description": description, "content": {PROBLEM_JSON: {"schema": schema}}}


_VALIDATED_BY_FASTAPI: weakref.WeakSet[Callable[..., Any]] = weakref.WeakSet()
"""Endpoints whose 422 is a problem body or FastAPI's own validation body."""


def _validation_or_problem_response(
    endpoint: Callable[..., Any], description: str
) -> dict[str, Any]:
    """Declare a route's 422 as a problem body that FastAPI may also answer with its own.

    FastAPI documents its own 422 only on a route that declares none, so the
    route's 422 gets FastAPI's validation body back beside the problem body
    from `install`, which writes the reference and the components it names
    in one place (`_document_validation_bodies`).
    """
    _VALIDATED_BY_FASTAPI.add(endpoint)
    return _problem_response(description)


_FASTAPI_VALIDATION_COMPONENTS = {
    "HTTPValidationError": validation_error_response_definition,
    "ValidationError": validation_error_definition,
}
"""FastAPI's own components for its validation body, as FastAPI writes them."""


def _document_validation_bodies(app: FastAPI, document: dict[str, Any]) -> None:
    """List FastAPI's validation body under each Ferro 422, and the components it names.

    A component FastAPI already wrote is left as it is, so a document where
    FastAPI documents its own 422 elsewhere reads as FastAPI's.
    """
    paths = document.get("paths", {})
    listed = False
    for route in _documented_operations(app):
        if route.endpoint not in _VALIDATED_BY_FASTAPI:
            continue
        for method in route.methods or ():
            operation = paths.get(route.path_format, {}).get(method.lower(), {})
            response = operation.get("responses", {}).get("422")
            if response is not None:
                response.setdefault("content", {})["application/json"] = {
                    "schema": {"$ref": f"{REF_PREFIX}HTTPValidationError"}
                }
                listed = True
    if listed:
        schemas = document.setdefault("components", {}).setdefault("schemas", {})
        for name, definition in _FASTAPI_VALIDATION_COMPONENTS.items():
            schemas.setdefault(name, copy.deepcopy(definition))


async def _in_route(request: Request, answer: Callable[[], Awaitable[Any]]) -> Any:
    """Run a route's answer in the request's session, refusing an unanswered problem."""
    try:
        async with route_session():
            return await answer()
    except Problem as problem:
        if Problem not in request.app.exception_handlers:
            raise RuntimeError(
                f"A route answered a {problem.status} problem ({problem.detail}), "
                "and this FastAPI app has no handler to answer it. Fix it: call "
                "ferro.rest.fastapi.install(app) once, after the app's routers "
                "are included."
            ) from problem
        raise


class FastAPIRouter(APIRouter):
    """A FastAPI `APIRouter` that serves a resource's list and get.

    It serves `GET` at the router's root, a page of the resource's read DTO
    rows as [`Page`][ferro.rest.Page], and `GET /{<primary key>}`, one row.
    Every keyword is `APIRouter`'s own and means what FastAPI documents:
    `prefix`, `tags` and `dependencies` apply to both routes, and Ferro
    derives no path or tag from the model. The list takes `limit` (1 to 100,
    default 50) and `after`, the page cursor a previous page gave. Each route
    runs in the request's current session, or opens its own when none is
    open, and opens no transaction.

    A missing row and a cursor the list did not give out are answered as
    problem bodies by [`install`][ferro.rest.fastapi.install]; call it once on
    the app. The [REST router guide](../guide/rest-router.md) shows a whole
    app.

    Examples:
        ```python {test=compile reason="needs a FastAPI app and a connected model"}
        from fastapi import FastAPI

        from ferro.rest import Resource
        from ferro.rest.fastapi import FastAPIRouter, install

        articles = Resource(Article, read=ArticleCard)

        app = FastAPI()
        app.include_router(FastAPIRouter(articles, prefix="/articles", tags=["articles"]))
        install(app)
        ```
    """

    resource: Resource[Any]
    """The resource the router serves."""

    def __init__(self, resource: Resource[Any], **kwargs: Any) -> None:
        """Build the router and its two routes.

        Args:
            resource: The resource to serve.
            **kwargs: `APIRouter`'s own keywords, passed to it unchanged.
        """
        super().__init__(**kwargs)
        self.resource = resource
        read = resource.read
        key = resource.model.__ferro_pk__

        async def page(
            request: Request,
            limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
            after: Annotated[str | None, Query()] = None,
        ) -> Any:
            return await _in_route(
                request, lambda: resource.page({}, limit=limit, after=after)
            )

        async def get(**values: Any) -> Any:
            return await _in_route(
                values["request"], lambda: resource.get({}, values[key])
            )

        # The path parameter is named after the primary key, typed as the read DTO types it.
        key_type = read.model_fields[key].annotation
        with_parameters(
            get, {"request": Request, key: Annotated[key_type, Path()]}, Any
        )
        self.add_api_route(
            "",
            page,
            methods=["GET"],
            response_model=Page[read],
            responses={
                422: _validation_or_problem_response(
                    page,
                    "Validation Error, or the page cursor is not one this list gave out",
                )
            },
        )
        self.add_api_route(
            f"/{{{key}}}",
            get,
            methods=["GET"],
            response_model=read,
            responses={404: _problem_response("No row has this key")},
        )
