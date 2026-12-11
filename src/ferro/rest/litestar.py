"""Serve a resource over Litestar, and register Ferro on an app whose handlers take model inputs.

Install it with `pip install "ferro-orm[litestar]"`, then list
[`FerroPlugin`][ferro.rest.litestar.FerroPlugin] once in the app's plugins.
"""

import copy
import datetime
import decimal
import functools
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import ContextVar
from typing import Annotated, Any

from pydantic import TypeAdapter, ValidationError
from pydantic_core import ErrorDetails

try:
    from litestar import Request, Response, Router, delete, get, patch, post, put
    from litestar.constants import RESERVED_KWARGS

    # Private to Litestar: the error its own Pydantic decoder raises, which it
    # answers as its 400 for a body (litestar/_signature/model.py,
    # `parse_values_from_connection_kwargs`).
    from litestar._kwargs import KwargsModel
    from litestar._signature.types import ExtendedMsgSpecValidationError
    from litestar.config.app import AppConfig
    from litestar.datastructures import URL
    from litestar.di import NamedDependency, Provide
    from litestar.exceptions import (
        HTTPException,
        ImproperlyConfiguredException,
        ValidationException,
    )
    from litestar.exceptions.responses import (
        create_debug_response,
        create_exception_response,
    )
    from litestar.openapi.datastructures import ResponseSpec
    from litestar.openapi.spec import Reference, Schema
    from litestar.params import Body, KwargDefinition, Parameter
    from litestar.plugins import InitPlugin, OpenAPISchemaPlugin
    from litestar.types import ASGIApp, Receive, Scope, Send
    from litestar.typing import FieldDefinition
    from litestar.utils.predicates import is_async_callable
    from litestar.utils.sync import AsyncCallable
except ImportError as missing:
    raise ImportError(
        'ferro.rest.litestar needs Litestar. Install it with: pip install "ferro-orm[litestar]"'
    ) from missing

try:
    from litestar.params import QueryParameter
except ImportError:
    # Before Litestar 2.25 a query parameter's own name is `Parameter(query=)`,
    # which 2.25 deprecates for `QueryParameter(name=)`.
    QueryParameter = None

from ferro.model_input import (
    _ModelBody,
    _ModelBodyMeta,
    _refuse_without_ferro_plugin,
    ServerRefusal,
    classify_refusal,
)
from ferro.reader import ModelReader
from ferro.rest._openapi import clash_message, dto_components
from ferro.rest._membership import add_member, remove_member
from ferro.rest._page import Page
from ferro.rest._problems import PROBLEM_JSON, Problem, ProblemBody
from ferro.rest._session import route_session
from ferro.rest._signature import argument_names, with_parameters
from ferro.rest.resource import (
    CHILD_CONTEXT_ARGUMENT,
    CONTEXT_ARGUMENT,
    LIST_PARAMETERS,
    MAX_LIMIT,
    UNKNOWN_QUERY_PARAMETER,
    Resource,
    context_refusal,
    member_parameter,
    page_options,
    refuse_filters_read_elsewhere,
    sub_route_column,
    sub_route_using,
)

__all__ = ["FerroPlugin", "LitestarRouter"]

_SERVED: ContextVar[bool] = ContextVar("ferro_rest_litestar_served", default=False)
"""Set while a request runs under an app that lists `FerroPlugin`."""

GUARD_READS = (
    "If a guard of this route reads it, move that check into a dependency the "
    "router's context= function takes: a list leaves the query parameters its "
    "dependencies read to them, and cannot see a guard's."
)
"""The fix the unknown-query-parameter detail names: a guard reads the connection, not a declared parameter."""

_logger = logging.getLogger("ferro.rest")


def _logged(refusal: Exception, cause: BaseException | None = None) -> Exception:
    """Log a server-side refusal at `ERROR` on `ferro.rest`, and return it to raise or answer.

    Litestar answers an unhandled error with `Internal Server Error` alone and
    logs it only in debug mode, so every refusal a route raises for the
    server's owner, not the client, goes through here or reaches nobody.
    """
    if cause is not None:
        refusal.__cause__ = cause
    _logger.error(str(refusal), exc_info=cause)
    return refusal


def _is_model_input(annotation: Any) -> bool:
    """Whether an annotation is a declared model input class, the write or update form."""
    return (
        isinstance(annotation, _ModelBodyMeta)
        and "__ferro_dto__" in annotation.__dict__
    )


def _is_reader(annotation: Any) -> bool:
    """Whether an annotation is a model reader class bound to a DTO."""
    return (
        isinstance(annotation, type)
        and issubclass(annotation, ModelReader)
        and "__ferro_dto__" in annotation.__dict__
    )


@functools.cache
def _adapter(model_input: type[_ModelBody[Any]]) -> TypeAdapter[Any]:
    """The adapter that runs a model input's one key check."""
    return TypeAdapter(model_input)


def _decode(model_input: type[_ModelBody[Any]], value: Any) -> Any:
    """Decode a handler's body into an instance of its model input class.

    Litestar sets this decoder on the class itself, where another app reads it
    too, so it refuses a request that does not run under an app with the
    plugin, as the class's own decoder does.
    """
    if not _SERVED.get():
        _refuse_without_ferro_plugin(model_input)
    try:
        return _adapter(model_input).validate_python(value)
    except ValidationError as error:
        # Raised as Litestar's own Pydantic decoder raises it, so the 400 is its own.
        raise ExtendedMsgSpecValidationError(
            errors=[dict(e) for e in error.errors(include_input=True)]
        ) from error


def _served(app: ASGIApp) -> ASGIApp:
    """Mark each request as served by an app that lists `FerroPlugin`."""

    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        token = _SERVED.set(True)
        try:
            await app(scope, receive, send)
        finally:
            _SERVED.reset(token)

    return middleware


def _entry(request: Request[Any, Any, Any], error: ErrorDetails) -> Any:
    """One error as an entry of Litestar's 400, written by Litestar itself.

    Private to Litestar: the handler's signature model writes each entry of
    its own 400 for a body, adding `"source"` where a key starts with `data`
    or names a path or query parameter (litestar/_signature/model.py,
    `SignatureModel._build_error_message`).
    """
    return request.route_handler.signature_model._build_error_message(
        keys=[str(part) for part in error["loc"]],
        exc_msg=error["msg"],
        connection=request,
    )


def _answer_as_litestar(
    request: Request[Any, Any, Any],
    error: Exception,
    handlers: Mapping[Any, Callable[[Request[Any, Any, Any], Any], Response[Any]]],
) -> Response[Any]:
    """Answer an exception as Litestar's exception middleware would, from `handlers`.

    A status code's handler comes first for an HTTP exception, then a handler
    for the exception's class or a base, then the `500` handler for any other
    exception, then Litestar's default.
    """
    handler = None
    if isinstance(error, HTTPException):
        handler = handlers.get(error.status_code)
    if handler is None:
        handler = next(
            (handlers[cls] for cls in type(error).__mro__ if cls in handlers),
            None if isinstance(error, HTTPException) else handlers.get(500),
        )
    if handler is not None:
        return handler(request, error)
    status = error.status_code if isinstance(error, HTTPException) else 500
    if status == 500 and request.app.debug:
        return create_debug_response(request, error)
    return create_exception_response(request, error)


class _FerroSchema(Schema):
    """A Ferro component in one document build's schema registry.

    It serialises as the schema Ferro made, and refuses to serialise when
    Litestar put another schema in its name group, which Litestar would
    otherwise rename after its module.
    """

    def __init__(self, name: str, made: dict[str, Any], owner: str, group: list[Any]):
        super().__init__()
        self.ferro_name = name
        self.ferro_made = made
        self.ferro_owner = owner
        self.ferro_group = group

    def to_schema(self) -> dict[str, Any]:
        others = [entry for entry in self.ferro_group if entry.schema is not self]
        if others:
            raise ImproperlyConfiguredException(
                clash_message(
                    self.ferro_name,
                    self.ferro_owner,
                    f"the class {'.'.join(others[0].key)}",
                )
            )
        return copy.deepcopy(self.ferro_made)


def _register(registry: Any, name: str, made: dict[str, Any], owner: str) -> Reference:
    """Put one Ferro component in a document build's registry and refer to it.

    The same schema under the same name is one component; a different one is
    refused naming both owners.
    """
    field = FieldDefinition.from_annotation(
        dict, kwarg_definition=KwargDefinition(schema_component_key=name)
    )
    schema = registry.get_schema_for_field_definition(field)
    reference = registry.get_reference_for_field_definition(field)
    if isinstance(schema, _FerroSchema):
        if schema.ferro_made != made:
            raise ImproperlyConfiguredException(
                clash_message(name, schema.ferro_owner, owner)
            )
        return reference
    # Private to Litestar: the registry's name groups, where a class whose
    # schema shares this name would sit (litestar/_openapi/datastructures.py,
    # `SchemaRegistry._model_name_groups`).
    group = registry._model_name_groups[name]
    registry.from_reference(reference).schema = _FerroSchema(name, made, owner, group)
    return reference


class FerroPlugin(InitPlugin, OpenAPISchemaPlugin):
    """The Litestar plugin that decodes, documents and answers model input bodies.

    A handler takes a model input class itself as its body, `data:
    ArticleCreate`, or `data: JSONBody[ArticleCreate]`, which Litestar 3
    requires. With the plugin listed once on the app, a key the class does not
    list is Litestar's own 400. A value the model refuses in `create_instance`
    or `update_instance` and the handler does not catch is Litestar's own 400
    as well, each error under the key the client sent. A refused value the
    client did not send came from the server, so it is a 500, never shown to
    the client, and logged at `ERROR` on the `ferro.rest` logger. Every other
    `ValidationError` gets the answer it would get without the plugin.

    The OpenAPI document gives each body under its DTO's name and each
    definition nested in it as `<Name>-In`, and each model reader's response
    under its DTO's name with nested definitions as `<Name>-Out`. The app
    refuses to start when two different schemas claim one name. Without the
    plugin, a request to a handler taking a model input is refused with a
    500 naming it.

    The plugin also answers every [`Problem`][ferro.rest.Problem] a handler
    raises, a [`LitestarRouter`][ferro.rest.litestar.LitestarRouter]'s or
    your own, as its status and its body, as `application/problem+json`.

    Once the app's own `on_startup` hooks and `lifespan=` managers have run,
    the app refuses to start with a `TypeError` when a `LitestarRouter` it
    serves reads on SQLite a model whose row security its resource does not
    scope, or that its read DTO nests.

    Examples:
        ```python {test=compile reason="needs a Litestar app and a connected model"}
        from litestar import Litestar, post

        from ferro.rest.litestar import FerroPlugin


        @post("/articles")
        async def create_article(data: ArticleCreate) -> None:
            article = data.create_instance(owner_id=9)
            await article.save()


        app = Litestar(route_handlers=[create_article], plugins=[FerroPlugin()])
        ```
    """

    @staticmethod
    def is_plugin_supported_type(value: Any) -> bool:
        """Return whether the plugin documents a type: a model input or a model reader.

        Args:
            value: A type annotation.

        Returns:
            `True` for a model input class or a model reader class.
        """
        return _is_model_input(value) or _is_reader(value)

    # Litestar takes a plugin's reference as it takes a schema
    # (`SchemaCreator.for_plugin`), though the base class types only a schema.
    def to_openapi_schema(  # ty: ignore[invalid-method-override]
        self, field_definition: FieldDefinition, schema_creator: Any
    ) -> Reference:
        """Register a model input's or a reader's components and refer to the top one.

        Args:
            field_definition: The body or response annotation Litestar documents.
            schema_creator: The schema creator of the document being built.

        Returns:
            A reference to the component named after the DTO.

        Raises:
            ImproperlyConfiguredException: Two different schemas claim one name.
        """
        top, *nested = dto_components(field_definition.annotation)
        registry = schema_creator.schema_registry
        for component in nested:
            _register(registry, *component)
        return _register(registry, *top)

    def on_app_init(self, app_config: AppConfig) -> AppConfig:
        """Add the plugin's decoder, exception handler, middleware and startup check.

        Args:
            app_config: The app's configuration.

        Returns:
            The configuration, with Ferro's parts added.
        """
        app_config.type_decoders = [
            (_is_model_input, _decode),
            *(app_config.type_decoders or []),
        ]
        own = app_config.exception_handlers.get(ValidationError)

        def answer(
            request: Request[Any, Any, Any], error: ValidationError
        ) -> Response[Any]:
            handlers = dict(request.route_handler.resolve_exception_handlers())
            if handlers.get(ValidationError) is answer:
                del handlers[ValidationError]
                if own is not None:
                    handlers[ValidationError] = own
            refusal = classify_refusal(error, 400)
            if refusal is None:
                # Not Ferro's: the answer the app gives without the plugin.
                return _answer_as_litestar(request, error, handlers)
            if isinstance(refusal, ServerRefusal):
                failed = _logged(RuntimeError(refusal.message), error)
                return _answer_as_litestar(request, failed, handlers)
            path = URL.from_components(path=request.url.path, query=request.url.query)
            refused = ValidationException(
                detail=f"Validation failed for {request.method} {path}",
                extra=[_entry(request, at) for at in refusal.errors],
            )
            return _answer_as_litestar(request, refused, handlers)

        app_config.exception_handlers = {  # ty: ignore[invalid-assignment]
            **app_config.exception_handlers,
            ValidationError: answer,
            Problem: _answer_problem,
        }
        app_config.middleware = [_served, *app_config.middleware]

        def check_document(app: Any) -> None:
            """Build the OpenAPI document once, so a schema-name clash stops the app."""
            if app.openapi_config is not None:
                app.openapi_schema.to_schema()

        def check_served(app: Any) -> None:
            """Refuse a served resource SQLite would answer unfiltered.

            It runs after the app's own startup, which is where the app connects.
            """
            for route in app.routes:
                for handler in getattr(route, "route_handlers", ()):
                    router = getattr(handler.fn, "__ferro_router__", None)
                    if router is not None:
                        router.resource._refuse_unfiltered_on(router.using)
                        # A sub-route reads both resources on the connection either router names.
                        for child in router.children.values():
                            using = sub_route_using(router.using, child)
                            router.resource._refuse_unfiltered_on(using)
                            child.resource._refuse_unfiltered_on(using)

        def check_lists(app: Any) -> None:
            """Refuse a list whose dependencies read a query parameter a filter reads.

            It runs before the document is written, where Litestar would
            refuse the two parameters as its own error.
            """
            for route in app.routes:
                for handler in getattr(route, "route_handlers", ()):
                    listed = getattr(handler.fn, "__ferro_list__", None)
                    if listed is not None:
                        router = handler.fn.__ferro_router__
                        refuse_filters_read_elsewhere(
                            listed,
                            router._dependency_query(handler, route.path_parameters),
                            f"GET {route.path}",
                        )

        app_config.on_startup = [
            *app_config.on_startup,
            check_lists,
            check_document,
            check_served,
        ]
        return app_config


def _answer_problem(request: Request[Any, Any, Any], problem: Problem) -> Response[Any]:
    """Answer a problem as its status and its body."""
    return Response(problem.body(), status_code=problem.status, media_type=PROBLEM_JSON)


def _problem_response(description: str) -> ResponseSpec:
    """An OpenAPI response whose content is a problem body alone."""
    return ResponseSpec(
        data_container=ProblemBody,
        description=description,
        media_type=PROBLEM_JSON,
        generate_examples=False,
    )


async def _in_route(
    router: "LitestarRouter",
    answer: Callable[[], Awaitable[Any]],
    *,
    child: "LitestarRouter | None" = None,
    child_name: str | None = None,
) -> Any:
    """Run a handler's answer in the router's session, refusing an unanswered problem.

    A sub-route passes its `child` router and its `child_name` in
    `children=`: it runs on the connection either router names, and the
    request needs a session when either router requires one.

    A list's unknown-query-parameter problem gains the fix for a parameter a
    guard reads, which the list cannot see.

    Whatever else entering the session or the answer raises, other than an
    HTTP exception or a body the model refused, is the server's to fix (a
    `require_session` or `using=` refusal, a context without a key the
    resource reads, row security SQLite does not apply), and Litestar answers
    it as a bare 500, so it is logged. A problem and a refused body are the
    client's, answered by `FerroPlugin`, which logs a refusal of a value the
    client did not send itself.
    """
    try:
        async with route_session(
            using=router.using
            if child is None
            else sub_route_using(router.using, child),
            # A refusal names the router whose using= the sub-route runs on.
            named_by=child_name if router.using is None else None,
            require_session=router.require_session
            or (child is not None and child.require_session),
        ):
            return await answer()
    except Problem as problem:
        if not _SERVED.get():
            raise _logged(
                RuntimeError(
                    f"A route answered a {problem.status} problem "
                    f"({problem.detail}), and this Litestar app has no "
                    "FerroPlugin to answer it. Fix it: "
                    "Litestar(..., plugins=[FerroPlugin()]), with FerroPlugin "
                    "imported from ferro.rest.litestar."
                ),
                problem,
            )
        if problem.type == UNKNOWN_QUERY_PARAMETER:
            raise Problem(
                problem.type,
                problem.title,
                problem.status,
                f"{problem.detail} {GUARD_READS}",
                problem.field,
            ) from None
        raise
    except (HTTPException, ValidationError):
        raise
    except Exception as refusal:
        _logged(refusal)
        raise


async def _no_context() -> dict[str, Any]:
    """The context of a router built with no `context=`."""
    return {}


def _provided(context: Callable[..., Any] | None) -> Provide:
    """The provider of a router's context, `{}` for none."""
    if context is None:
        return Provide(_no_context)
    # `sync_to_thread` on an async function warns.
    if is_async_callable(context):
        return Provide(context)
    return Provide(context, sync_to_thread=False)


def _list_parameters(
    resource: Resource[Any], taken: set[str]
) -> tuple[dict[str, str], dict[str, Any], dict[str, Any]]:
    """A list handler's query parameters: its filter arguments, their annotations and defaults.

    Each filter's argument reads its column's query parameter, and is
    renamed where Litestar reserves the column's name, as `state`, or one of
    the handler's other arguments, `taken`, has it.
    """
    filter_arguments = argument_names(
        resource.filter_columns, {*RESERVED_KWARGS, *taken, *LIST_PARAMETERS}
    )
    columns = resource.model.model_fields
    parameters = {
        **{
            arg: Annotated[
                columns[column].annotation | None, _query_parameter(arg, column)
            ]
            for arg, column in filter_arguments.items()
        },
        "sort": Annotated[str | None, Parameter()],
        "limit": Annotated[int, Parameter(ge=1, le=MAX_LIMIT)],
        "after": Annotated[str | None, Parameter()],
    }
    defaults = {
        **dict.fromkeys(filter_arguments),
        "sort": None,
        "limit": 50,
        "after": None,
    }
    return filter_arguments, parameters, defaults


def _provider_function(provider: Any) -> Any:
    """The function a router's dependency calls, given as the function or as `Provide` of it."""
    function = provider.dependency if isinstance(provider, Provide) else provider
    # `Provide(sync_function, sync_to_thread=True)` holds the function wrapped.
    return function.func if isinstance(function, AsyncCallable) else function


def _carried_dependencies(
    parent: Mapping[str, Any], child: "LitestarRouter", name: str
) -> dict[str, Any]:
    """The child router's dependencies a sub-route handler the parent owns provides.

    Litestar refuses a provider equal to one another layer of the handler
    already provides under another key, and resolves a key one way. So a
    key the parent provides with the same function, given as the function
    or as `Provide` of it, is left to the parent, which resolves it once
    for both sides, and so is the child's context when it is the parent's.
    Another child context is carried under `ferro_child_context`. Functions
    are compared with `==`, since each read of a method such as
    `auth.current_user` is a new bound method object, equal to the last.

    Raises:
        TypeError: The parent provides a key of the child's with another
            function, or the child's function under another key; it names
            the keys.
    """

    def label(key: str) -> str:
        return "its context=" if key == CONTEXT_ARGUMENT else f"the key {key!r}"

    parents = {key: _provider_function(given) for key, given in parent.items()}
    carried: dict[str, Any] = {}
    for key, provider in child.dependencies.items():
        function = _provider_function(provider)
        if key == CONTEXT_ARGUMENT:
            if child.context is None or parents[key] == function:
                continue
        elif key in parents:
            if parents[key] == function:
                continue
            raise TypeError(
                f"LitestarRouter(children={{{name!r}: ...}}): both routers provide "
                f"the dependency {key!r}, each with its own function, and a "
                f"sub-route resolves one key one way. Fix it: register one of "
                f"the two functions under another key, and name that key in the "
                f"functions that take it."
            )
        twin = next(
            (other for other, given in parents.items() if given == function), None
        )
        if twin is not None:
            shown = getattr(function, "__qualname__", repr(function))
            raise TypeError(
                f"LitestarRouter(children={{{name!r}: ...}}): this router provides "
                f"{shown} as {label(twin)} and the {name} router as {label(key)}, "
                f"and a sub-route resolves one function under one key. Fix it: "
                f"provide it under one key on both routers and name that key in "
                f"the functions that take it, or give one of the two a function "
                f"of its own that calls it."
            )
        carried[CHILD_CONTEXT_ARGUMENT if key == CONTEXT_ARGUMENT else key] = provider
    return carried


_PATH_TYPES: dict[type, str] = {
    int: "int",
    str: "str",
    float: "float",
    uuid.UUID: "uuid",
    decimal.Decimal: "decimal",
    # Before `date`, which `datetime` subclasses.
    datetime.datetime: "datetime",
    datetime.date: "date",
    datetime.time: "time",
    datetime.timedelta: "timedelta",
}
"""The Litestar path parameter type of each primary-key type, in the order a subclass is matched."""


def _query_parameter(argument: str, name: str) -> KwargDefinition:
    """Declare a handler argument that reads the query parameter `name`."""
    if argument == name:
        return Parameter()
    if QueryParameter is not None:
        return QueryParameter(name=name)
    return Parameter(query=name)


def _path_type(key_type: Any) -> str | None:
    """The Litestar path parameter type a primary key's type is or subclasses, or `None`.

    A subclass, such as a `StrEnum` key, is parsed as its base and converted
    to the key's own type by the handler's annotation.
    """
    if not isinstance(key_type, type):
        return None
    return next(
        (name for kind, name in _PATH_TYPES.items() if issubclass(key_type, kind)),
        None,
    )


class LitestarRouter(Router):
    """A Litestar `Router` that serves a resource's routes.

    It serves the routes the resource's `routes` names: `GET` at the
    router's path (`page`), a page of the resource's read DTO rows as
    [`Page`][ferro.rest.Page]; `GET /{<primary key>}` (`get`), one row;
    `POST` at the path (`create`), its body the resource's `create` DTO,
    answering 201 with the new row; `PATCH /{<primary key>}` (`update`), its
    body the resource's `update` DTO, answering the row it changed under a
    row lock; and `DELETE /{<primary key>}` (`delete`), answering 204. On
    SQLite, a transaction the app opens around a `PATCH` must be
    `transaction(immediate=True)`. A method the resource does not serve is
    Litestar's own 405. Every keyword is `Router`'s own and means what
    Litestar documents: `path` and `guards` apply to every handler, and
    Ferro derives no path or tag from the model. The list takes one query
    parameter per filter column of the resource, typed as the model types
    it, `sort`, `limit` (1 to 100, default 50) and `after`, the page cursor
    a previous page gave. Each handler runs in the request's current
    session, or opens its own on the connection `using=` names when none is
    open. A read handler opens no transaction; a write handler runs in one.

    `context=` is a function Litestar resolves as a dependency, by its own
    parameters, returning the dict each handler hands the resource, so a
    scoped resource reads the request's own rows. Access checks are the
    router's own `guards=`.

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
    problem bodies by [`FerroPlugin`][ferro.rest.litestar.FerroPlugin], and a
    body the model refuses as Litestar's own 400; list it once in the app's
    plugins. The [REST router guide](../guide/rest-router.md) shows a whole
    app.

    Examples:
        ```python {test=compile reason="needs a Litestar app and a connected model"}
        from litestar import Litestar

        from ferro.rest import Resource
        from ferro.rest.litestar import FerroPlugin, LitestarRouter

        articles = Resource(Article, read=ArticleCard)

        app = Litestar([LitestarRouter(articles, path="/articles")], plugins=[FerroPlugin()])
        ```
    """

    resource: Resource[Any]
    """The resource the router serves."""

    context: Callable[..., Any] | None
    """The function whose dict each handler hands the resource, or `None` for `{}`."""

    require_session: bool
    """Whether a request with no current session is refused."""

    using: str | None
    """The connection of a session the router opens, or `None` for the default one."""

    children: Mapping[str, "LitestarRouter"]
    """Each reverse or many-to-many relation served under a row, mapped to the router of its model."""

    def __init__(
        self,
        resource: Resource[Any],
        *,
        context: Callable[..., Any] | None = None,
        children: Mapping[str, "LitestarRouter"] | None = None,
        require_session: bool = False,
        using: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Build the router and the handlers its resource serves.

        Args:
            resource: The resource to serve.
            context: A function, async or sync, Litestar resolves as a
                dependency of each handler, its parameters Litestar
                dependencies, returning the dict of request values the
                resource reads, as `{"author_id": current_user.id}`. It is
                registered in the router's `dependencies` under the key
                `ferro_context`, beside any `dependencies=` given. Defaults to
                `None`: each handler hands the resource `{}`.
            children: A mapping from the name of a reverse relation of the
                resource's model to the `LitestarRouter` of the related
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
                Each sub-route handler carries the child router's `guards`
                and dependencies, leaving to this router a key it provides
                with the same function, and registers the child's context
                under the key `ferro_child_context` unless it is this
                router's own context function. A function the two routers
                provide under two keys is refused. Each sub-route needs a
                session when either router has `require_session=True`, and runs
                on the connection either router names with `using=`; two
                routers that name two connections are refused. Defaults to `None`, none.
            require_session: Refuse a request that reaches a handler with no
                current session. Defaults to `False`: the handler opens its own.
            using: The connection a session the router opens runs on.
                Defaults to `None`, the default connection. A request whose
                session is on another connection is refused.
            **kwargs: `Router`'s own keywords, `path` among them, passed to it
                unchanged.

        Raises:
            TypeError: The primary key's type is not one a Litestar path
                parameter takes, nor a subclass of one; it names the types
                it takes. Or the resource reads request values and
                no `context` is given; it names the keys to return. Or a
                `children` entry is not a `LitestarRouter`, names another
                connection with `using=` than this router names, names no reverse
                or many-to-many relation of the model, serves another model
                than the relation's, fills the relation's key column through its
                resource's `scope=` or `server_values=`, serves `create`
                with a write DTO that lists that column, is a many-to-many
                relation whose member path parameter has the name of this
                model's primary key, provides a
                dependency key this
                router provides with another function, or provides a
                function this router provides under another key; each
                names its fix. On a
                request, the session runs on SQLite and the resource's model,
                or one its read DTO nests, declares row security the
                resource does not scope; Litestar answers it as a 500.
            RuntimeError: On a request, `require_session` is true and no
                session is open; it names the per-request session recipe.
                Litestar answers it as a 500.
            ValueError: On a request, `using` names another connection than
                the request's session, or the context has no value for a key
                the resource reads. Litestar answers it as a 500.
        """
        if context is None and resource.context_keys:
            raise TypeError(
                context_refusal(
                    "LitestarRouter",
                    resource,
                    "a function Litestar resolves as a dependency, as `async def "
                    "context(current_user: NamedDependency[User]) -> dict: return "
                    "{keys}`",
                )
            )
        columns = {
            name: sub_route_column(LitestarRouter, resource, name, child, using=using)
            for name, child in (children or {}).items()
        }
        self.resource = resource
        self.context = context
        self.children = dict(children or {})
        self.require_session = require_session
        self.using = using
        self._dependency_queries: dict[Any, frozenset[str]] = {}
        read = resource.read
        key = resource.model.__ferro_pk__
        key_type = read.model_fields[key].annotation
        path_type = _path_type(key_type)
        if path_type is None:
            model = resource.model.__name__
            raise TypeError(
                f"LitestarRouter cannot serve {model}: its primary key {model}.{key} "
                f"is typed {getattr(key_type, '__name__', key_type)}, which no "
                "Litestar path parameter takes. Type the key as one of these or a "
                "subclass of one: "
                f"{', '.join(kind.__name__ for kind in _PATH_TYPES)}."
            )

        filter_arguments, list_parameters, list_defaults = _list_parameters(
            resource, {CONTEXT_ARGUMENT}
        )
        # Registered even with no context=, or the handlers' argument would
        # become a query parameter.
        kwargs["dependencies"] = {
            **(kwargs.get("dependencies") or {}),
            CONTEXT_ARGUMENT: _provided(context),
        }
        # A bare `dict` annotation warns that the dependency is inferred.
        context_parameter = {CONTEXT_ARGUMENT: NamedDependency[dict[str, Any]]}

        async def page(**values: Any) -> Any:
            request = values["request"]
            options = page_options(
                resource,
                filter_arguments,
                request.query_params,
                values,
                read_elsewhere=self._dependency_query(
                    request.scope["route_handler"], request.path_params
                ),
            )
            return await _in_route(
                self, lambda: resource.page(values[CONTEXT_ARGUMENT], **options)
            )

        with_parameters(
            page,
            {"request": Request[Any, Any, Any], **context_parameter, **list_parameters},
            Page[read],
            defaults=list_defaults,
        )

        async def one(**values: Any) -> Any:
            return await _in_route(
                self, lambda: resource.get(values[CONTEXT_ARGUMENT], values[key])
            )

        # The path parameter is named after the primary key, typed as the read DTO types it.
        with_parameters(
            one, {**context_parameter, key: Annotated[key_type, Parameter()]}, read
        )

        async def create(**values: Any) -> Any:
            return await _in_route(
                self, lambda: resource.create(values[CONTEXT_ARGUMENT], values["data"])
            )

        # A bare `data: <class>` warns that the body has no marker on Litestar 2.25.
        with_parameters(
            create,
            {
                **context_parameter,
                "data": Annotated[resource.create_dto, Body()],  # ty: ignore[invalid-type-form]
            },
            read,
        )

        async def change(**values: Any) -> Any:
            return await _in_route(
                self,
                lambda: resource.update(
                    values[CONTEXT_ARGUMENT], values[key], values["data"]
                ),
            )

        with_parameters(
            change,
            {
                **context_parameter,
                key: Annotated[key_type, Parameter()],
                "data": Annotated[resource.update_dto, Body()],  # ty: ignore[invalid-type-form]
            },
            read,
        )

        async def remove(**values: Any) -> None:
            await _in_route(
                self, lambda: resource.delete(values[CONTEXT_ARGUMENT], values[key])
            )

        with_parameters(
            remove, {**context_parameter, key: Annotated[key_type, Parameter()]}, None
        )
        # The app's startup check finds the router, and its resource, from here.
        for handler in (page, one, create, change, remove):
            setattr(handler, "__ferro_router__", self)
        # The list whose query parameters the app's startup check compares.
        setattr(page, "__ferro_list__", resource)
        item = f"/{{{key}:{path_type}}}"
        served = {
            "page": lambda: get(
                "/",
                responses={
                    422: _problem_response(
                        "A sort, query parameter or page cursor this list does not take"
                    )
                },
            )(page),
            "create": lambda: post(
                "/",
                status_code=201,
                responses={
                    409: _problem_response(
                        "Another row has a unique value, or a key names a row "
                        "that does not exist"
                    ),
                    422: _problem_response("A value the database refuses"),
                },
            )(create),
            "get": lambda: get(
                item, responses={404: _problem_response("No row has this key")}
            )(one),
            "update": lambda: patch(
                item,
                responses={
                    404: _problem_response("No row has this key"),
                    409: _problem_response(
                        "Another row has a unique value, or a key names a row "
                        "that does not exist"
                    ),
                    422: _problem_response("A value the database refuses"),
                },
            )(change),
            "delete": lambda: delete(
                item,
                status_code=204,
                responses={
                    404: _problem_response("No row has this key"),
                    409: _problem_response("Another row's key names this row"),
                },
            )(remove),
        }
        sub_routes = [
            handler
            for name, child in self.children.items()
            for handler in self._sub_routes(
                name, child, columns[name], item, kwargs["dependencies"]
            )
        ]
        super().__init__(
            route_handlers=[
                *(
                    handler()
                    for name, handler in served.items()
                    if name in resource.routes
                ),
                *sub_routes,
            ],
            **kwargs,
        )

    def _dependency_query(
        self, handler: Any, path_parameters: Iterable[str]
    ) -> frozenset[str]:
        """The query parameters a list handler's dependencies read, by the name a client sends.

        Litestar resolves a dependency the handler or another dependency
        takes, so each context the handler takes is followed through what it
        takes in turn, under every layer's dependencies, as Litestar's own
        kwargs model follows them. The handler's own filters, sort, limit and
        cursor are not among them. `handler` is the copy the app registered.
        """
        names = self._dependency_queries.get(handler)
        if names is None:
            dependencies = handler.resolve_dependencies()
            layered = handler.resolve_layered_parameters()
            names = frozenset(
                parameter.field_alias
                for key in handler.parsed_fn_signature.parameters
                if key in dependencies
                for parameter in KwargsModel.create_for_signature_model(
                    signature_model=dependencies[key].signature_model,
                    parsed_signature=handler.parsed_fn_signature,
                    dependencies=dependencies,
                    path_parameters=set(path_parameters),
                    layered_parameters=layered,
                ).expected_query_params
            )
            self._dependency_queries[handler] = names
        return names

    def _sub_routes(
        self,
        name: str,
        child: "LitestarRouter",
        column: str | None,
        item: str,
        provided: Mapping[str, Any],
    ) -> list[Any]:
        """The handlers serving the child resource under one parent row.

        For a reverse relation, `column` is the child's key column, and the
        child's page and create are served with it fixed to the path's key.
        For a many-to-many relation, `column` is `None`, and the child's page
        of the parent's members is served, with `PUT` and `DELETE` of one
        member when this router's resource serves `update`. Each handler
        reads the parent under this router's context and the child under the
        child router's. Litestar resolves guards and dependencies per layer
        and the handler belongs to this router, so it carries the child
        router's own guards and dependencies.
        """
        parent, resource = self.resource, child.resource
        key = parent.model.__ferro_pk__
        key_type = parent.read.model_fields[key].annotation
        dependencies = _carried_dependencies(provided, child, name)
        # The child reads the parent's context, or reads none.
        shares_parent_context = CHILD_CONTEXT_ARGUMENT not in dependencies
        contexts: dict[str, Any] = {CONTEXT_ARGUMENT: NamedDependency[dict[str, Any]]}
        if not shares_parent_context:
            contexts[CHILD_CONTEXT_ARGUMENT] = NamedDependency[dict[str, Any]]

        def child_context(values: Mapping[str, Any]) -> Any:
            if not shares_parent_context:
                return values[CHILD_CONTEXT_ARGUMENT]
            return {} if child.context is None else values[CONTEXT_ARGUMENT]

        def narrowed(pk: Any) -> dict[str, Any]:
            """The keyword that narrows the child's page to the parent row's."""
            if column is None:
                return {"member_of": (parent.model, name, pk)}
            return {"fixed": {column: pk}}

        async def under_parent(
            values: Mapping[str, Any],
            answer: Callable[[Any], Awaitable[Any]],
        ) -> Any:
            async def answered() -> Any:
                await parent.get(values[CONTEXT_ARGUMENT], values[key])
                return await answer(values[key])

            return await _in_route(self, answered, child=child, child_name=name)

        path = f"{item}/{name}"
        missing_parent = _problem_response(
            f"No {parent.model.__name__} row this router serves has this key"
        )
        handlers: list[Any] = []
        if "page" in resource.routes:
            filter_arguments, list_parameters, list_defaults = _list_parameters(
                resource, {key, *contexts}
            )

            async def page(**values: Any) -> Any:
                request = values["request"]
                options = page_options(
                    resource,
                    filter_arguments,
                    request.query_params,
                    values,
                    read_elsewhere=self._dependency_query(
                        request.scope["route_handler"], request.path_params
                    ),
                )
                return await under_parent(
                    values,
                    lambda pk: resource.page(
                        child_context(values), **options, **narrowed(pk)
                    ),
                )

            with_parameters(
                page,
                {
                    "request": Request[Any, Any, Any],
                    **contexts,
                    key: Annotated[key_type, Parameter()],
                    **list_parameters,
                },
                Page[resource.read],
                defaults=list_defaults,
            )
            setattr(page, "__ferro_router__", self)
            setattr(page, "__ferro_list__", resource)
            handlers.append(
                get(
                    path,
                    guards=list(child.guards),
                    dependencies=dependencies,
                    responses={
                        404: missing_parent,
                        422: _problem_response(
                            "A sort, query parameter or page cursor this list "
                            "does not take"
                        ),
                    },
                )(page)
            )
        if column is not None and "create" in resource.routes:

            async def create(**values: Any) -> Any:
                return await under_parent(
                    values,
                    lambda pk: resource.create(
                        child_context(values), values["data"], fixed={column: pk}
                    ),
                )

            with_parameters(
                create,
                {
                    **contexts,
                    key: Annotated[key_type, Parameter()],
                    "data": Annotated[resource.create_dto, Body()],  # ty: ignore[invalid-type-form]
                },
                resource.read,
            )
            setattr(create, "__ferro_router__", self)
            handlers.append(
                post(
                    path,
                    status_code=201,
                    guards=list(child.guards),
                    dependencies=dependencies,
                    responses={
                        404: missing_parent,
                        409: _problem_response(
                            "Another row has a unique value, or a key names a row "
                            "that does not exist"
                        ),
                        422: _problem_response("A value the database refuses"),
                    },
                )(create)
            )
        if column is None and "update" in parent.routes:
            handlers.extend(
                self._membership_routes(
                    name, child, path, contexts, child_context, dependencies
                )
            )
        return handlers

    def _membership_routes(
        self,
        name: str,
        child: "LitestarRouter",
        path: str,
        contexts: Mapping[str, Any],
        child_context: Callable[[Mapping[str, Any]], Any],
        dependencies: Mapping[str, Any],
    ) -> list[Any]:
        """The `PUT` and `DELETE` handlers adding and removing one member of a many-to-many relation."""
        parent, resource = self.resource, child.resource
        key = parent.model.__ferro_pk__
        key_type = parent.read.model_fields[key].annotation
        member = member_parameter(resource)
        member_type = resource.read.model_fields[resource.model.__ferro_pk__].annotation
        missing_either = _problem_response(
            f"No {parent.model.__name__} row this router serves, or no "
            f"{resource.model.__name__} row the {name} router serves, has this key"
        )

        def membership(change: Callable[..., Awaitable[None]]) -> Any:
            async def handler(**values: Any) -> None:
                await _in_route(
                    self,
                    child=child,
                    child_name=name,
                    answer=lambda: change(
                        parent,
                        name,
                        resource,
                        owner_context=values[CONTEXT_ARGUMENT],
                        owner_pk=values[key],
                        child_context=child_context(values),
                        child_pk=values[member],
                    ),
                )

            with_parameters(
                handler,
                {
                    **contexts,
                    key: Annotated[key_type, Parameter()],
                    member: Annotated[member_type, Parameter()],
                },
                None,
            )
            setattr(handler, "__ferro_router__", self)
            # Litestar names an operation after its function, so the two differ.
            handler.__name__ = handler.__qualname__ = change.__name__  # ty: ignore[unresolved-attribute]
            return handler

        return [
            method(
                f"{path}/{{{member}:{_path_type(member_type)}}}",
                status_code=204,
                guards=list(child.guards),
                dependencies=dependencies,
                responses={404: missing_either},
            )(membership(change))
            for method, change in ((put, add_member), (delete, remove_member))
        ]
