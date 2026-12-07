"""PROTOTYPE (throwaway, #1104): a DTO class Ferro supplies, on Litestar's DTO layer.

`FerroDTO.of(model_input)` is a data DTO whose decode hands the handler the
model input's `InputData`; `FerroDTO.of(reader)` is a return DTO that dumps a
reader row with no validation. Each registers its schema through the schema
registry Litestar hands `create_openapi_schema`, so every rebuild of the
document (a later `app.register`) registers it again.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Generator
from dataclasses import dataclass, fields
from typing import Any, ClassVar

from litestar import Request, Response
from litestar.config.app import AppConfig
from litestar.dto import AbstractDTO, DTOConfig
from litestar.exceptions.responses import create_exception_response
from litestar.plugins import InitPlugin
from litestar.exceptions import ImproperlyConfiguredException, ValidationException
from litestar.openapi.spec import Reference, Schema
from litestar.openapi.spec.base import _normalize_key
from litestar.params import KwargDefinition
from litestar.typing import FieldDefinition
from pydantic import ValidationError

from ferro.model_input import ModelInput

_SCHEMA_FIELDS = {_normalize_key(f.name): f.name for f in fields(Schema)}


def _as_litestar_400(connection: Any, error: ValidationError) -> ValidationException:
    return ValidationException(
        detail=f"Validation failed for {connection.method} {connection.url.path}",
        extra=[
            {"message": e["msg"], "key": ".".join(str(part) for part in e["loc"])}
            for e in error.errors(include_url=False)
        ],
    )


@dataclass
class _NamedReference(Reference):
    """A reference to a Ferro component; serialising it refuses a name clash."""

    name: str = ""
    registry: Any = None

    def to_schema(self) -> dict[str, Any]:
        group = self.registry._model_name_groups.get(self.name, [])
        others = [".".join(r.key) for r in group if r.key != (self.name,)]
        if others or self.ref != f"#/components/schemas/{self.name}":
            raise ImproperlyConfiguredException(
                f"Two schemas are named {self.name!r} in the OpenAPI document: "
                f"Ferro's DTO {self.name} and the class {', '.join(others)}. "
                "Rename the DTO or the class."
            )
        return {"$ref": self.ref}


def _rewrite(raw: Any, suffix: str) -> Any:
    text = json.dumps(raw).replace('"#/$defs/', '"#/components/schemas/')
    # Every nested definition gets the suffix: `Card` -> `Card-In`.
    out = json.loads(text)

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {
                k: (f"{v}{suffix}" if k == "$ref" and v.startswith("#/components/schemas/") else walk(v))
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(out)


def _register(registry: Any, name: str, raw: dict[str, Any]) -> Reference:
    field = FieldDefinition.from_annotation(
        dict, kwarg_definition=KwargDefinition(schema_component_key=name)
    )
    found = registry.get_reference_for_field_definition(field)
    if found is not None:
        registered = registry.from_reference(found)
        if registered.schema.to_schema() != raw:
            raise ImproperlyConfiguredException(
                f"Two different schemas are named {name!r} in the OpenAPI document."
            )
    else:
        schema = registry.get_schema_for_field_definition(field)
        for key, value in raw.items():
            setattr(schema, _SCHEMA_FIELDS[key], value)
        registered = registry.from_reference(registry.get_reference_for_field_definition(field))
    reference = _NamedReference(
        ref=f"#/components/schemas/{name}", name=name, registry=registry
    )
    registered.references.append(reference)
    registry._schema_reference_map[id(reference)] = registered
    return reference


class FerroDTO(AbstractDTO[Any]):
    """PROTOTYPE: Litestar DTO over a Ferro model input or model reader."""

    config: ClassVar[DTOConfig] = DTOConfig()
    _source: ClassVar[Any] = None

    @classmethod
    def of(cls, source: Any) -> type[FerroDTO]:
        model = source.model if isinstance(source, ModelInput) else source
        name = source.name if isinstance(source, ModelInput) else source.__name__
        return type(
            f"FerroDTO[{name}]",
            (cls,),
            {"_source": source, "model_type": model, "config": DTOConfig()},
        )

    @classmethod
    def generate_field_definitions(cls, model_type: type[Any]) -> Generator[Any, None, None]:
        yield from ()

    @classmethod
    def detect_nested_field(cls, field_definition: FieldDefinition) -> bool:
        return False

    @classmethod
    def create_for_field_definition(
        cls, field_definition: FieldDefinition, handler_id: str, backend_cls: Any = None
    ) -> None:
        return None

    def decode_bytes(self, value: bytes) -> Any:
        connection = self.asgi_connection
        try:
            connection.app.plugins.get(FerroPlugin)
        except KeyError:
            # shortcut: refused at the first request, since no Litestar hook gives a DTO the app at startup.
            message = (
                f"{type(self).__name__} needs FerroPlugin on the app. Fix it: "
                "Litestar(..., plugins=[FerroPlugin()]), with FerroPlugin "
                "imported from ferro.rest.litestar."
            )
            logging.getLogger("ferro.rest").error(message)
            raise ImproperlyConfiguredException(message) from None
        try:
            return self._source.accept(value)
        except ValidationError as error:
            raise _as_litestar_400(connection, error) from error

    def decode_builtins(self, value: dict[str, Any]) -> Any:
        return self.decode_bytes(json.dumps(value).encode())

    def data_to_encodable_type(self, data: Any) -> Any:
        if isinstance(data, list):
            return [row.model_dump(mode="json") for row in data]
        return data.model_dump(mode="json")

    @classmethod
    def create_openapi_schema(
        cls, field_definition: FieldDefinition, handler_id: str, schema_creator: Any
    ) -> Reference | Schema:
        registry = schema_creator.schema_registry
        if isinstance(cls._source, ModelInput):
            raw, name, suffix = cls._source.json_schema(), cls._source.name, "-In"
        else:
            raw = cls._source.model_json_schema(mode="serialization")
            name, suffix = cls._source.__name__, "-Out"
        raw = _rewrite(raw, suffix)
        for def_name, definition in raw.pop("$defs", {}).items():
            component = f"{def_name}{suffix}"
            _register(registry, component, {**definition, "title": component})
        return _register(registry, name, raw)


class FerroPlugin(InitPlugin):
    """PROTOTYPE: register Ferro once per app.

    Maps a `ValidationError` raised in a route whose data DTO is a `FerroDTO`
    (a bad value from `create_instance` / `update_instance`) to Litestar's 400,
    leaves every other route's errors as they were, and builds the OpenAPI
    document at startup so a schema-name clash refuses to start the app.
    """

    def on_app_init(self, app_config: AppConfig) -> AppConfig:
        original = dict(app_config.exception_handlers)

        def handle(request: Request, exc: Exception) -> Response:
            dto = request.route_handler.resolve_data_dto()
            if isinstance(exc, ValidationError) and dto and issubclass(dto, FerroDTO):
                return create_exception_response(request, _as_litestar_400(request, exc))
            for key in (*type(exc).__mro__, 500):
                if key in original:
                    return original[key](request, exc)
            return create_exception_response(request, exc)

        app_config.exception_handlers = {**original, ValidationError: handle}

        def check_document(app: Any) -> None:
            if app.openapi_config is not None:
                app.openapi_schema.to_schema()

        app_config.on_startup = [*app_config.on_startup, check_document]
        return app_config
