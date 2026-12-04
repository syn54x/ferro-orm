"""The stored form of a JSON column: how a document is written and read back.

A nested value is stored under its field names, whatever aliases it declares,
and read back under field names or aliases. Every writer of a JSON document
calls `stored_json` or `stored_fields`, and every reader `read_stored_json`,
so the two cannot drift. Imports nothing from `ferro`.

A writer dumps with the save marker `SAVING` as Pydantic's serialization
context, which `ferro.serializers` reads to leave a serializer declared
`skip_on_save=True` out of the stored form. The reader validates with the
load marker `LOADING` as Pydantic's validation context, which
`ferro.validators` reads to leave a validator declared `skip_on_load=True`
out of a load.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, TypeAdapter
from pydantic_core import to_json

# What a dump for storage carries as its context, known by identity. An empty
# read-only mapping, so a serializer that reads `info.context` as a dict works.
SAVING: Any = MappingProxyType({})
# What a read of a stored document carries as its context, the same way.
LOADING: Any = MappingProxyType({})


def stored_json(value: Any) -> Any:
    """Return the JSON-native value to store for `value`, keyed by field name."""
    return json.loads(to_json(value, by_alias=False, context=SAVING))


def stored_fields(instance: BaseModel, *, exclude: set[str]) -> dict[str, Any]:
    """Return the dump `save()` binds for `instance`, keyed by field name."""
    return instance.model_dump(
        mode="json", by_alias=False, exclude=exclude, context=SAVING
    )


def read_stored_json(adapter: TypeAdapter[Any]) -> Callable[[Any], Any]:
    """Return the function that validates one stored document with `adapter`.

    A document is read under field names, the form every writer stores, and
    under aliases, the form rows written before held. It is the one place
    that passes the load marker.
    """
    validate = adapter.validate_python

    def read(document: Any) -> Any:
        return validate(document, by_alias=True, by_name=True, context=LOADING)

    return read
