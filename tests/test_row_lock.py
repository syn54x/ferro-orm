"""A row lock: a fetch that locks the rows it returns until its transaction ends.

```python
async with transaction(immediate=True):
    slot = await Slot.get(pk, for_update=True)
    await slot.save(only=slot.patch(body))
```

Two overlapping requests that each run this block store no row that breaks
the model's cross-field rule: the second waits for the first to commit,
loads the row it stored, and its `@model_validator` refuses the patch. On
Postgres the fetch ends in `FOR UPDATE OF` the queried table; SQLite has no
row locks, so the lock is the write lock `transaction(immediate=True)` takes
at `BEGIN IMMEDIATE`, and a locked fetch anywhere else is refused.
"""

import asyncio
import logging
from typing import Annotated

import pytest
from pydantic import ValidationError, model_validator

from ferro import (
    FerroField,
    Forward,
    Model,
    Read,
    Relation,
    connect,
    create_dto,
    engines,
    transaction,
)

pytestmark = pytest.mark.backend_matrix


class Room(Model):
    id: Annotated[int, FerroField(primary_key=True)]
    label: str


class Slot(Model):
    id: Annotated[int, FerroField(primary_key=True)]
    starts: int
    ends: int
    room_id: Annotated[int | None, FerroField(foreign_key=Room)] = None

    room: Relation[Room | None] = Forward("room_id")

    @model_validator(mode="after")
    def ends_after_start(self):
        if self.ends < self.starts:
            raise ValueError("ends must not be before starts")
        return self


async def _seeded(db_url: str) -> None:
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await Slot.create(id=1, starts=1, ends=5)


def _fetches(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [record for record in records if record.operation == "fetch"]


async def _overlapping_patches(immediate: bool) -> tuple[object, object]:
    """Run two requests that each lock slot 1, patch it and save it, overlapping.

    Request B loads the row into its session before A writes, then locks it
    while A holds its own lock. A holds for up to half a second waiting for B
    to load: unlocked, B loads at once; locked, B waits for A's commit.
    """
    a_loaded = asyncio.Event()
    b_loaded = asyncio.Event()

    async def request_a():
        async with engines.session():
            async with transaction(immediate=immediate):
                try:
                    slot = await Slot.get(1, for_update=True)
                finally:
                    a_loaded.set()
                try:
                    await asyncio.wait_for(b_loaded.wait(), 0.5)
                except TimeoutError:
                    pass
                await slot.save(only=slot.patch({"starts": 4}))

    async def request_b():
        async with engines.session():
            held = await Slot.get(1)
            await a_loaded.wait()
            async with transaction(immediate=immediate):
                slot = await Slot.get(1, for_update=True)
                b_loaded.set()
                assert slot is held
                assert (held.starts, held.ends) == (4, 5)
                await slot.save(only=slot.patch({"ends": 2}))

    a, b = await asyncio.wait_for(
        asyncio.gather(request_a(), request_b(), return_exceptions=True), 10
    )
    return a, b


@pytest.mark.asyncio
async def test_the_second_overlapping_patch_is_refused_by_its_rule(db_url):
    await _seeded(db_url)

    a, b = await _overlapping_patches(immediate=True)

    async with engines.session():
        stored = await Slot.get(1)
    assert a is None
    assert isinstance(b, ValidationError), f"B was not refused by its rule: {b!r}"
    assert (stored.starts, stored.ends) == (4, 5)


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_plain_transaction_is_enough_on_postgres(db_url):
    await _seeded(db_url)

    a, b = await _overlapping_patches(immediate=False)

    async with engines.session():
        stored = await Slot.get(1)
    assert a is None
    assert isinstance(b, ValidationError), f"B was not refused by its rule: {b!r}"
    assert (stored.starts, stored.ends) == (4, 5)


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_an_include_over_a_nullable_relation_locks_only_the_root(
    db_url, statement_records
):
    await _seeded(db_url)

    async with engines.session():
        async with transaction():
            statement_records.clear()
            slots = await (
                Slot.where(lambda slot: slot.id == 1)
                .include(lambda slot: slot.room)
                .for_update()
                .all()
            )
            (fetch,) = _fetches(statement_records)

    assert [(slot.id, slot.room) for slot in slots] == [(1, None)]
    assert "LEFT JOIN" in fetch.sql
    assert fetch.sql.endswith(' FOR UPDATE OF "slot"')


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_a_savepoint_under_an_immediate_root_takes_the_lock(db_url):
    await _seeded(db_url)

    async with engines.session():
        async with transaction(immediate=True):
            async with transaction():
                slot = await Slot.get(1, for_update=True)

    assert (slot.starts, slot.ends) == (1, 5)


@pytest.mark.asyncio
async def test_a_locked_fetch_outside_a_transaction_is_refused(
    db_url, statement_records
):
    await _seeded(db_url)

    async with engines.session():
        statement_records.clear()
        with pytest.raises(RuntimeError, match=r"async with transaction\(\):"):
            await Slot.get(1, for_update=True)
        with pytest.raises(RuntimeError, match=r"async with transaction\(\):"):
            await Slot.using("default").get_or_none(1, for_update=True)
        assert _fetches(statement_records) == []
        # Rendering sends nothing, so it needs no transaction.
        rendered = await Slot.where(lambda slot: slot.id == 1).for_update().first.sql()

    assert rendered.sql.startswith("SELECT ")


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_a_locked_fetch_in_a_deferred_sqlite_transaction_is_refused(
    db_url, statement_records
):
    await _seeded(db_url)

    async with engines.session():
        async with transaction():
            statement_records.clear()
            with pytest.raises(RuntimeError, match=r"transaction\(immediate=True\)"):
                await Slot.get_or_none(1, for_update=True)
            assert _fetches(statement_records) == []
            rendered = await (
                Slot.where(lambda slot: slot.id == 1).for_update().all.sql()
            )

    assert "FOR UPDATE" not in rendered.sql


SlotCard = create_dto("SlotCard", Slot, Read(lambda slot: (slot.id, slot.starts)))

REFUSALS = [
    ("count", lambda: Slot.where(lambda slot: slot.id == 1).for_update().count()),
    ("exists", lambda: Slot.where(lambda slot: slot.id == 1).for_update().exists()),
    (
        "update",
        lambda: Slot.where(lambda slot: slot.id == 1).for_update().update(ends=9),
    ),
    ("delete", lambda: Slot.where(lambda slot: slot.id == 1).for_update().delete()),
    (
        "projection",
        lambda: Slot.select(lambda slot: slot.starts).for_update().all(),
    ),
    (
        "aggregate",
        lambda: Slot.select(lambda slot: {"total": slot.ends.sum()}).for_update().all(),
    ),
    (
        "reader",
        lambda: SlotCard.where(lambda slot: slot.id == 1).for_update().all(),
    ),
    (
        "select-after-lock",
        lambda: (
            Slot.where(lambda slot: slot.id == 1)
            .for_update()
            .select(lambda slot: slot.starts)
            .all()
        ),
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fetch", [case[1] for case in REFUSALS], ids=[case[0] for case in REFUSALS]
)
async def test_a_lock_where_no_instance_comes_back_is_refused(
    db_url, statement_records, fetch
):
    await _seeded(db_url)

    async with engines.session():
        async with transaction(immediate=True):
            statement_records.clear()
            with pytest.raises(TypeError, match=r"Drop for_update\(\)"):
                await fetch()
            sent = [
                record
                for record in statement_records
                if record.operation not in ("catalog", "transaction")
            ]

    assert sent == []
