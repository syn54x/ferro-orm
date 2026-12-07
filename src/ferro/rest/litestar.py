"""PROTOTYPE (throwaway, Epic #1074): register Ferro once on a Litestar app.

Litestar decodes a handler's `data` through msgspec, which knows no class with
a Pydantic core schema, and documents only types a schema plugin claims. So a
`ModelInput` body needs this plugin on the app: a type decoder that runs the
key check, a schema plugin that documents the body, and an exception handler
that answers a model `ValidationError` as Litestar's own 400.
"""

from __future__ import annotations

import json
from dataclasses import fields
from typing import Any

from litestar import Request, Response
from litestar._signature.types import ExtendedMsgSpecValidationError
from litestar.config.app import AppConfig
from litestar.exceptions import ValidationException
from litestar.exceptions.responses import create_exception_response
from litestar.openapi.spec import Reference, Schema
from litestar.openapi.spec.base import _normalize_key
from litestar.params import KwargDefinition
from litestar.plugins import InitPlugin, OpenAPISchemaPlugin
from litestar.typing import FieldDefinition
from pydantic import TypeAdapter, ValidationError

from ferro.model_input import ModelInput

_SCHEMA_FIELDS = {_normalize_key(f.name): f.name for f in fields(Schema)}


def _is_model_input(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, ModelInput)


def _decode(annotation: type, value: Any) -> Any:
    try:
        return TypeAdapter(annotation).validate_python(value)
    except ValidationError as error:
        # Litestar marks an error as the body's when its key starts with "data".
        raise ExtendedMsgSpecValidationError(
            errors=[
                {**e, "loc": ("data", *e["loc"])}
                for e in error.errors(include_url=False)
            ]
        ) from error


def _register(registry: Any, name: str, raw: dict[str, Any]) -> Reference:
    field = FieldDefinition.from_annotation(
        dict, kwarg_definition=KwargDefinition(schema_component_key=name)
    )
    if registry.get_reference_for_field_definition(field) is None:
        schema = registry.get_schema_for_field_definition(field)
        for key, value in raw.items():
            setattr(schema, _SCHEMA_FIELDS[key], value)
    return registry.get_reference_for_field_definition(field)


class FerroPlugin(InitPlugin, OpenAPISchemaPlugin):
    """Decode, document and refuse a `ModelInput` body."""

    @staticmethod
    def is_plugin_supported_type(value: Any) -> bool:
        return _is_model_input(value)

    def to_openapi_schema(
        self, field_definition: FieldDefinition, schema_creator: Any
    ) -> Any:
        adapter = TypeAdapter(field_definition.annotation)
        raw = adapter.json_schema(ref_template="#/components/schemas/{model}")
        raw = json.loads(json.dumps(raw))
        registry = schema_creator.schema_registry
        for name, definition in raw.pop("$defs", {}).items():
            _register(registry, name, definition)
        return _register(registry, field_definition.annotation.__name__, raw)

    def on_app_init(self, app_config: AppConfig) -> AppConfig:
        app_config.type_decoders = [
            (_is_model_input, _decode),
            *(app_config.type_decoders or []),
        ]

        def refused(request: Request, error: Exception) -> Response:
            assert isinstance(error, ValidationError)
            return create_exception_response(
                request,
                ValidationException(
                    detail=f"Validation failed for {request.method} {request.url.path}",
                    extra=[
                        {
                            "message": e["msg"],
                            "key": ".".join(str(part) for part in e["loc"]),
                            "source": "body",
                        }
                        for e in error.errors(include_url=False)
                    ],
                ),
            )

        app_config.exception_handlers = {
            **app_config.exception_handlers,
            ValidationError: refused,
        }
        return app_config
