"""PROTOTYPE (throwaway, #1104): a DTO class Ferro supplies, on Litestar's DTO layer.

`FerroDTO.of(model_input)` is a data DTO whose decode hands the handler the
model input's `InputData`; `FerroDTO.of(reader)` is a return DTO that dumps a
reader row with no validation. Each registers its schema through the schema
registry Litestar hands `create_openapi_schema`, so every rebuild of the
document (a later `app.register`) registers it again.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from dataclasses import dataclass, fields
from typing import Any, ClassVar

from litestar.dto import AbstractDTO, DTOConfig
from litestar.exceptions import ImproperlyConfiguredException, ValidationException
from litestar.openapi.spec import Reference, Schema
from litestar.openapi.spec.base import _normalize_key
from litestar.params import KwargDefinition
from litestar.typing import FieldDefinition
from pydantic import ValidationError

from ferro.model_input import ModelInput

_SCHEMA_FIELDS = {_normalize_key(f.name): f.name for f in fields(Schema)}


@dataclass
class _NamedReference(Reference):
    """A reference that refuses to be renamed: Litestar renames on a name clash."""

    name: str = ""

    def to_schema(self) -> dict[str, Any]:
        if self.ref != f"#/components/schemas/{self.name}":
            raise ImproperlyConfiguredException(
                f"Two different schemas are named {self.name!r} in the OpenAPI "
                "document. Rename the DTO or the other class."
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
    reference = _NamedReference(ref=f"#/components/schemas/{name}", name=name)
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
        try:
            return self._source.accept(value)
        except ValidationError as error:
            connection = self.asgi_connection
            raise ValidationException(
                detail=f"Validation failed for {connection.method} {connection.url.path}",
                extra=[
                    {
                        "message": e["msg"],
                        "key": ".".join(str(part) for part in e["loc"]),
                    }
                    for e in error.errors(include_url=False)
                ],
            ) from error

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
