"""Prototype for Assumption A3 of Epic #1074: a model input and the InputData it binds.

Throwaway: no alias rule, no JSON-mode create, no schema, no partial update.
It holds only what the claim needs: one `accept(raw)` that returns one
`InputData` whose methods carry Litestar's names.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError


class InputData:
    """A body bound to a model input, after the key check."""

    def __init__(self, model_input: ModelInput, values: dict[str, Any]) -> None:
        self._input = model_input
        self._values = values

    def as_builtins(self) -> dict[str, Any]:
        return dict(self._values)

    def create_instance(self, **server_values: Any) -> Any:
        if self._input.kind != "write":
            raise TypeError(
                f"{self._input.name} is an update DTO: apply its body to a fetched "
                "row with update_instance(row)."
            )
        return self._input.model(**self._values, **server_values)

    def update_instance(self, row: Any) -> dict[str, Any]:
        if self._input.kind != "update":
            raise TypeError(
                f"{self._input.name} is a write DTO: build a new row with "
                "create_instance(**server_values)."
            )
        for name, value in self._values.items():
            setattr(row, name, value)
        return dict(self._values)


class ModelInput:
    """The resolved form of a write or update DTO: the keys a client may send."""

    def __init__(self, model: type, kind: str, fields: tuple[str, ...]) -> None:
        self.model = model
        self.kind = kind
        self.fields = frozenset(fields)
        self.name = f"{model.__name__}{'Create' if kind == 'write' else 'Update'}"

    def json_schema(self) -> dict[str, Any]:
        # stub of #1101 / #1102's cut: listed properties, required only on a write
        schema = self.model.model_json_schema()
        schema["properties"] = {
            key: value for key, value in schema["properties"].items() if key in self.fields
        }
        required = [key for key in schema.get("required", []) if key in self.fields]
        schema.pop("required", None)
        if self.kind == "write" and required:
            schema["required"] = required
        schema["title"] = self.name
        return schema

    def accept(self, raw: Mapping[str, Any] | bytes) -> InputData:
        values = dict(json.loads(raw) if isinstance(raw, bytes) else raw)
        extra = [key for key in values if key not in self.fields]
        if extra:
            raise ValidationError.from_exception_data(
                self.name,
                [
                    {"type": "extra_forbidden", "loc": (key,), "input": values[key]}
                    for key in extra
                ],
            )
        return InputData(self, values)
