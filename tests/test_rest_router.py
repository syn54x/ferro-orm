"""Prototype for #1154: an update route that locks its row loses no write.

Claim: a PATCH route that opens `transaction(immediate=True)`, fetches the row
with `for_update()` under a predicate, applies the update DTO, saves the
changed columns and reads the row back through a read DTO in the same
transaction makes an overlapping update wait. Driven in process over HTTP
(httpx over ASGI) on FastAPI and Litestar, a PATCH sent while another
transaction holds the row answers after that transaction commits, against
the row it stored: the model's rule refuses it (FastAPI 422, Litestar 400)
and the stored row keeps the rule. An unopposed PATCH answers the read-back
of the row it saved. Never merges.
"""

import asyncio
from typing import Annotated

import httpx
import pytest
from fastapi import FastAPI
from litestar import Litestar, patch
from pydantic import model_validator

from ferro import FerroField, Model, ModelReader, ModelUpdate, connect, engines, transaction
from ferro.rest.fastapi import install
from ferro.rest.litestar import FerroPlugin

pytestmark = pytest.mark.backend_matrix

LOCK = False


class ProtoSlot(Model):
    id: Annotated[int, FerroField(primary_key=True)]
    starts: int
    ends: int

    @model_validator(mode="after")
    def ends_after_start(self):
        if self.ends < self.starts:
            raise ValueError("ends must not be before starts")
        return self


class ProtoSlotEdit(ModelUpdate[ProtoSlot]):
    starts: int
    ends: int


class ProtoSlotCard(ModelReader[ProtoSlot]):
    id: int
    starts: int
    ends: int


async def _update(id: int, body: ProtoSlotEdit) -> dict:
    """The resource's update, as #1154 would write it."""
    async with engines.session():
        async with transaction(immediate=LOCK):
            query = ProtoSlot.where(lambda proto_slot: proto_slot.id == id)
            row = await (query.for_update() if LOCK else query).first()
            await row.save(only=body.update_instance(row))
            card = await ProtoSlotCard.where(lambda proto_slot: proto_slot.id == id).first()
            return card.model_dump()


def _fastapi() -> FastAPI:
    app = FastAPI()

    @app.patch("/slots/{id}")
    async def update_slot(id: int, body: ProtoSlotEdit) -> dict:
        return await _update(id, body)

    install(app)
    return app


def _litestar() -> Litestar:
    @patch("/slots/{id:int}")
    async def update_slot(id: int, data: ProtoSlotEdit) -> dict:
        return await _update(id, data)

    return Litestar([update_slot], plugins=[FerroPlugin()])


APPS = {"fastapi": (_fastapi, 422), "litestar": (_litestar, 400)}


async def _seeded(db_url: str) -> None:
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await ProtoSlot.create(id=1, starts=1, ends=5)


async def _stored() -> tuple[int, int]:
    async with engines.session():
        row = await ProtoSlot.get(1)
        return row.starts, row.ends


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", APPS)
async def test_an_overlapping_patch_waits_and_is_refused_by_the_rule(db_url, framework):
    await _seeded(db_url)
    build, refused = APPS[framework]
    locked, go = asyncio.Event(), asyncio.Event()

    async def holder():
        async with engines.session():
            async with transaction(immediate=True):
                row = await ProtoSlot.where(lambda proto_slot: proto_slot.id == 1).for_update().first()
                locked.set()
                await go.wait()
                await row.save(only=row.patch({"starts": 4}))

    held = asyncio.create_task(holder())
    await locked.wait()
    transport = httpx.ASGITransport(app=build())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sent = asyncio.create_task(client.patch("/slots/1", json={"ends": 2}))
        await asyncio.sleep(0.3)
        go.set()
        await asyncio.wait_for(held, 10)
        try:
            response = await asyncio.wait_for(sent, 10)
        except Exception as error:  # the unlocked SQLite route fails on its write
            response = error

    stored = await _stored()
    assert stored == (4, 5), f"the stored row breaks the rule: {stored}, answer {response!r}"
    assert not isinstance(response, Exception), f"the PATCH failed instead of waiting: {response!r}"
    assert response.status_code == refused, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", APPS)
async def test_an_unopposed_patch_answers_the_row_it_saved(db_url, framework):
    await _seeded(db_url)
    build, _ = APPS[framework]
    transport = httpx.ASGITransport(app=build())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.patch("/slots/1", json={"ends": 9})

    assert response.status_code == 200, response.text
    assert response.json() == {"id": 1, "starts": 1, "ends": 9}
    assert await _stored() == (1, 9)
