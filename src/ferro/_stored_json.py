"""The stored form of a JSON column: how a document is written and read back.

A nested value is stored under its field names, whatever aliases it declares,
and read back under field names or aliases. Every writer of a JSON document
calls `stored_json` or `stored_fields`, and every reader `read_stored_json`,
so the two cannot drift. Imports nothing from `ferro`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, TypeAdapter
from pydantic_core import to_json


def stored_json(value: Any) -> Any:
    """Return the JSON-native value to store for `value`, keyed by field name."""
    return json.loads(to_json(value, by_alias=False))


def stored_fields(instance: BaseModel, *, exclude: set[str]) -> dict[str, Any]:
    """Return the dump `save()` binds for `instance`, keyed by field name."""
    return instance.model_dump(mode="json", by_alias=False, exclude=exclude)


def read_stored_json(adapter: TypeAdapter[Any]) -> Callable[[Any], Any]:
    """Return the function that validates one stored document with `adapter`.

    A document is read under field names, the form every writer stores, and
    under aliases, the form rows written before held.
    """
    validate = adapter.validate_python

    def read(document: Any) -> Any:
        return validate(document, by_alias=True, by_name=True)

    return read
