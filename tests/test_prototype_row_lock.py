"""Proof for #1073: a row lock taken before the load serializes two overlapping patches.

Claim: when each request locks the row in its transaction before loading it
(`FOR UPDATE` on Postgres, `BEGIN IMMEDIATE` on SQLite), the second of two
overlapping partial updates loads the first one's stored row, its cross-field
rule refuses it with a ValidationError, and the stored row keeps the rule. A
row the second request's session already held is refreshed by the locked load.
"""

import asyncio
from typing import Annotated

import pytest
from pydantic import ValidationError, model_validator

from ferro import FerroField, Model, connect, engines, transaction

pytestmark = pytest.mark.backend_matrix


class Slot(Model):
    id: Annotated[int, FerroField(primary_key=True)]
    starts: int
    ends: int

    @model_validator(mode="after")
    def ends_after_start(self):
        if self.ends < self.starts:
            raise ValueError("ends must not be before starts")
        return self


async def load_for_patch(tx, postgres: bool, pk: int) -> Slot:
    if postgres:
        await tx.fetch_one('SELECT 1 AS locked FROM "slot" WHERE "id" = $1 FOR UPDATE', pk)
    return await Slot.get(pk)


def open_for_patch():
    return transaction(immediate=True)


@pytest.mark.asyncio
async def test_the_second_overlapping_patch_is_refused_by_its_rule(db_url):
    postgres = db_url.startswith("postgres")
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await Slot.create(id=1, starts=1, ends=5)

    a_loaded = asyncio.Event()
    b_loaded = asyncio.Event()

    async def request_a():
        async with engines.session():
            async with open_for_patch() as tx:
                row = await load_for_patch(tx, postgres, 1)
                a_loaded.set()
                try:
                    # Unlocked, B loads now; locked, B waits for this commit.
                    await asyncio.wait_for(b_loaded.wait(), 0.5)
                except TimeoutError:
                    pass
                await row.save(only=row.patch({"starts": 4}))

    async def request_b():
        async with engines.session():
            held = await Slot.get(1)  # the session holds the row before A's write
            await a_loaded.wait()
            async with open_for_patch() as tx:
                row = await load_for_patch(tx, postgres, 1)
                b_loaded.set()
                assert row is held
                await row.save(only=row.patch({"ends": 2}))

    a, b = await asyncio.gather(request_a(), request_b(), return_exceptions=True)

    async with engines.session():
        stored = await Slot.get(1)
    assert a is None
    assert isinstance(b, ValidationError), f"B was not refused by its rule: {b!r}"
    assert (stored.starts, stored.ends) == (4, 5)
