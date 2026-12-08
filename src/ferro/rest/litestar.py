"""Register Ferro on a Litestar app whose hand-written handlers take model inputs.

Install it with `pip install "ferro-orm[litestar]"`, then list
[`FerroPlugin`][ferro.rest.litestar.FerroPlugin] once in the app's plugins.
"""

import copy
import functools
import logging
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import Any

from pydantic import TypeAdapter, ValidationError
from pydantic_core import ErrorDetails

try:
    from litestar import Request, Response

    # Private to Litestar: the error its own Pydantic decoder raises, which it
    # answers as its 400 for a body (litestar/_signature/model.py,
    # `parse_values_from_connection_kwargs`).
    from litestar._signature.types import ExtendedMsgSpecValidationError
    from litestar.config.app import AppConfig
    from litestar.datastructures import URL
    from litestar.exceptions import (
        HTTPException,
        ImproperlyConfiguredException,
        ValidationException,
    )
    from litestar.exceptions.responses import (
        create_debug_response,
        create_exception_response,
    )
    from litestar.openapi.spec import Reference, Schema
    from litestar.params import KwargDefinition
    from litestar.plugins import InitPlugin, OpenAPISchemaPlugin
    from litestar.types import ASGIApp, Empty, Receive, Scope, Send
    from litestar.typing import FieldDefinition
    from litestar.utils.scope.state import ScopeState
except ImportError as missing:
    raise ImportError(
        'ferro.rest.litestar needs Litestar. Install it with: pip install "ferro-orm[litestar]"'
    ) from missing

from ferro.model_input import (
    _ModelBody,
    _ModelBodyMeta,
    _refuse_without_ferro_plugin,
    refused_by_model_input,
    sent_key,
)
from ferro.reader import ModelReader
from ferro.rest._openapi import (
    _relinked,
    clash_message,
    input_components,
    owner_of_body,
    owner_of_nested,
)

__all__ = ["FerroPlugin"]

_PREFIX = "#/components/schemas/"
_SERVED: ContextVar[bool] = ContextVar("ferro_rest_litestar_served", default=False)
"""Set while a request runs under an app that lists `FerroPlugin`."""

_logger = logging.getLogger("ferro.rest")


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


def _entry(error: ErrorDetails) -> dict[str, str]:
    """One error as an entry of Litestar's 400, as its signature model writes it."""
    # Litestar keeps a message up to its first " - ".
    entry = {"message": error["msg"].split(" - ", maxsplit=1)[0]}
    if error["loc"]:
        entry["key"] = ".".join(str(part) for part in error["loc"])
    return entry


def _sent_body(request: Request[Any, Any, Any]) -> Any:
    """The JSON body Litestar decoded for the handler's `data`, or `{}` when none was."""
    # Read from the connection state, where `Request.json` keeps what it
    # decoded (litestar/connection/request.py): an exception handler is called
    # synchronously and cannot await the body.
    sent = ScopeState.from_scope(request.scope).json
    return {} if sent is Empty else sent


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


def _reader_components(reader: type[ModelReader[Any]]) -> dict[str, dict[str, Any]]:
    """The OpenAPI components of a reader's response, nested definitions as `<Name>-Out`."""
    schema = reader.model_json_schema(mode="serialization")
    defs = schema.pop("$defs", {})
    refs = {f"#/$defs/{name}": f"{_PREFIX}{name}-Out" for name in defs}
    components = {reader.dto_name: _relinked(schema, refs)}
    for name, nested in defs.items():
        components[f"{name}-Out"] = {**_relinked(nested, refs), "title": f"{name}-Out"}
    return components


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
        cls = field_definition.annotation
        if _is_model_input(cls):
            components = input_components(cls)
            top = owner_of_body(cls)
        else:
            components = _reader_components(cls)
            top = f"the response of the reader {cls.dto_name}"
        registry = schema_creator.schema_registry
        name = cls.dto_name
        for component, made in components.items():
            if component != name:
                # A DTO's name is an identifier, so only a nested name holds "-".
                nested = owner_of_nested(component.rsplit("-", 1)[0], top)
                _register(registry, component, made, nested)
        return _register(registry, name, components[name], top)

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
            model_input = refused_by_model_input(error)
            if model_input is None:
                # Not Ferro's: the answer the app gives without the plugin.
                return _answer_as_litestar(request, error, handlers)
            errors = error.errors(include_url=False)
            placed = [_as_sent(e, model_input, _sent_body(request)) for e in errors]
            servers = [e for e, at in zip(errors, placed) if at is None]
            if servers:
                keys = ", ".join(dict.fromkeys(str(e["loc"][0]) for e in servers))
                message = (
                    f"{model_input.dto_model.__name__} refused values the client did "
                    f"not send, at {keys}, so they came from the server. Ferro answers "
                    "this as a server error rather than show them to the client in a "
                    f"400. Fix the server values passed to {model_input.__name__}"
                    ".create_instance()."
                )
                _logger.error(message, exc_info=error)
                failed = RuntimeError(message)
                failed.__cause__ = error
                return _answer_as_litestar(request, failed, handlers)
            path = URL.from_components(path=request.url.path, query=request.url.query)
            refused = ValidationException(
                detail=f"Validation failed for {request.method} {path}",
                extra=[_entry(at) for at in placed if at is not None],
            )
            return _answer_as_litestar(request, refused, handlers)

        app_config.exception_handlers = {  # ty: ignore[invalid-assignment]
            **app_config.exception_handlers,
            ValidationError: answer,
        }
        app_config.middleware = [_served, *app_config.middleware]

        def check_document(app: Any) -> None:
            """Build the OpenAPI document once, so a schema-name clash stops the app."""
            if app.openapi_config is not None:
                app.openapi_schema.to_schema()

        app_config.on_startup = [*app_config.on_startup, check_document]
        return app_config
