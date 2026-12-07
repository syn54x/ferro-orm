"""Prototype for Assumption A3 of Epic #1074: a model input and the InputData it binds.

Throwaway: no alias rule, no JSON-mode create, no schema, no partial update.
It holds only what the claim needs: one `accept(raw)` that returns one
`InputData` whose methods carry Litestar's names.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import AliasChoices, AliasPath, ValidationError
from pydantic_core import PydanticSerializationError

from ._bind_payload import refuse_changed_stored_form, unwrap_secret
from ._stored_json import stored_json


def _validation_key(model: type, name: str) -> str:
    """The key the model's validator takes for field `name`, by the alias rule."""
    field = model.model_fields[name]
    alias = (
        field.validation_alias if field.validation_alias is not None else field.alias
    )
    if alias is None or not model.model_config.get("validate_by_alias", True):
        return name
    if isinstance(alias, AliasChoices):
        alias = alias.choices[0]
    if isinstance(alias, AliasPath):
        if len(alias.path) == 1 and isinstance(alias.path[0], str):
            return alias.path[0]
        raise TypeError(
            f"{model.__name__}.{name} is validated through a nested path, so a "
            "server value cannot be written for it. Fix: give it a plain alias."
        )
    return alias


class InputData:
    """A body bound to a model input, after the key check."""

    def __init__(
        self, model_input: ModelInput, values: dict[str, Any], raw: bytes | None
    ) -> None:
        self._input = model_input
        self._values = values
        self._raw = raw

    def as_builtins(self) -> dict[str, Any]:
        return dict(self._values)

    def create_instance(self, **server_values: Any) -> Any:
        if self._input.kind != "write":
            raise TypeError(
                f"{self._input.name} is an update DTO: apply its body to a fetched "
                "row with update_instance(row)."
            )
        model = self._input.model
        keys = {name: _validation_key(model, name) for name in server_values}
        if self._raw is None:
            return model.model_validate(
                {**self._values, **{keys[n]: v for n, v in server_values.items()}}
            )
        written = []
        for name, value in server_values.items():
            if name in self._values:
                raise TypeError(
                    f"{self._input.name}: the client sent {name!r}, so it cannot "
                    "also be a server value. Fix: leave it out of the DTO or of "
                    "create_instance()."
                )
            # Written exactly as save() writes a value (I-13, ADR-0067).
            try:
                stored = stored_json(unwrap_secret(value))
            except PydanticSerializationError:
                raise TypeError(
                    f"{self._input.name}.create_instance(): the server value "
                    f"{name}= is a {type(value).__name__}, which cannot be written "
                    "as JSON into the body. Fix: pass the value the column "
                    "stores, such as a str, int, float, bool, datetime, UUID, "
                    "Decimal, enum or a model."
                ) from None
            refuse_changed_stored_form(model, name, value, stored)
            written.append(
                json.dumps(keys[name]).encode() + b": " + json.dumps(stored).encode()
            )
        body = self._raw.strip()
        if written:
            inner = body[:-1].rstrip()
            comma = b"" if inner.endswith(b"{") else b", "
            body = inner + comma + b", ".join(written) + b"}"
        return model.model_validate_json(body)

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

    def accept(self, raw: Mapping[str, Any] | bytes) -> InputData:
        parsed = json.loads(raw) if isinstance(raw, bytes) else raw
        values = dict(parsed)
        extra = [key for key in values if key not in self.fields]
        if extra:
            raise ValidationError.from_exception_data(
                self.name,
                [
                    {"type": "extra_forbidden", "loc": (key,), "input": values[key]}
                    for key in extra
                ],
            )
        return InputData(self, values, raw if isinstance(raw, bytes) else None)
