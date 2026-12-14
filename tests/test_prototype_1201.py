"""Prototype proof for #1201: a sibling set_config that lands as a pinned
atomic operation opens survives the operation's rollback."""

import asyncio
from typing import Annotated

import pytest

import ferro
from ferro import PoolConfig, connect, engines
from ferro.raw import fetch_one

KEY = "myapp.tenant_id"


class RaceRow(ferro.Model):
    id: Annotated[int | None, ferro.FerroField(primary_key=True)] = None
    label: str


async def _setting() -> str:
    return (await fetch_one("SELECT current_setting($1, true) AS v", KEY))["v"]


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_set_config_recorded_before_a_wrap_opens_survives_its_rollback(db_url):
    await connect(
        db_url,
        auto_migrate=True,
        pool=PoolConfig(max_connections=2, settings_delivery="connection"),
    )
    rows = [RaceRow(id=i, label="row") for i in range(1, 33_001)]
    rows[-1] = RaceRow(id=1, label="repeat")  # the second chunk fails

    released = [asyncio.Event(), asyncio.Event()]
    pinned = [asyncio.Event(), asyncio.Event()]

    async def hold(i):  # two other pinned sessions take the whole pool
        async with engines.session(settings={KEY: f"x{i}"}):
            await _setting()
            pinned[i].set()
            await released[i].wait()

    holders = [asyncio.create_task(hold(i)) for i in range(2)]
    for event in pinned:
        await event.wait()

    async with engines.session(settings={KEY: "old"}) as session:
        bulk = asyncio.create_task(RaceRow.bulk_create(rows))  # pins, waits on the pool
        await asyncio.sleep(1.0)
        change = asyncio.create_task(session.set_config(KEY, "acme"))
        await asyncio.sleep(0.5)
        released[0].set()
        with pytest.raises(ferro.UniqueViolationError):
            await bulk
        await change
        seen = await _setting()
    released[1].set()
    await asyncio.gather(*holders)

    assert seen == "acme"
