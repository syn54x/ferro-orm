"""PROTOTYPE (throwaway, #1104): register Ferro once on a Litestar app, plugin-only.

A handler takes the DTO class itself, `data: ArticleCreate` (or
`data: JSONBody[ArticleCreate]`). `FerroPlugin()`:

- a type decoder that runs the key check, refusing when the request does not
  run under an app with the plugin (Litestar sets the decoder on the class
  itself, so another app would otherwise reuse it);
- an exception handler that answers a model input's refusal as Litestar's own
  400 and hands every other error to what the app had;
- an OpenAPI schema plugin that documents a body from `ferro.rest._openapi`
  (`-In`) and a reader with `-Out` nested definitions, through the registry of
  each document build, refusing a clash with the one clash message;
- a startup hook that builds the document, so a clash stops the app.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import dataclass, fields
from typing import Any

from litestar import Request, Response
from litestar._signature.types import ExtendedMsgSpecValidationError
from litestar.config.app import AppConfig
from litestar.exceptions import ImproperlyConfiguredException, ValidationException
from litestar.exceptions.responses import create_exception_response
from litestar.openapi.spec import Reference, Schema
from litestar.openapi.spec.base import _normalize_key
from litestar.params import KwargDefinition
from litestar.plugins import InitPlugin, OpenAPISchemaPlugin
from litestar.typing import FieldDefinition
from pydantic import TypeAdapter, ValidationError

from ferro.model_input import ModelInput, refuse_without_ferro_plugin
from ferro.rest import raised_by_model_input
from ferro.rest._openapi import clash_message, input_components, owner_of_body, owner_of_nested

_SCHEMA_FIELDS = {_normalize_key(f.name): f.name for f in fields(Schema)}
_PREFIX = "#/components/schemas/"
_SERVED = ContextVar("ferro_rest_litestar_served", default=False)


def _is_model_input(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, ModelInput)


def _is_reader(annotation: Any) -> bool:
    return isinstance(annotation, type) and getattr(annotation, "__ferro_reader__", False)


def _decode(annotation: type, value: Any) -> Any:
    if not _SERVED.get():
        refuse_without_ferro_plugin(annotation)
    try:
        return TypeAdapter(annotation).validate_python(value)
    except ValidationError as error:  # as Litestar's own pydantic decoder raises it
        raise ExtendedMsgSpecValidationError(errors=error.errors(include_input=True)) from error


def _rename(node: Any, refs: dict[str, str]) -> Any:
    if isinstance(node, dict):
        return {
            k: refs.get(v, v)
            if k == "$ref"
            else ({m: refs.get(r, r) for m, r in v.items()} if k == "mapping" else _rename(v, refs))
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_rename(v, refs) for v in node]
    return node


def _reader_components(reader: type) -> dict[str, dict[str, Any]]:
    schema = json.loads(json.dumps(reader.model_json_schema(mode="serialization")))
    defs = schema.pop("$defs", {})
    refs = {f"#/$defs/{d}": f"{_PREFIX}{d}-Out" for d in defs}
    out = {reader.__name__: _rename(schema, refs)}
    for d, body in defs.items():
        out[f"{d}-Out"] = {**_rename(body, refs), "title": f"{d}-Out"}
    return out


@dataclass
class _FerroReference(Reference):
    """A reference to a Ferro component; serialising it refuses a name clash."""

    name: str = ""
    owner: str = ""
    registry: Any = None

    def to_schema(self) -> dict[str, Any]:
        group = self.registry._model_name_groups.get(self.name, [])
        others = [".".join(r.key) for r in group if r.key != (self.name,)]
        if others or self.ref != f"{_PREFIX}{self.name}":
            raise ImproperlyConfiguredException(
                clash_message(self.name, self.owner, f"the class {others[0]}")
            )
        return {"$ref": self.ref}


def _register(registry: Any, name: str, raw: dict[str, Any], owner: str) -> Reference:
    owners = registry.__dict__.setdefault("_ferro_owners", {})
    raws = registry.__dict__.setdefault("_ferro_raws", {})
    field = FieldDefinition.from_annotation(
        dict, kwarg_definition=KwargDefinition(schema_component_key=name)
    )
    found = registry.get_reference_for_field_definition(field)
    if found is not None:
        registered = registry.from_reference(found)
        if raws.get(name) != raw:
            raise ImproperlyConfiguredException(clash_message(name, owners[name], owner))
    else:
        schema = registry.get_schema_for_field_definition(field)
        for key, value in raw.items():
            setattr(schema, _SCHEMA_FIELDS[key], value)
        registered = registry.from_reference(registry.get_reference_for_field_definition(field))
        owners[name], raws[name] = owner, raw
    reference = _FerroReference(
        ref=f"{_PREFIX}{name}", name=name, owner=owners[name], registry=registry
    )
    registered.references.append(reference)
    registry._schema_reference_map[id(reference)] = registered
    return reference


def _as_litestar_400(request: Request, error: ValidationError) -> ValidationException:
    return ValidationException(
        detail=f"Validation failed for {request.method} {request.url.path}",
        extra=[
            {"message": e["msg"], "key": ".".join(str(part) for part in e["loc"])}
            for e in error.errors(include_url=False)
        ],
    )


class FerroPlugin(InitPlugin, OpenAPISchemaPlugin):
    """PROTOTYPE: decode, document and refuse a Ferro body; register once per app."""

    @staticmethod
    def is_plugin_supported_type(value: Any) -> bool:
        return _is_model_input(value) or _is_reader(value)

    def to_openapi_schema(self, field_definition: FieldDefinition, schema_creator: Any) -> Any:
        cls = field_definition.annotation
        registry = schema_creator.schema_registry
        if _is_model_input(cls):
            components, top = input_components(cls), owner_of_body(cls)
        else:
            components, top = _reader_components(cls), f"the response of the reader {cls.__name__}"
        name = cls.__name__
        for component, raw in components.items():
            if component != name:
                _register(registry, component, raw, owner_of_nested(component.rsplit("-", 1)[0], top))
        return _register(registry, name, components[name], top)

    def on_app_init(self, app_config: AppConfig) -> AppConfig:
        app_config.type_decoders = [(_is_model_input, _decode), *(app_config.type_decoders or [])]
        original = dict(app_config.exception_handlers)

        def handle(request: Request, error: Exception) -> Response:
            if isinstance(error, ValidationError) and raised_by_model_input(error):
                return create_exception_response(request, _as_litestar_400(request, error))
            for key in (*type(error).__mro__, 500):
                if key in original:
                    return original[key](request, error)
            return create_exception_response(request, error)

        app_config.exception_handlers = {**original, ValidationError: handle}

        def served(app: Any) -> Any:
            async def middleware(scope: Any, receive: Any, send: Any) -> None:
                token = _SERVED.set(True)
                try:
                    await app(scope, receive, send)
                finally:
                    _SERVED.reset(token)

            return middleware

        app_config.middleware = [served, *app_config.middleware]

        def check_document(app: Any) -> None:
            if app.openapi_config is not None:
                app.openapi_schema.to_schema()

        app_config.on_startup = [*app_config.on_startup, check_document]
        return app_config
