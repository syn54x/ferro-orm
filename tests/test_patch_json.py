"""Proof (#1102): a JSON-bytes update body is validated in JSON mode, sent fields only.

Claim: an update body that arrives as JSON bytes can be applied to a row by
validating only the sent fields, in JSON mode, through the model's own field
schema: a strict `datetime`, `UUID` and enum column take their JSON text, an
unsent column holding an old invalid value stays unchecked, each validator on
a sent field runs exactly once, the model's cross-field rule runs once on the
result and reports only what was sent, and `patch(mapping)` is unchanged.

The base has no JSON path, so `_update_from_json` falls back to what a
caller can do there: parse the bytes and patch the mapping.
"""

import enum
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated

import pytest
from pydantic import (
    AfterValidator,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ferro import Field, Model, clear_registry, reset_engine
from ferro.registry import REGISTRY

COUNTS: dict[str, int] = {}


def _count(name: str):
    COUNTS[name] = COUNTS.get(name, 0) + 1


def _type_after(value: int) -> int:
    _count("type_after")
    return value


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


@pytest.fixture(autouse=True)
def _empty_registry():
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()
    COUNTS.clear()
    yield
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()


def _model():
    class Ticket(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = Field(min_length=3)
        at: datetime = Field(strict=True)
        key: uuid.UUID = Field(strict=True)
        colour: Colour = Field(strict=True)
        starts: int = 0
        ends: Annotated[int, AfterValidator(_type_after)] = 10

        @field_validator("ends")
        @classmethod
        def ends_seen(cls, value: int, info: ValidationInfo) -> int:
            _count("field_validator")
            COUNTS["seen_starts"] = info.data["starts"]
            return value

        @model_validator(mode="after")
        def ordered(self):
            _count("model_after")
            if self.ends < self.starts:
                raise ValueError("ends must not be before starts")
            return self

    return Ticket


def _row(model):
    row = model(
        id=1,
        title="hello",
        at=datetime(2026, 1, 1, tzinfo=UTC),
        key=uuid.UUID(int=1),
        colour=Colour.RED,
        starts=4,
    )
    # A rule tightened since the row was saved: the stored title is too short now.
    row.__dict__["title"] = "x"
    COUNTS.clear()
    return row


def _update_from_json(row, raw: bytes) -> frozenset[str]:
    from ferro import _patch

    apply = getattr(_patch, "patch_json", None)
    if apply is None:  # the base: parse the bytes, then patch the mapping
        return row.patch(json.loads(raw))
    return apply(row, raw)


def test_a_json_update_sets_strict_columns_from_their_json_text():
    model = _model()
    row = _row(model)
    key = uuid.UUID(int=7)

    sent = _update_from_json(
        row,
        json.dumps(
            {"at": "2026-03-01T15:00:00Z", "key": str(key), "colour": "blue"}
        ).encode(),
    )

    assert sent == frozenset({"at", "key", "colour"})
    assert row.at == datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
    assert row.key == key
    assert row.colour is Colour.BLUE
    assert row.title == "x"  # unsent, invalid since the rule tightened, unchecked
    assert COUNTS.get("model_after") == 1


def test_each_validator_on_a_sent_field_runs_once_and_sees_the_stored_row():
    model = _model()
    row = _row(model)

    _update_from_json(row, b'{"ends": 20}')

    assert row.ends == 20
    assert COUNTS == {
        "type_after": 1,
        "field_validator": 1,
        "seen_starts": 4,
        "model_after": 1,
    }


def test_a_refused_cross_field_rule_runs_once_and_reports_only_what_was_sent():
    model = _model()
    row = _row(model)
    before = dict(row.__dict__)

    with pytest.raises(ValidationError) as refused:
        _update_from_json(row, b'{"ends": 1}')

    [error] = refused.value.errors(include_url=False)
    assert error["loc"] == ()
    assert error["input"] == {"ends": 1}
    assert COUNTS["model_after"] == 1
    assert row.__dict__ == before


def test_a_bad_json_value_is_refused_at_its_field():
    model = _model()
    row = _row(model)

    with pytest.raises(ValidationError) as refused:
        _update_from_json(row, b'{"at": "not a date", "colour": "green"}')

    assert [e["loc"] for e in refused.value.errors()] == [("at",), ("colour",)]


def test_patch_with_a_mapping_is_unchanged():
    model = _model()
    row = _row(model)

    with pytest.raises(ValidationError) as refused:
        row.patch({"at": "2026-03-01T15:00:00Z"})  # Python mode: strict refuses text
    assert refused.value.errors()[0]["type"] == "datetime_type"

    assert row.patch({"ends": 20}) == frozenset({"ends"})
    assert COUNTS["field_validator"] == 1
    assert COUNTS["model_after"] == 1
