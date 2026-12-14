"""Serve a resource over FastAPI, and register Ferro on an app whose routes take model inputs.

Install it with `pip install "ferro-orm[fastapi]"`, then call
[`install`][ferro.rest.fastapi.install] once per app.
"""

from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import asynccontextmanager
import copy
import functools
import threading
from typing import Annotated, Any, get_args

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

try:
    from fastapi import APIRouter, Depends, FastAPI, Path, Query, Request, params
    from fastapi.dependencies.utils import get_flat_params
    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError
    from fastapi.openapi.models import APIKeyIn
    from fastapi.openapi.utils import (
        validation_error_definition,
        validation_error_response_definition,
    )
    from fastapi.responses import JSONResponse, Response
    from fastapi.routing import APIRoute
    from fastapi.security.base import SecurityBase
    from starlette.routing import BaseRoute
    from starlette.types import ASGIApp, Receive, Scope, Send
except ImportError as missing:
    raise ImportError(
        'ferro.rest.fastapi needs FastAPI. Install it with: pip install "ferro-orm[fastapi]"'
    ) from missing

try:
    # FastAPI 0.165 keeps an included router whole and serves each route under
    # an include's and the app's dependencies; this walks the routes so.
    from fastapi.routing import iter_route_contexts
except ImportError:
    # Before 0.165, include_router copied each route into the app with them.
    iter_route_contexts = None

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
from ferro.rest._membership import add_member, remove_member
from ferro.rest._page import Page
from ferro.rest._problems import PROBLEM_JSON, Problem, ProblemBody
from ferro.rest._session import route_session, served_session
from ferro.rest._signature import argument_names, with_parameters
from ferro.rest.resource import (
    CHILD_CONTEXT_ARGUMENT,
    CONTEXT_ARGUMENT,
    LIST_PARAMETERS,
    MAX_LIMIT,
    Resource,
    context_refusal,
    member_parameter,
    page_options,
    refuse_filters_read_elsewhere,
    sub_route_column,
)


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
    """The routes and webhooks FastAPI writes into the OpenAPI document, an included router's too."""
    return [
        route
        for route in _api_routes(
            (*app.routes, *app.webhooks.routes), documented_only=True
        )
        if route.include_in_schema
    ]


def _api_routes(
    routes: Iterable[BaseRoute], *, documented_only: bool = False
) -> Iterator[APIRoute]:
    """Every `APIRoute` among `routes`, an included router's included, nested ones too.

    FastAPI 0.165 keeps an included router as one entry holding the router,
    where 0.128 copied its routes into the app. `documented_only` skips a
    router included with `include_in_schema=False`, whose routes keep their
    own flag; 0.128 set that flag on each copied route instead.
    """
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            context = getattr(route, "include_context", None)
            if documented_only and not getattr(context, "include_in_schema", True):
                continue
            yield from _api_routes(included.routes, documented_only=documented_only)
        elif isinstance(route, APIRoute):
            yield route


def _dependency_query(mounted: Any) -> frozenset[str]:
    """The query parameters a mounted route's dependencies read, by the name a client sends.

    `mounted` is the route as the app serves it, whose dependant holds the
    app's, every include's and the router's `dependencies=`, and each context
    function; the endpoint's own filters, sort, limit and cursor are not
    among them. A security scheme FastAPI reads from the query string, such
    as `APIKeyQuery`, declares no parameter field, so its name is read from
    the scheme.
    """
    declared = (
        field.alias
        for dependency in mounted.dependant.dependencies
        for field in get_flat_params(dependency)
        if isinstance(field.field_info, params.Query)
    )
    return frozenset([*declared, *_security_query(mounted.dependant)])


def _security_query(dependant: Any) -> Iterator[str]:
    """The query parameter names of every security scheme under `dependant`, nested ones too."""
    for dependency in dependant.dependencies:
        scheme = getattr(dependency.call, "model", None)
        if (
            isinstance(dependency.call, SecurityBase)
            and getattr(scheme, "in_", None) == APIKeyIn.query
        ):
            yield scheme.name
        yield from _security_query(dependency)


def _mounted_routes(app: FastAPI) -> Iterator[Any]:
    """Every route as the app serves it, under every dependency it runs."""
    if iter_route_contexts is None:
        return _api_routes(app.routes)
    return iter_route_contexts(app.routes)


def _read_elsewhere(request: Request) -> frozenset[str]:
    """The query parameters the dependencies of the route serving `request` read.

    One router may be included twice under different dependencies, so the
    names are read from the route as this request reached it, once per
    mount. FastAPI 0.165 serves an included route through a context holding
    the include's and the app's dependencies, which it keeps in the scope;
    before it, the route in the scope held them itself.
    """
    route = request.scope["route"]
    mounted = request.scope.get("fastapi", {}).get("effective_route_context")
    if getattr(mounted, "original_route", None) is not route:
        mounted = route
    names = getattr(mounted, "_ferro_dependency_query", None)
    if names is None:
        names = _dependency_query(mounted)
        setattr(mounted, "_ferro_dependency_query", names)
    return names


def _served_routers(app: FastAPI) -> list["FastAPIRouter"]:
    """The Ferro routers whose routes the app serves, each once."""
    found = (
        getattr(route.endpoint, "__ferro_router__", None)
        for route in _api_routes(app.routes)
    )
    return list({id(router): router for router in found if router is not None}.values())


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
            OpenAPI name; or, once the app's own lifespan has started, a
            [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] the app
            serves, included through other routers too, reads on SQLite a
            model whose row security its resource does not scope, or that
            its read DTO nests. An app whose lifespan does not run Ferro's
            (a mounted app, or one whose lifespan was set after `install`)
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

    served: list[bool] = []

    def check_served() -> None:
        """Refuse, once, a list whose dependencies read a filter's query parameter, or a served resource SQLite would answer unfiltered.

        It runs after the app's own startup, which is where the app connects,
        and reads each list as the app serves it, under the app's, every
        include's and its router's dependencies.
        """
        if served:
            return
        with lock:
            if served:
                return
            for route in _mounted_routes(app):
                listed = getattr(route.endpoint, "__ferro_list__", None)
                if listed is not None:
                    refuse_filters_read_elsewhere(
                        listed, _dependency_query(route), f"GET {route.path}"
                    )
            for router in _served_routers(app):
                router.resource._refuse_unfiltered_on(router.using)
                # A sub-route reads both resources on the connection either router names.
                for name, child in router.children.items():
                    using = served_session(router, child, name).using
                    router.resource._refuse_unfiltered_on(using)
                    child.resource._refuse_unfiltered_on(using)
            served.append(True)

    def check_first_request() -> None:
        check()
        check_served()

    @asynccontextmanager
    async def lifespan(running: Any) -> AsyncIterator[Any]:
        check()
        async with inner(running) as state:
            check_served()
            yield state

    app.router.lifespan_context = lifespan
    app.add_middleware(_FirstRequestCheck, check=check_first_request)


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


def _as_fastapi_writes(definition: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    """Make a model's JSON schema the one FastAPI writes for itself."""

    def replace(schema: dict[str, Any]) -> None:
        schema.clear()
        schema.update(copy.deepcopy(definition))

    return replace


class _FastAPIValidationBody:
    """FastAPI's validation body as models, so FastAPI writes its components itself.

    Each model takes FastAPI's own name and schema, so a document where
    FastAPI also documents its own 422 holds one copy of each, under one name.
    """

    class ValidationError(BaseModel):
        model_config = ConfigDict(
            json_schema_extra=_as_fastapi_writes(validation_error_definition)
        )
        loc: list[str | int]

    class HTTPValidationError(BaseModel):
        model_config = ConfigDict(
            json_schema_extra=_as_fastapi_writes(validation_error_response_definition)
        )
        detail: list["_FastAPIValidationBody.ValidationError"]


def _validation_or_problem_response(description: str) -> dict[str, Any]:
    """A 422 whose content is a problem body or FastAPI's own validation body.

    FastAPI documents its own 422 only on a route that declares none, so a
    route whose 422 is also a problem body declares FastAPI's beside it, as a
    model: FastAPI then writes its `$ref` and the components it names into
    every document that holds the route, whatever else the app declares.
    """
    response = _problem_response(description)
    response["model"] = _FastAPIValidationBody.HTTPValidationError
    return response


def _list_parameters(
    resource: Resource[Any], taken: Iterable[str]
) -> tuple[dict[str, str], dict[str, Any], dict[str, Any]]:
    """A list handler's query parameters: its filter arguments, their annotations and defaults.

    Each filter's argument reads its column's query parameter, and is
    renamed where one of the handler's other arguments, `taken`, has the
    column's name.
    """
    filter_arguments = argument_names(
        resource.filter_columns, {*taken, *LIST_PARAMETERS}
    )
    columns = resource.model.model_fields
    parameters = {
        **{
            arg: Annotated[columns[column].annotation | None, Query(alias=column)]
            for arg, column in filter_arguments.items()
        },
        "sort": Annotated[str | None, Query()],
        "limit": Annotated[int, Query(ge=1, le=MAX_LIMIT)],
        "after": Annotated[str | None, Query()],
    }
    defaults = {
        **dict.fromkeys(filter_arguments),
        "sort": None,
        "limit": 50,
        "after": None,
    }
    return filter_arguments, parameters, defaults


async def _in_route(
    request: Request,
    router: "FastAPIRouter",
    answer: Callable[[], Awaitable[Any]],
    *,
    child: "FastAPIRouter | None" = None,
    child_name: str | None = None,
) -> Any:
    """Run a route's answer in the router's session, refusing an unanswered problem.

    A sub-route passes its `child` router and its `child_name` in
    `children=`, from which `served_session` decides the connection it runs
    on and whether it needs a session.
    """
    try:
        async with route_session(served_session(router, child, child_name)):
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
    """A FastAPI `APIRouter` that serves a resource's routes.

    It serves the routes the resource's `routes` names: `GET` at the
    router's root (`page`), a page of the resource's read DTO rows as
    [`Page`][ferro.rest.Page]; `GET /{<primary key>}` (`get`), one row;
    `POST` at the root (`create`), its body the resource's `create` DTO,
    answering 201 with the new row; `PATCH /{<primary key>}` (`update`), its
    body the resource's `update` DTO, answering the row it changed under a
    row lock; and `DELETE /{<primary key>}` (`delete`), answering 204. On
    SQLite, a transaction the app opens around a `PATCH` must be
    `transaction(immediate=True)`. A method the resource does not serve is
    FastAPI's own 405. Every keyword is `APIRouter`'s own and means what
    FastAPI documents: `prefix`, `tags` and `dependencies` apply to every
    route, and Ferro derives no path or tag from the model. The list takes
    one query parameter per filter column of the resource, typed as the
    model types it, `sort`, `limit` (1 to 100, default 50) and `after`, the
    page cursor a previous page gave. Each route runs in the request's
    current session, or opens its own on the connection `using=` names when
    none is open. A read route opens no transaction; a write route runs in
    one.

    `context=` is a function FastAPI resolves as a dependency, by its own
    parameters (`Depends`, `Header`, `Request`), returning the dict each
    route hands the resource, so a scoped resource reads the request's own
    rows. Access checks are the router's own `dependencies=`.

    `children=` serves a reverse relation of the model under each row, as
    `GET` and `POST /{<primary key>}/<name>`, from the related model's own
    router, whose checks and context the sub-route carries. A many-to-many
    relation is served as its membership: `GET /{<primary key>}/<name>`, the
    related resource's page of the row's members, and, when this router's
    resource serves `update`, `PUT` and `DELETE`
    `/{<primary key>}/<name>/{<related model>_<its key>}`, which link and
    unlink one member and answer 204.

    A missing row, a sort or query parameter the list does not take, a
    cursor it did not give out and a write's conflict are answered as
    problem bodies by [`install`][ferro.rest.fastapi.install], and a body
    the model refuses as FastAPI's own 422; call it once on the app. The
    [REST router guide](../guide/rest-router.md) shows a whole app.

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

    context: Callable[..., Any] | None
    """The function whose dict each route hands the resource, or `None` for `{}`."""

    require_session: bool
    """Whether a request with no current session is refused."""

    using: str | None
    """The connection of a session the router opens, or `None` for the default one."""

    children: Mapping[str, "FastAPIRouter"]
    """Each reverse or many-to-many relation served under a row, mapped to the router of its model."""

    def __init__(
        self,
        resource: Resource[Any],
        *,
        context: Callable[..., Any] | None = None,
        children: Mapping[str, "FastAPIRouter"] | None = None,
        require_session: bool = False,
        using: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Build the router and the routes its resource serves.

        Args:
            resource: The resource to serve.
            context: A function FastAPI resolves as a dependency of each
                route, as it does `Depends(context)`, returning the dict of
                request values the resource reads, as
                `{"author_id": user.id}`. Defaults to `None`: each route
                hands the resource `{}`.
            children: A mapping from the name of a reverse relation of the
                resource's model to the `FastAPIRouter` of the related
                model, as `{"players": players_router}`. Each is served at
                `/{<primary key>}/<name>`: `GET`, the related resource's
                page with the relation's key column fixed to the path's key,
                when that resource serves `page`; `POST`, its create with
                the key column filled from the path, when it serves
                `create`. A many-to-many relation of the model, declared
                with `ManyToMany` or as the `Reverse` side of one, is served
                at the same path as the related resource's page of the
                parent row's members, when it serves `page`, and, when this
                router's resource serves `update`, at
                `/{<primary key>}/<name>/{<related model in snake case>_<its
                primary key>}` as `PUT`, which links that member, and
                `DELETE`, which unlinks it, each answering 204 with the
                parent row locked. The parent row is fetched through this
                router's resource, and a member read through the related
                resource's scope, so a missing or hidden one answers 404.
                Each sub-route runs this router's dependencies, then the
                child router's, and hands each resource its own router's
                context. Each sub-route needs a session when either router
                has `require_session=True`, and runs on the connection
                either router names with `using=`; two routers that name
                two connections are refused.
                Defaults to `None`, none.
            require_session: Refuse a request that reaches a route with no
                current session. Defaults to `False`: the route opens its own.
            using: The connection a session the router opens runs on.
                Defaults to `None`, the default connection. A request whose
                session is on another connection is refused.
            **kwargs: `APIRouter`'s own keywords, passed to it unchanged.

        Raises:
            TypeError: The resource reads request values and no
                `context` is given; it names the keys to return. Or a
                `children` entry is not a `FastAPIRouter`, names another
                connection with `using=` than this router names, names no reverse
                or many-to-many relation of the model, serves another model
                than the relation's, fills the relation's key column through its
                resource's `scope=` or `server_values=`, declares a
                `within=` for that column naming another resource than this
                router's, serves `create`
                with a write DTO that lists that column, lists that column in
                its update DTO or in a write DTO it does not serve `create`
                from while this resource hides rows with `scope=`, `where=`,
                `within=` or its model's row security and its resource
                declares no `within=` for the column, or is a
                many-to-many relation whose member path parameter has the
                name of this model's primary key; each names its fix. On a
                request, the session runs on SQLite and the resource's model,
                or one its read DTO nests, declares row security the
                resource does not scope.
            RuntimeError: On a request, `require_session` is true and no
                session is open; it names the per-request session recipe.
            ValueError: On a request, `using` names another connection than
                the request's session, or the context has no value for a key
                the resource reads.
        """
        if context is None and resource.context_keys:
            raise TypeError(
                context_refusal(
                    "FastAPIRouter",
                    resource,
                    "a function FastAPI resolves as a dependency, as `async def "
                    "context(user: User = Depends(current_user)) -> dict: return "
                    "{keys}`",
                )
            )
        columns = {
            name: sub_route_column(FastAPIRouter, resource, name, child, using=using)
            for name, child in (children or {}).items()
        }
        super().__init__(**kwargs)
        self.resource = resource
        self.context = context
        self.children = dict(children or {})
        self.require_session = require_session
        self.using = using
        read = resource.read
        key = resource.model.__ferro_pk__

        filter_arguments, list_parameters, list_defaults = _list_parameters(
            resource, {"request", CONTEXT_ARGUMENT}
        )
        # The context is one more dependency of each route, resolved by FastAPI.
        context_parameter = (
            {}
            if context is None
            else {CONTEXT_ARGUMENT: Annotated[dict[str, Any], Depends(context)]}
        )

        async def page(**values: Any) -> Any:
            request = values["request"]
            options = functools.partial(
                page_options,
                resource,
                filter_arguments,
                request.query_params,
                values,
                read_elsewhere=_read_elsewhere(request),
            )
            return await _in_route(
                values["request"],
                self,
                lambda: resource.page(values.get(CONTEXT_ARGUMENT, {}), **options()),
            )

        with_parameters(
            page,
            {"request": Request, **context_parameter, **list_parameters},
            Any,
            defaults=list_defaults,
        )

        async def get(**values: Any) -> Any:
            return await _in_route(
                values["request"],
                self,
                lambda: resource.get(values.get(CONTEXT_ARGUMENT, {}), values[key]),
            )

        # The path parameter is named after the primary key, typed as the read DTO types it.
        key_type = read.model_fields[key].annotation
        with_parameters(
            get,
            {
                "request": Request,
                **context_parameter,
                key: Annotated[key_type, Path()],
            },
            Any,
        )

        async def create(**values: Any) -> Any:
            return await _in_route(
                values["request"],
                self,
                lambda: resource.create(
                    values.get(CONTEXT_ARGUMENT, {}), values["body"]
                ),
            )

        with_parameters(
            create,
            {"request": Request, **context_parameter, "body": resource.create_dto},
            Any,
        )

        async def update(**values: Any) -> Any:
            return await _in_route(
                values["request"],
                self,
                lambda: resource.update(
                    values.get(CONTEXT_ARGUMENT, {}), values[key], values["body"]
                ),
            )

        with_parameters(
            update,
            {
                "request": Request,
                **context_parameter,
                key: Annotated[key_type, Path()],
                "body": resource.update_dto,
            },
            Any,
        )

        async def delete(**values: Any) -> None:
            await _in_route(
                values["request"],
                self,
                lambda: resource.delete(values.get(CONTEXT_ARGUMENT, {}), values[key]),
            )

        with_parameters(
            delete,
            {
                "request": Request,
                **context_parameter,
                key: Annotated[key_type, Path()],
            },
            None,
        )
        routes = resource.routes
        # The app's startup check finds the router, and its resource, from here.
        for endpoint in (page, get, create, update, delete):
            setattr(endpoint, "__ferro_router__", self)
        # The list whose query parameters the app's startup check compares.
        setattr(page, "__ferro_list__", resource)
        if "page" in routes:
            self.add_api_route(
                "",
                page,
                methods=["GET"],
                response_model=Page[read],
                responses={
                    422: _validation_or_problem_response(
                        "Validation Error, or a sort, query parameter or page "
                        "cursor this list does not take",
                    )
                },
            )
        if "create" in routes:
            self.add_api_route(
                "",
                create,
                methods=["POST"],
                status_code=201,
                response_model=read,
                responses={
                    409: _problem_response(
                        "Another row has a unique value, or a key names a row "
                        "that does not exist"
                    ),
                    422: _validation_or_problem_response(
                        "Validation Error, or a value the database refuses"
                    ),
                },
            )
        if "get" in routes:
            self.add_api_route(
                f"/{{{key}}}",
                get,
                methods=["GET"],
                response_model=read,
                responses={404: _problem_response("No row has this key")},
            )
        if "update" in routes:
            self.add_api_route(
                f"/{{{key}}}",
                update,
                methods=["PATCH"],
                response_model=read,
                responses={
                    404: _problem_response("No row has this key"),
                    409: _problem_response(
                        "Another row has a unique value, or a key names a row "
                        "that does not exist"
                    ),
                    422: _validation_or_problem_response(
                        "Validation Error, or a value the database refuses"
                    ),
                },
            )
        if "delete" in routes:
            self.add_api_route(
                f"/{{{key}}}",
                delete,
                methods=["DELETE"],
                status_code=204,
                response_class=Response,
                responses={
                    404: _problem_response("No row has this key"),
                    409: _problem_response("Another row's key names this row"),
                },
            )
        for name, child in self.children.items():
            self._add_sub_routes(name, child, columns[name])

    def _add_sub_routes(
        self, name: str, child: "FastAPIRouter", column: str | None
    ) -> None:
        """Serve the child resource under one parent row.

        For a reverse relation, `column` is the child's key column, and the
        child's page and create are served with it fixed to the path's key.
        For a many-to-many relation, `column` is `None`, and the child's page
        of the parent's members is served, with `PUT` and `DELETE` of one
        member when this router's resource serves `update`. Each handler
        reads the parent under this router's context and the child under the
        child router's. FastAPI runs this router's dependencies, then the
        child router's, which `add_api_route` is given, and resolves a
        dependency both take once per request.
        """
        parent, resource = self.resource, child.resource
        key = parent.model.__ferro_pk__
        path_key = {key: Annotated[parent.read.model_fields[key].annotation, Path()]}
        contexts: dict[str, Any] = {}
        for argument, function in (
            (CONTEXT_ARGUMENT, self.context),
            (CHILD_CONTEXT_ARGUMENT, child.context),
        ):
            if function is not None:
                contexts[argument] = Annotated[dict[str, Any], Depends(function)]

        def narrowed(pk: Any) -> dict[str, Any]:
            """The keyword that narrows the child's page to the parent row's."""
            if column is None:
                return {"member_of": (parent, name, pk)}
            return {"fixed": {column: pk}}

        async def under_parent(
            values: dict[str, Any], answer: Callable[[Any], Awaitable[Any]]
        ) -> Any:
            async def answered() -> Any:
                await parent.get(values.get(CONTEXT_ARGUMENT, {}), values[key])
                return await answer(values[key])

            return await _in_route(
                values["request"], self, answered, child=child, child_name=name
            )

        missing_parent = _problem_response(
            f"No {parent.model.__name__} row this router serves has this key"
        )
        if "page" in resource.routes:
            filter_arguments, list_parameters, list_defaults = _list_parameters(
                resource, {"request", key, *contexts}
            )

            async def page(**values: Any) -> Any:
                request = values["request"]
                options = functools.partial(
                    page_options,
                    resource,
                    filter_arguments,
                    request.query_params,
                    values,
                    read_elsewhere=_read_elsewhere(request),
                )
                return await under_parent(
                    values,
                    # The parent was read under this router's context above.
                    lambda pk: resource._page(
                        values.get(CHILD_CONTEXT_ARGUMENT, {}),
                        **options(),
                        **narrowed(pk),
                        read_parent=False,
                    ),
                )

            with_parameters(
                page,
                {"request": Request, **contexts, **path_key, **list_parameters},
                Any,
                defaults=list_defaults,
            )
            setattr(page, "__ferro_router__", self)
            setattr(page, "__ferro_list__", resource)
            self.add_api_route(
                f"/{{{key}}}/{name}",
                page,
                methods=["GET"],
                response_model=Page[resource.read],
                dependencies=child.dependencies,
                responses={
                    404: missing_parent,
                    422: _validation_or_problem_response(
                        "Validation Error, or a sort, query parameter or page "
                        "cursor this list does not take",
                    ),
                },
            )
        if column is not None and "create" in resource.routes:

            async def create(**values: Any) -> Any:
                return await under_parent(
                    values,
                    lambda pk: resource.create(
                        values.get(CHILD_CONTEXT_ARGUMENT, {}),
                        values["body"],
                        fixed={column: pk},
                    ),
                )

            with_parameters(
                create,
                {
                    "request": Request,
                    **contexts,
                    **path_key,
                    "body": resource.create_dto,
                },
                Any,
            )
            setattr(create, "__ferro_router__", self)
            self.add_api_route(
                f"/{{{key}}}/{name}",
                create,
                methods=["POST"],
                status_code=201,
                response_model=resource.read,
                dependencies=child.dependencies,
                responses={
                    404: missing_parent,
                    409: _problem_response(
                        "Another row has a unique value, or a key names a row "
                        "that does not exist"
                    ),
                    422: _validation_or_problem_response(
                        "Validation Error, or a value the database refuses"
                    ),
                },
            )
        if column is not None or "update" not in parent.routes:
            return
        member = member_parameter(resource)
        member_key = resource.model.__ferro_pk__
        member_path = {
            member: Annotated[resource.read.model_fields[member_key].annotation, Path()]
        }

        def membership(change: Callable[..., Awaitable[None]]) -> Any:
            async def handler(**values: Any) -> None:
                await _in_route(
                    values["request"],
                    self,
                    child=child,
                    child_name=name,
                    answer=lambda: change(
                        parent,
                        name,
                        resource,
                        owner_context=values.get(CONTEXT_ARGUMENT, {}),
                        owner_pk=values[key],
                        child_context=values.get(CHILD_CONTEXT_ARGUMENT, {}),
                        child_pk=values[member],
                    ),
                )

            with_parameters(
                handler,
                {"request": Request, **contexts, **path_key, **member_path},
                None,
            )
            setattr(handler, "__ferro_router__", self)
            # FastAPI names an operation after its function.
            handler.__name__ = handler.__qualname__ = change.__name__  # ty: ignore[unresolved-attribute]
            return handler

        missing_either = _problem_response(
            f"No {parent.model.__name__} row this router serves, or no "
            f"{resource.model.__name__} row the {name} router serves, has this key"
        )
        for method, change in (("PUT", add_member), ("DELETE", remove_member)):
            self.add_api_route(
                f"/{{{key}}}/{name}/{{{member}}}",
                membership(change),
                methods=[method],
                status_code=204,
                response_class=Response,
                dependencies=child.dependencies,
                responses={404: missing_either},
            )
