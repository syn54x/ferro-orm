"""The stored form of a JSON column: how a document is written and read back.

A nested value is stored under its field names, whatever aliases it declares,
and read back as JSON, the way `model_validate_json` reads it, under field
names or aliases. Every writer of a JSON document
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

from pydantic import BaseModel, TypeAdapter, ValidationError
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

    The document is read as JSON, as `model_validate_json` reads it, so a
    strict field accepts the text it was stored as. It is read under field names, the form every writer stores, and
    under aliases, the form rows written before held. It is the one place
    that passes the load marker.
    """
    validate = adapter.validate_json

    def read(document: Any) -> Any:
        return validate(
            to_json(document), by_alias=True, by_name=True, context=LOADING
        )

    return read


def read_encoded_text(adapter: TypeAdapter[Any]) -> Callable[[Any], Any]:
    """Return the function that decodes one stored value of an encoded field.

    A field declared with `EncodedBytes` or `EncodedStr` is stored as the
    text its encoder writes. Through `0.30` a bytes value was stored raw, so
    a row from then holds the bytes themselves (their hex text on Postgres):
    that row is refused, never decoded as if it were the encoder's text.
    """
    validate = adapter.validate_python
    fix = (
        "The column stores the text the field's encoder writes (base64 for "
        "Base64Bytes), and this row holds something else: a row saved by "
        "Ferro 0.30 or earlier holds the raw bytes, or their hex text on "
        "Postgres. Store the encoded text in the row; the upgrade guide "
        "gives the statement."
    )

    def read(stored: Any) -> Any:
        if not isinstance(stored, str):
            raise ValueError(f"the stored value is not text. {fix}")
        try:
            return validate(stored)
        except ValidationError:
            raise ValueError(f"the stored text does not decode. {fix}") from None

    return read
