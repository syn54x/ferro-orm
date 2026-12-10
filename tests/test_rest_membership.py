"""#1157 proof: two concurrent PUTs of one member both succeed and leave one link.

Claim: running the membership add as the update route runs, in
transaction(immediate=True) with the owner row fetched for_update(), lets two
concurrent adds of the same member both return and leave one link, on SQLite
and Postgres, where a plain check-then-add raises for one of them.
"""

import asyncio

import pytest

import ferro
from ferro import Field, ManyToMany, Model, Relation
from ferro.raw import fetch_all
from ferro.rest._membership import add_member
from tests._pass_harness import auto_migrate

pytestmark = [pytest.mark.asyncio, pytest.mark.backend_matrix]


@pytest.fixture
def models():
    from ferro import clear_registry, reset_engine
    from ferro.registry import REGISTRY

    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Tournament(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str

        players: Relation[list[Player]] = ManyToMany(through="tournament_players")

    return Player, Tournament


async def test_two_concurrent_adds_of_one_member_both_return_and_leave_one_link(
    db_url, models
):
    Player, Tournament = models
    await auto_migrate(db_url)
    async with ferro.engines.session():
        open_ = await Tournament.create(name="Open")
        di = await Player.create(name="Di")

    arrived = 0
    both = asyncio.Event()

    async def pause():
        # Hold each add after its check until the other has checked too, or 0.5 s.
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both.set()
        try:
            await asyncio.wait_for(both.wait(), 0.5)
        except TimeoutError:
            pass

    async def put():
        async with ferro.engines.session():
            await add_member(Tournament, "players", open_.id, Player, di.id, pause=pause)

    results = await asyncio.gather(put(), put(), return_exceptions=True)
    async with ferro.engines.session():
        rows = await fetch_all('SELECT count(*) AS n FROM "tournament_players"')

    assert [repr(r) for r in results] == ["None", "None"]
    assert rows[0]["n"] == 1
