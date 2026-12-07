"""PROTOTYPE (throwaway, #1103): a model input's JSON schema as OpenAPI components.

Imports no web framework. One place names nested input definitions `<Name>-In`
and words the one schema-name clash message.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from pydantic import TypeAdapter

_PREFIX = "#/components/schemas/"


def _walk(node: Any, refs: dict[str, str]) -> Any:
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key == "$ref" and value in refs:
                out[key] = refs[value]
            elif key == "mapping" and isinstance(value, dict):
                out[key] = {k: refs.get(v, v) for k, v in value.items()}
            else:
                out[key] = _walk(value, refs)
        return out
    if isinstance(node, list):
        return [_walk(value, refs) for value in node]
    return node


def _name(model_input: type) -> str:
    return getattr(model_input, "dto_name", model_input.__name__)


def _model(model_input: type) -> type:
    return getattr(model_input, "dto_model", None) or model_input.__ferro_model__


def input_components(model_input: type) -> dict[str, dict[str, Any]]:
    schema = json.loads(json.dumps(TypeAdapter(model_input).json_schema()))
    defs = schema.pop("$defs", {})
    refs = {f"#/$defs/{d}": f"{_PREFIX}{d}-In" for d in defs}
    components = {_name(model_input): _walk(schema, refs)}
    for d, body in defs.items():
        components[f"{d}-In"] = {**_walk(body, refs), "title": f"{d}-In"}
    return components


def owner_of_body(model_input: type) -> str:
    return f"the body of the DTO {_name(model_input)} on {_model(model_input).__name__}"


def owner_of_nested(class_name: str, within: str) -> str:
    return f"the class {class_name} nested in {within}"


def owner_of_class(cls: type) -> str:
    return f"the class {cls.__module__}.{cls.__qualname__}"


def clash_message(name: str, first: str, second: str) -> str:
    return (
        f"The OpenAPI schema name {name!r} belongs to two different schemas: {first}, "
        f"and {second}. Rename one of them: a DTO in its model's __ferro_dtos__, "
        "a class where it is defined."
    )


class SchemaNameClash(Exception):
    def __init__(self, name: str, first: str, second: str) -> None:
        super().__init__(clash_message(name, first, second))
        self.name, self.first, self.second = name, first, second


def collect_input_components(model_inputs: Iterable[type]) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    owners: dict[str, str] = {}
    for model_input in model_inputs:
        body = owner_of_body(model_input)
        for name, schema in input_components(model_input).items():
            owner = body if name == _name(model_input) else owner_of_nested(name[:-3], body)
            if name in merged and merged[name] != schema:
                raise SchemaNameClash(name, owners[name], owner)
            merged.setdefault(name, schema)
            owners.setdefault(name, owner)
    return merged
