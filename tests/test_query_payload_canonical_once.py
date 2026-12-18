"""Each query literal is canonicalized once, where it enters the payload.

`to_wire_json` serializes the payload it is given and walks nothing, so a
many-to-many read carries its owner's key already canonical.
"""

import datetime
import json
from decimal import Decimal
from uuid import UUID

import pytest

import ferro
import ferro._bind_payload as bind_payload
from ferro import Field, ManyToMany, Model, Relation
from ferro._bind_payload import canonicalize_wire_scalar
from ferro.query.wire import compile_query
from ferro.relations import resolve_relationships
from ferro.registry import REGISTRY


@pytest.fixture
def fresh():
    ferro.clear_registry()
    REGISTRY.reset_for_test()
    yield
    ferro.clear_registry()
    REGISTRY.reset_for_test()


@pytest.fixture
def offset_calls(monkeypatch):
    calls = []
    real = bind_payload.refuse_offset_seconds

    def counting(value, **kwargs):
        calls.append(value)
        return real(value, **kwargs)

    monkeypatch.setattr(bind_payload, "refuse_offset_seconds", counting)
    return calls


def test_a_query_literal_is_checked_once_and_no_literal_not_at_all(fresh, offset_calls):
    class Order(Model):
        id: int | None = Field(default=None, primary_key=True)

    compile_query(Order.where(lambda order: order.id == 12345).limit(1), "fetch")
    assert len(offset_calls) == 1

    offset_calls.clear()
    compile_query(Order.select(), "fetch")
    assert offset_calls == []


_KEYS = {
    "UUID": (
        UUID,
        UUID("6f1c0f0e-3a52-4b0c-9a51-0d6c2f1e7a11"),
        "6f1c0f0e-3a52-4b0c-9a51-0d6c2f1e7a11",
    ),
    "Decimal": (Decimal, Decimal("10.50"), "10.50"),
    "date": (datetime.date, datetime.date(2026, 3, 1), "2026-03-01"),
    "datetime": (
        datetime.datetime,
        datetime.datetime(2026, 3, 1, 15, 0, tzinfo=datetime.UTC),
        "2026-03-01T15:00:00Z",
    ),
    "time": (datetime.time, datetime.time(15, 0), "15:00:00"),
}


@pytest.mark.parametrize("key", list(_KEYS))
def test_a_many_to_many_read_carries_its_owner_key_canonical(fresh, key):
    annotation, value, text = _KEYS[key]

    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)

    owner_cls = type(
        "Owner",
        (Model,),
        {
            "__module__": __name__,
            "__annotations__": {"key": annotation, "tags": Relation[list[Tag]]},
            "key": Field(primary_key=True),
            "tags": ManyToMany(through="owner_tags"),
        },
    )
    resolve_relationships()
    query = owner_cls(key=value).tags

    compiled = compile_query(query, "fetch")

    assert compiled.payload.m2m.source_id == canonicalize_wire_scalar(value)
    assert json.loads(compiled.wire_json)["payload"]["m2m"]["source_id"] == text
