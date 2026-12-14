"""A write under a parent rule: a team the teams resource hides answers as a team that does not exist.

```python
teams = Resource(Team, read=TeamCard, scope={"league_id": "league_id"})
players = Resource(Player, read=PlayerCard, create=PlayerIn, update=PlayerPatch, within={"team_id": teams})
# POST /players {"name": "Ada", "team_id": 2}   team 2 hidden: 409, the body of team 99
```

A create or an update checks the new parent of every `within=` key it sets
through the parent's resource, under the same request context, before the
save. A null key passes: a free agent has no parent to check.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, ClassVar

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar
from litestar import patch as litestar_patch
from litestar import post as litestar_post
from litestar.di import NamedDependency, Provide
from litestar.params import Parameter
from litestar.testing import TestClient as LitestarClient

from ferro import (
    Check,
    Field,
    Model,
    Read,
    Update,
    Write,
    connect,
    engines,
    transaction,
)
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter

pytestmark = [
    pytest.mark.backend_matrix,
    pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality"),
]

FRAMEWORKS = ["fastapi", "litestar"]
PROBLEM = "application/problem+json"


class Club(Model):
    __ferro_table__ = "pw_club"
    __ferro_dtos__ = {"ClubCard": Read(lambda pw_club: (pw_club.id,))}

    id: int | None = Field(default=None, primary_key=True)
    is_public: bool


class Team(Model):
    __ferro_table__ = "pw_team"
    __ferro_dtos__ = {"TeamCard": Read(lambda pw_team: (pw_team.id,))}

    id: int | None = Field(default=None, primary_key=True)
    league_id: int
    club_id: int = Field(foreign_key=Club)


class Player(Model):
    __ferro_table__ = "pw_player"
    __ferro_dtos__ = {
        "PlayerCard": Read(
            lambda pw_player: (pw_player.id, pw_player.name, pw_player.team_id)
        ),
        "PlayerIn": Write(lambda pw_player: (pw_player.name, pw_player.team_id)),
        "PlayerNamed": Write(lambda pw_player: (pw_player.name,)),
        "PlayerPatch": Update(lambda pw_player: (pw_player.name, pw_player.team_id)),
    }
    # A body can break these too, beside naming a missing or hidden team.
    __ferro_checks__: ClassVar[tuple[Check, ...]] = (
        Check("named", lambda pw_player: pw_player.name != ""),
    )

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True)
    team_id: int | None = Field(default=None, foreign_key=Team)


_players = Player.dtos()
clubs = Resource(
    Club,
    read=Club.dtos()["ClubCard"],
    where=lambda pw_club: pw_club.is_public == True,  # noqa: E712
)
teams = Resource(
    Team,
    read=Team.dtos()["TeamCard"],
    scope={"league_id": "league_id"},
    within={"club_id": clubs},
)
players = Resource(
    Player,
    read=_players["PlayerCard"],
    create=_players["PlayerIn"],
    update=_players["PlayerPatch"],
    within={"team_id": teams},
)
# The same players for a hand-written route, whose team the route fixes.
fixed_players = Resource(
    Player,
    read=_players["PlayerCard"],
    create=_players["PlayerNamed"],
    update=_players["PlayerPatch"],
    within={"team_id": teams},
)

MISSING_TEAM = {
    "type": "https://ferro-orm.x54.sh/reference/problems/conflict/",
    "title": "Conflict",
    "status": 409,
    "detail": "The team_id names a Team that does not exist.",
    "field": "team_id",
}
CONFLICT = (409, PROBLEM, MISSING_TEAM)


async def _seed(db_url: str) -> None:
    """Team 1 in league 1 under a public club, 2 in league 2, 3 in league 1 under a private club, 4 as 1."""
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await Club.bulk_create(
            [Club(id=1, is_public=True), Club(id=2, is_public=False)]
        )
        await Team.bulk_create(
            [
                Team(id=1, league_id=1, club_id=1),
                Team(id=2, league_id=2, club_id=1),
                Team(id=3, league_id=1, club_id=2),
                Team(id=4, league_id=1, club_id=1),
            ]
        )
        await Player(id=9, name="Nine", team_id=1).save()


def _answer(response: Any) -> tuple[int, str, Any]:
    kind = response.headers.get("content-type", "").split(";")[0]
    return (response.status_code, kind, response.json() if response.content else None)


def _writes_to_players(records: list[Any]) -> list[str]:
    return [
        record.sql
        for record in records
        if record.sql.startswith(('INSERT INTO "pw_player"', 'UPDATE "pw_player"'))
    ]


async def league_context() -> dict[str, Any]:
    return {"league_id": 1}


def _fastapi() -> FastAPI:
    app = FastAPI()
    app.include_router(
        FastAPIRouter(players, prefix="/players", context=league_context)
    )

    @app.post("/fixed/{n}", status_code=201)
    async def fix_team(n: int, ctx: dict = Depends(league_context)) -> dict:
        async with engines.session():
            made = await fixed_players.create(ctx, {"name": "Cy"}, fixed={"team_id": n})
            return made.model_dump()

    @app.patch("/moved/{n}")
    async def move(n: int, ctx: dict = Depends(league_context)) -> dict:
        async with engines.session():
            moved = await fixed_players.update(ctx, 9, {"team_id": n})
            return moved.model_dump()

    install(app)
    return app


def _litestar() -> Litestar:
    context = {"ctx": Provide(league_context)}

    @litestar_post("/fixed/{n:int}", dependencies=context)
    async def fix_team(
        n: Annotated[int, Parameter()], ctx: NamedDependency[dict[str, Any]]
    ) -> dict[str, Any]:
        async with engines.session():
            made = await fixed_players.create(ctx, {"name": "Cy"}, fixed={"team_id": n})
            return made.model_dump()

    @litestar_patch("/moved/{n:int}", dependencies=context)
    async def move(
        n: Annotated[int, Parameter()], ctx: NamedDependency[dict[str, Any]]
    ) -> dict[str, Any]:
        async with engines.session():
            moved = await fixed_players.update(ctx, 9, {"team_id": n})
            return moved.model_dump()

    return Litestar(
        [
            LitestarRouter(players, path="/players", context=league_context),
            fix_team,
            move,
        ],
        plugins=[FerroPlugin()],
    )


@contextmanager
def _client(framework: str) -> Iterator[Any]:
    if framework == "fastapi":
        with FastAPIClient(_fastapi(), raise_server_exceptions=False) as client:
            yield client
    else:
        with LitestarClient(app=_litestar()) as client:
            yield client


async def _stored() -> dict[str, int | None]:
    async with engines.session():
        return {p.name: p.team_id for p in await Player.select().all()}


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_create_under_a_hidden_team_answers_as_a_missing_team_and_sends_no_insert(
    db_url, framework, statement_records
):
    await _seed(db_url)
    answers = []
    with _client(framework) as client:
        for team in (1, 2, 3, 99, None):
            statement_records.clear()
            posted = client.post("/players", json={"name": f"P{team}", "team_id": team})
            answers.append(
                (team, _answer(posted), _writes_to_players(statement_records))
            )
    assert [(team, answer[0]) for team, answer, _ in answers] == [
        (1, 201),
        (2, 409),
        (3, 409),
        (99, 409),
        (None, 201),
    ]
    # A missing team is answered by the same check as a hidden one, before any write.
    for team, answer, sent in answers:
        if team in (2, 3, 99):
            assert answer == CONFLICT
            assert sent == []
    assert await _stored() == {"Nine": 1, "P1": 1, "PNone": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_an_update_onto_a_hidden_team_answers_as_a_missing_team_and_sends_no_update(
    db_url, framework, statement_records
):
    await _seed(db_url)
    answers = []
    with _client(framework) as client:
        for team in (2, 3, 99, 4, None):
            statement_records.clear()
            patched = client.patch("/players/9", json={"team_id": team})
            answers.append(
                (team, _answer(patched), _writes_to_players(statement_records))
            )
            if team == 3:
                assert await _stored() == {"Nine": 1}
    assert [(team, answer[0]) for team, answer, _ in answers] == [
        (2, 409),
        (3, 409),
        (99, 409),
        (4, 200),
        (None, 200),
    ]
    for team, answer, sent in answers:
        if team in (2, 3, 99):
            assert answer == CONFLICT
            assert sent == []
    assert answers[3][1][2] == {"id": 9, "name": "Nine", "team_id": 4}
    assert answers[4][1][2] == {"id": 9, "name": "Nine", "team_id": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_hand_written_route_is_refused_a_hidden_team_as_a_missing_one(
    db_url, framework, statement_records
):
    await _seed(db_url)
    answers = []
    with _client(framework) as client:
        for team in (2, 99):
            for send in (client.post, client.patch):
                statement_records.clear()
                path = f"/fixed/{team}" if send == client.post else f"/moved/{team}"
                answers.append(
                    (team, _answer(send(path)), _writes_to_players(statement_records))
                )
    for _, answer, sent in answers:
        assert answer == CONFLICT
        assert sent == []
    assert await _stored() == {"Nine": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_body_that_also_breaks_a_constraint_gets_the_team_answer_for_a_missing_and_a_hidden_team(
    db_url, framework, statement_records
):
    """A repeated unique name, or an empty one the check refuses, is never reached for a team the check does not find."""
    await _seed(db_url)
    async with engines.session():
        await Player(id=10, name="Ten", team_id=1).save()
    bodies = {"repeated": "Nine", "refused": ""}
    answers = []
    with _client(framework) as client:
        for broken, name in bodies.items():
            for team in (1, 2, 3, 99):
                for send in ("post", "patch"):
                    statement_records.clear()
                    body = {"name": name, "team_id": team}
                    sent = (
                        client.post("/players", json=body)
                        if send == "post"
                        else client.patch("/players/10", json=body)
                    )
                    answers.append(
                        (
                            (broken, team, send),
                            _answer(sent),
                            _writes_to_players(statement_records),
                        )
                    )
    for (broken, team, send), answer, sent in answers:
        if team == 1:
            # Under a team the resource reaches, the database refuses the row.
            assert answer[2] != MISSING_TEAM, (broken, send, answer)
            assert answer[0] == (409 if broken == "repeated" else 422)
        else:
            assert answer == CONFLICT, (broken, team, send, answer)
            assert sent == [], (broken, team, send)
    assert await _stored() == {"Nine": 1, "Ten": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_create_overlapping_another_write_waits_for_it_and_is_saved(
    db_url, framework
):
    """The create takes the write lock when it begins, so its team check and save never lose a lock upgrade on SQLite."""
    await _seed(db_url)
    holding, go = asyncio.Event(), asyncio.Event()

    async def holder() -> None:
        async with engines.session():
            async with transaction(immediate=True):
                await Club(id=3, is_public=True).save()
                holding.set()
                await go.wait()

    held = asyncio.create_task(holder())
    await holding.wait()
    app = _fastapi() if framework == "fastapi" else _litestar()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sent = asyncio.create_task(
            client.post("/players", json={"name": "Ada", "team_id": 1})
        )
        # Long enough for the create to reach the database while the holder writes.
        await asyncio.sleep(0.3)
        go.set()
        await asyncio.wait_for(held, 10)
        response = await asyncio.wait_for(sent, 10)
    assert response.status_code == 201, response.text
    assert await _stored() == {"Nine": 1, "Ada": 1}


# The same players with no parent rule, whose create reads nothing before it saves.
unruled_players = Resource(
    Player, read=_players["PlayerCard"], create=_players["PlayerIn"]
)
DEFERRED_ROOT = (
    "Resource(Player).create() on SQLite reads each within= parent before it "
    "saves, under the database write lock that `transaction(immediate=True)` "
    "takes when it begins, and this transaction began without it, so another "
    "transaction could write first and the save fail with `database is locked`. "
    "Open the transaction with `async with transaction(immediate=True):`."
)


@pytest.mark.asyncio
async def test_a_create_with_a_parent_rule_in_a_plain_sqlite_transaction_is_refused_naming_immediate(
    db_url, statement_records
):
    """As an update is refused there: a create that reads its parent first needs the write lock from the start."""
    await _seed(db_url)
    context = {"league_id": 1}
    async with engines.session():
        async with transaction():
            statement_records.clear()
            if db_url.startswith("postgres"):
                await players.create(context, {"name": "Ada", "team_id": 1})
            else:
                with pytest.raises(RuntimeError) as refused:
                    await players.create(context, {"name": "Ada", "team_id": 1})
                assert str(refused.value) == DEFERRED_ROOT
                assert statement_records == []
            await unruled_players.create(context, {"name": "Bo", "team_id": 1})
        async with transaction(immediate=True):
            await players.create(context, {"name": "Cy", "team_id": 1})
    expected = {"Nine": 1, "Bo": 1, "Cy": 1}
    if db_url.startswith("postgres"):
        expected["Ada"] = 1
    assert await _stored() == expected
