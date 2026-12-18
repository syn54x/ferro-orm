"""A fetch builds its instances without the Python calls that cost it time.

A fetched instance stays the one ``__init__`` builds (AGENTS.md I-2): these
tests pin what the hydrator no longer calls (``Model.__setattr__`` for a
Pydantic slot, ``uuid.UUID.__init__``, the enum class), what it still calls
when it must (an enum's ``_missing_``), and how the identity map sweeps its
dead entries in a session that fetches many rows.
"""

from __future__ import annotations

import asyncio
import gc
import uuid
from enum import EnumType, StrEnum
from typing import Any

import pytest

from ferro import Field, Forward, Model, Relation, connect, engines
from ferro._core import identity_map_stats
from ferro.raw import execute

pytestmark = pytest.mark.backend_matrix


class _Calls:
    """The slot writes through a model's ``__setattr__`` and the ``UUID.__init__`` calls."""

    def __init__(self) -> None:
        self.slot_setattr = 0
        self.uuid_init = 0


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Count, once ``watch`` names the model classes, what a fetch calls."""
    seen = _Calls()
    uuid_init = uuid.UUID.__init__

    def counting_init(self, *args, **kwargs):
        seen.uuid_init += 1
        return uuid_init(self, *args, **kwargs)

    def watch(*classes: type[Model]) -> _Calls:
        for cls in classes:
            model_setattr = cls.__setattr__

            def counting_setattr(self, name, value, _setattr=model_setattr):
                seen.slot_setattr += name.startswith("__pydantic_")
                return _setattr(self, name, value)

            monkeypatch.setattr(cls, "__setattr__", counting_setattr)
        monkeypatch.setattr(uuid.UUID, "__init__", counting_init)
        return seen

    return watch


def _slots(instance: Model) -> tuple[Any, Any, Any]:
    return (
        instance.__pydantic_fields_set__,
        instance.__pydantic_extra__,
        instance.__pydantic_private__,
    )


@pytest.mark.asyncio
async def test_a_fetch_writes_no_slot_through_setattr_and_builds_no_uuid_through_init(
    db_url, calls
):
    class CostOrder(Model):
        id: int | None = Field(default=None, primary_key=True)
        ref: uuid.UUID

    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await CostOrder.bulk_create([CostOrder(ref=uuid.uuid4()) for _ in range(5)])

    seen = calls(CostOrder)
    async with engines.session():
        rows = await CostOrder.select().all()

    assert len(rows) == 5
    assert all(type(row.ref) is uuid.UUID for row in rows)
    assert (seen.slot_setattr, seen.uuid_init) == (0, 0)
    built = CostOrder(id=rows[0].id, ref=rows[0].ref)
    assert _slots(rows[0]) == _slots(built)


@pytest.mark.asyncio
async def test_a_fetched_uuid_is_the_saved_one(db_url):
    class CostTicket(Model):
        id: int | None = Field(default=None, primary_key=True)
        ref: uuid.UUID

    saved = uuid.uuid4()
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await CostTicket(id=1, ref=saved).save()

    async with engines.session():
        fetched = (await CostTicket.get(1)).ref

    assert type(fetched) is uuid.UUID
    assert fetched == saved
    assert hash(fetched) == hash(saved)
    assert fetched.version == saved.version == 4
    assert str(fetched) == str(saved)
    assert fetched.is_safe is uuid.SafeUUID.unknown


@pytest.mark.asyncio
async def test_a_str_field_over_a_uuid_column_fetches_the_hyphenated_text(
    db_url, db_backend
):
    class CostLabel(Model):
        id: int | None = Field(default=None, primary_key=True)
        ref: str

    saved = uuid.uuid4()
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        if db_backend == "postgres":
            await execute(
                "ALTER TABLE costlabel ALTER COLUMN ref TYPE uuid USING ref::uuid"
            )
        await execute(f"INSERT INTO costlabel (id, ref) VALUES (1, '{saved}')")

    async with engines.session():
        fetched = (await CostLabel.get(1)).ref

    assert type(fetched) is str
    assert fetched == str(saved)


@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_stored_text_that_is_not_a_uuid_raises_as_before(db_url):
    class CostBroken(Model):
        id: int | None = Field(default=None, primary_key=True)
        ref: uuid.UUID

    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await execute("INSERT INTO costbroken (id, ref) VALUES (1, 'not-a-uuid')")

    async with engines.session():
        with pytest.raises(ValueError, match="badly formed hexadecimal UUID string"):
            await CostBroken.get(1)


class _CountingEnumType(EnumType):
    calls = 0

    def __call__(cls, *args, **kwargs):
        _CountingEnumType.calls += 1
        return super().__call__(*args, **kwargs)


class CostStatus(StrEnum, metaclass=_CountingEnumType):
    PAID = "paid"
    OPEN = "open"


class CostLenientStatus(StrEnum):
    PAID = "paid"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str) and value.lower() == "paid":
            return cls.PAID
        return None


@pytest.mark.asyncio
async def test_a_fetch_looks_each_enum_member_up_without_calling_the_class(db_url):
    class CostInvoice(Model):
        id: int | None = Field(default=None, primary_key=True)
        status: CostStatus

    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await CostInvoice.bulk_create(
            [
                CostInvoice(id=i, status=CostStatus.PAID if i % 2 else CostStatus.OPEN)
                for i in range(1, 6)
            ]
        )

    _CountingEnumType.calls = 0
    async with engines.session():
        rows = await CostInvoice.select().order_by("id").all()

    assert _CountingEnumType.calls == 0
    assert [row.status for row in rows] == [
        CostStatus.PAID,
        CostStatus.OPEN,
        CostStatus.PAID,
        CostStatus.OPEN,
        CostStatus.PAID,
    ]
    assert all(type(row.status) is CostStatus for row in rows)


@pytest.mark.asyncio
async def test_a_label_only_missing_accepts_hydrates_through_missing(db_url):
    class CostLenient(Model):
        id: int | None = Field(default=None, primary_key=True)
        status: CostLenientStatus = Field(db_type="text")

    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await execute("INSERT INTO costlenient (id, status) VALUES (1, 'PAID')")

    async with engines.session():
        fetched = await CostLenient.get(1)

    assert fetched.status is CostLenientStatus.PAID


@pytest.mark.asyncio
async def test_a_label_with_no_member_still_fails_naming_the_field(db_url):
    class CostStrict(Model):
        id: int | None = Field(default=None, primary_key=True)
        status: CostStatus = Field(db_type="text")

    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await execute("INSERT INTO coststrict (id, status) VALUES (1, 'refunded')")

    async with engines.session():
        with pytest.raises(
            ValueError, match=r"Failed to hydrate enum field CostStrict\.status"
        ):
            await CostStrict.get(1)


async def _release(rows_owner: list[Any]) -> None:
    """Drop a fetched list and let its instances die (see test_identity_memory)."""
    rows_owner.clear()
    gc.collect()
    await asyncio.sleep(0)
    gc.collect()


@pytest.mark.asyncio
async def test_one_large_fetch_sweeps_the_identity_map_a_logarithmic_number_of_times(
    db_url,
):
    class CostSweep(Model):
        id: int | None = Field(default=None, primary_key=True)
        n: int

    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await CostSweep.bulk_create([CostSweep(id=i, n=i) for i in range(1, 20_001)])

    assert identity_map_stats(None) == (0, 0)
    async with engines.session() as session:
        rows = await CostSweep.all()
        entries, sweeps = identity_map_stats(session.session_id)

    assert len(rows) == 20_000
    assert entries == 20_000
    assert sweeps <= 6


@pytest.mark.asyncio
async def test_dead_entries_stay_bounded_across_disjoint_fetches(db_url):
    class CostScan(Model):
        id: int | None = Field(default=None, primary_key=True)
        n: int

    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await CostScan.bulk_create([CostScan(id=i, n=i) for i in range(1, 60_001)])

    async with engines.session() as session:
        for low in (1, 20_001, 40_001):
            high = low + 19_999
            held = [
                await CostScan.where(
                    lambda cost_scan: (cost_scan.id >= low) & (cost_scan.id <= high)
                ).all()
            ]
            assert len(held[0]) == 20_000
            entries, _ = identity_map_stats(session.session_id)
            assert entries <= 41_024
            await _release(held)


@pytest.mark.asyncio
async def test_an_include_builds_its_hop_instances_through_the_same_plan(db_url, calls):
    class CostCustomer(Model):
        id: int | None = Field(default=None, primary_key=True)
        ref: uuid.UUID
        name: str

    class CostPurchase(Model):
        id: int | None = Field(default=None, primary_key=True)
        customer_id: int = Field(foreign_key=CostCustomer)

        customer: Relation[CostCustomer] = Forward("customer_id")

    await connect(db_url, auto_migrate=True)
    async with engines.session():
        for i in range(1, 4):
            await CostCustomer(id=i, ref=uuid.uuid4(), name=f"c{i}").save()
            await CostPurchase(id=i, customer_id=i).save()

    seen = calls(CostCustomer, CostPurchase)
    async with engines.session():
        purchases = (
            await CostPurchase.select()
            .include(lambda cost_purchase: cost_purchase.customer)
            .all()
        )

    assert len(purchases) == 3
    assert (seen.slot_setattr, seen.uuid_init) == (0, 0)
    for purchase in purchases:
        customer = purchase.customer
        assert type(customer.ref) is uuid.UUID
        assert list(customer.model_dump()) == ["id", "ref", "name"]
        built = CostCustomer(id=customer.id, ref=customer.ref, name=customer.name)
        assert list(customer.__dict__)[:3] == list(built.__dict__)
        assert _slots(customer) == _slots(built)


@pytest.mark.asyncio
async def test_a_refresh_from_a_later_fetch_matches_a_fresh_fetch(db_url, calls):
    class CostAccount(Model):
        id: int | None = Field(default=None, primary_key=True)
        ref: uuid.UUID
        balance: int

    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await CostAccount(id=1, ref=uuid.uuid4(), balance=5).save()

    async with engines.session():
        fresh = await CostAccount.get(1)
        fresh_keys, fresh_slots = list(fresh.__dict__), _slots(fresh)

    seen = calls(CostAccount)
    async with engines.session():
        held = await CostAccount.get(1)
        seen.slot_setattr = 0
        await execute("UPDATE costaccount SET balance = 9 WHERE id = 1")
        again = await CostAccount.get(1)

    assert again is held
    assert held.balance == 9
    assert seen.slot_setattr == 0
    assert list(held.__dict__) == fresh_keys
    assert _slots(held) == fresh_slots
