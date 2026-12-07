"""Proof (#1102), second pair: a JSON update on a fetched row, nested columns and model validators.

Claim: on a row fetched from SQLite and Postgres, a JSON-bytes update body sets
a nested-model column whose schema sits under a `definitions` reference and a
discriminated-union column, each equal to the same value set through `patch`
with an already-built object; and a `before` and a `wrap` model validator each
run exactly once on a JSON update, whose result equals `patch`'s.
"""

import json
from datetime import UTC, datetime
from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, model_validator

from ferro import Field, FerroField, Model, connect, engines

pytestmark = [pytest.mark.backend_matrix, pytest.mark.asyncio]

COUNTS: dict[str, int] = {}


class Card(BaseModel):
    number: str
    issued: datetime


class Cat(BaseModel):
    kind: Literal["cat"] = "cat"
    lives: int = 9


class Dog(BaseModel):
    kind: Literal["dog"] = "dog"
    good: bool = True


def _update_from_json(row, raw: bytes) -> frozenset[str]:
    from ferro import _patch

    apply = getattr(_patch, "patch_json", None)
    if apply is None:  # the base: parse the bytes, then patch the mapping
        return row.patch(json.loads(raw))
    return apply(row, raw)


async def test_nested_and_union_columns_from_json_equal_patch_with_objects(db_url):
    class Wallet(Model):
        id: Annotated[int | None, FerroField(primary_key=True)] = None
        card: Card
        spare: Card | None = None  # a second use puts Card under definitions
        pet: Cat | Dog = Field(discriminator="kind")
        seen: datetime = Field(strict=True)

    assert Wallet.__pydantic_core_schema__["type"] == "definitions"

    old = Card(number="1", issued=datetime(2025, 1, 1, tzinfo=UTC))
    seen = datetime(2026, 3, 2, tzinfo=UTC)
    new = Card(number="2", issued=datetime(2026, 3, 1, 15, 0, tzinfo=UTC))
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await Wallet(id=1, card=old, pet=Cat(), seen=old.issued).save()
        await Wallet(id=2, card=old, pet=Cat(), seen=old.issued).save()

        by_json = await Wallet.get(1)
        sent = _update_from_json(
            by_json,
            json.dumps(
                {
                    "card": {"number": "2", "issued": "2026-03-01T15:00:00Z"},
                    "pet": {"kind": "dog", "good": False},
                    "seen": "2026-03-02T00:00:00Z",
                }
            ).encode(),
        )
        await by_json.save(only=sent)

        by_patch = await Wallet.get(2)
        await by_patch.save(
            only=by_patch.patch({"card": new, "pet": Dog(good=False), "seen": seen})
        )

    async with engines.session():
        json_row = await Wallet.get(1)
        patch_row = await Wallet.get(2)
    assert json_row.card == patch_row.card == new
    assert json_row.pet == patch_row.pet == Dog(good=False)
    assert json_row.seen == patch_row.seen == seen
    assert by_json.model_dump(exclude={"id"}) == by_patch.model_dump(exclude={"id"})


@pytest.mark.parametrize("mode", ["before", "wrap"])
async def test_before_and_wrap_model_validators_run_once_on_a_json_update(db_url, mode):
    class Span(Model):
        id: Annotated[int | None, FerroField(primary_key=True)] = None
        at: datetime = Field(strict=True)
        starts: int = 0
        ends: int = 10

        if mode == "before":

            @model_validator(mode="before")
            @classmethod
            def ordered(cls, data):
                COUNTS["model"] = COUNTS.get("model", 0) + 1
                if data.get("ends", 10) < data.get("starts", 0):
                    raise ValueError("ends must not be before starts")
                return data

        else:

            @model_validator(mode="wrap")
            @classmethod
            def ordered(cls, data, handler):
                COUNTS["model"] = COUNTS.get("model", 0) + 1
                if data.get("ends", 10) < data.get("starts", 0):
                    raise ValueError("ends must not be before starts")
                return handler(data)

    start = datetime(2025, 1, 1, tzinfo=UTC)
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await Span(id=1, at=start, starts=2).save()
        await Span(id=2, at=start, starts=2).save()

        by_json = await Span.get(1)
        by_patch = await Span.get(2)
        COUNTS.clear()
        sent = _update_from_json(by_json, b'{"at": "2026-03-01T15:00:00Z", "ends": 20}')
        assert COUNTS == {"model": 1}
        await by_json.save(only=sent)

        COUNTS.clear()
        await by_patch.save(
            only=by_patch.patch(
                {"at": datetime(2026, 3, 1, 15, 0, tzinfo=UTC), "ends": 20}
            )
        )
        assert COUNTS == {"model": 1}

        COUNTS.clear()
        with pytest.raises(Exception) as refused:
            _update_from_json(by_json, b'{"ends": 1}')
        assert COUNTS == {"model": 1}
        [error] = refused.value.errors(include_url=False)
        assert error["input"] == {"ends": 1}

    async with engines.session():
        json_row = await Span.get(1)
        patch_row = await Span.get(2)
    assert json_row.model_dump(exclude={"id"}) == patch_row.model_dump(exclude={"id"})
    assert json_row.at == datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
    assert json_row.ends == 20
