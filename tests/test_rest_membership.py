"""A tournament's players served as its many-to-many membership.

```python
players_router = FastAPIRouter(players, prefix="/players", context=player_context)
tournaments_router = FastAPIRouter(
    tournaments, prefix="/tournaments", children={"players": players_router}
)
```

`GET /tournaments/1/players` is the players resource's page of the
tournament's members, `PUT /tournaments/1/players/9` links player 9 and
`DELETE` at the same path unlinks it, both answering 204. The tournament is
locked and the player checked under each side's own scope before any link is
written, so a hidden or missing row on either side is a 404.
"""

import asyncio
import contextvars
import functools
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar, Request
from litestar import get as litestar_get
from litestar.connection import ASGIConnection
from litestar.di import NamedDependency, Provide
from litestar.exceptions import PermissionDeniedException
from litestar.handlers.base import BaseRouteHandler
from litestar.testing import TestClient as LitestarClient

import ferro
from ferro import (
    Field,
    Forward,
    ManyToMany,
    Model,
    Read,
    Relation,
    Reverse,
    Update,
    engines,
)
from ferro.query.builder import Query
from ferro.raw import execute, fetch_all, fetch_one
from ferro.rest import Resource
from ferro.rest._membership import add_member, remove_member
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter
from tests._pg_lock_wait import named_url, until_a_backend_waits_on_a_lock

pytestmark = [pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality")]

FRAMEWORKS = ["fastapi", "litestar"]
JSON = "application/json"
PROBLEM = "application/problem+json"
LINKS = "membership_tournament_players"


class MembershipClub(Model):
    __ferro_table__ = "membership_club"
    __ferro_dtos__ = {
        "ClubCard": Read(
            lambda membership_club: (membership_club.id, membership_club.name)
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str


class MembershipPlayer(Model):
    __ferro_table__ = "membership_player"
    __ferro_dtos__ = {
        "PlayerCard": Read(
            lambda membership_player: (
                membership_player.id,
                membership_player.name,
                membership_player.rating,
            ),
            nested={"club": "ClubCard"},
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str
    rating: int
    league: str
    club_id: int | None = Field(default=None, foreign_key=MembershipClub)

    club: Relation[MembershipClub | None] = Forward("club_id")
    tournaments: Relation[list["MembershipTournament"]] = Reverse("players")


class MembershipTournament(Model):
    __ferro_table__ = "membership_tournament"
    __ferro_dtos__ = {
        "TournamentCard": Read(
            lambda membership_tournament: (
                membership_tournament.id,
                membership_tournament.name,
            )
        ),
        "TournamentEdit": Update(
            lambda membership_tournament: (membership_tournament.name,)
        ),
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str
    region: str

    players: Relation[list[MembershipPlayer]] = ManyToMany(through=LINKS)


ClubCard = MembershipClub.dtos()["ClubCard"]
PlayerCard = MembershipPlayer.dtos()["PlayerCard"]
TournamentCard = MembershipTournament.dtos()["TournamentCard"]
TournamentEdit = MembershipTournament.dtos()["TournamentEdit"]

players = Resource(
    MembershipPlayer,
    read=PlayerCard,
    scope={"league": "league"},
    filters=lambda membership_player: (membership_player.club_id,),
    sorts=lambda membership_player: (membership_player.rating,),
)
tournaments = Resource(
    MembershipTournament,
    read=TournamentCard,
    update=TournamentEdit,
    scope={"region": "region"},
    sorts=lambda membership_tournament: (membership_tournament.name,),
)
clubs = Resource(MembershipClub, read=ClubCard)

HEADERS = {"x-region": "east", "x-league": "a"}


def _not_found(model: str, pk: int) -> dict[str, Any]:
    return {
        "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
        "title": "Not found",
        "status": 404,
        "detail": f"No {model} has the id {pk}.",
    }


def _answer(response: Any) -> tuple[int, str, Any]:
    return (
        response.status_code,
        response.headers["content-type"].split(";")[0],
        response.json(),
    )


class Rows:
    """The seeded rows' keys, by name."""

    reds = ada = bob = cy = di = ed = open = cup = far = 0


async def _seed(db_url: str) -> type[Rows]:
    """Open (east) holds Ada, Bob, Cy and Ed; Cup (east) Bob and Di; Far (west) Bob."""
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        reds = await MembershipClub.create(name="Reds")
        made = {
            name: await MembershipPlayer.create(
                name=name, rating=rating, league=league, club_id=club
            )
            for name, rating, league, club in (
                ("Ada", 5, "a", reds.id),
                ("Bob", 9, "a", None),
                ("Cy", 7, "a", reds.id),
                ("Di", 9, "a", None),
                ("Ed", 8, "b", None),
            )
        }
        open_ = await MembershipTournament.create(name="Open", region="east")
        cup = await MembershipTournament.create(name="Cup", region="east")
        far = await MembershipTournament.create(name="Far", region="west")
        await open_.players.add(made["Ada"], made["Bob"], made["Cy"], made["Ed"])
        await cup.players.add(made["Bob"], made["Di"])
        await far.players.add(made["Bob"])
    Rows.reds = reds.id
    Rows.ada, Rows.bob, Rows.cy, Rows.di, Rows.ed = (
        made[name].id for name in ("Ada", "Bob", "Cy", "Di", "Ed")
    )
    Rows.open, Rows.cup, Rows.far = open_.id, cup.id, far.id
    return Rows


async def _links() -> list[tuple[int, int]]:
    async with engines.session():
        rows = await fetch_all(
            f'SELECT "membership_tournament_id" AS t, "membership_player_id" AS p '
            f'FROM "{LINKS}" ORDER BY 1, 2'
        )
    return [(row["t"], row["p"]) for row in rows]


# -- the context functions and checks of each framework ----------------------------------


async def fastapi_tournament_context(
    x_region: str | None = Header(default=None),
) -> dict[str, Any]:
    return {"region": x_region}


async def fastapi_player_context(
    x_league: str | None = Header(default=None),
) -> dict[str, Any]:
    return {"league": x_league}


async def fastapi_no_robots(x_robot: str | None = Header(default=None)) -> None:
    if x_robot == "yes":
        raise HTTPException(403, "No robots")


async def litestar_tournament_context(request: Request) -> dict[str, Any]:
    return {"region": request.headers.get("x-region")}


async def litestar_player_context(request: Request) -> dict[str, Any]:
    return {"league": request.headers.get("x-league")}


def litestar_no_robots(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if connection.headers.get("x-robot") == "yes":
        raise PermissionDeniedException("No robots")


def _app(
    framework: str,
    *,
    tournaments_resource: Resource[Any] = tournaments,
    players_resource: Resource[Any] = players,
    tournament_router: dict[str, Any] | None = None,
    player_router: dict[str, Any] | None = None,
) -> Any:
    """An app serving the tournaments router, with the players router as its child, and the players router."""
    if framework == "fastapi":
        players_router: Any = FastAPIRouter(
            players_resource,
            prefix="/players",
            context=fastapi_player_context,
            **(player_router or {}),
        )
        tournaments_router: Any = FastAPIRouter(
            tournaments_resource,
            prefix="/tournaments",
            context=fastapi_tournament_context,
            children={"players": players_router},
            **(tournament_router or {}),
        )
        served = FastAPI()
        served.include_router(tournaments_router)
        served.include_router(players_router)
        install(served)
        return served
    players_router = LitestarRouter(
        players_resource,
        path="/players",
        context=litestar_player_context,
        **(player_router or {}),
    )
    tournaments_router = LitestarRouter(
        tournaments_resource,
        path="/tournaments",
        context=litestar_tournament_context,
        children={"players": players_router},
        **(tournament_router or {}),
    )
    return Litestar([tournaments_router, players_router], plugins=[FerroPlugin()])


@contextmanager
def _client(framework: str, *, raise_server_exceptions: bool = False, **app: Any):
    if framework == "fastapi":
        with FastAPIClient(
            _app(framework, **app), raise_server_exceptions=raise_server_exceptions
        ) as client:
            yield client
    else:
        with LitestarClient(app=_app(framework, **app)) as client:
            yield client


def _document(framework: str, client: Any) -> dict[str, Any]:
    return client.get(
        "/openapi.json" if framework == "fastapi" else "/schema/openapi.json"
    ).json()


@contextmanager
def _errors_logged() -> Iterator[list[logging.LogRecord]]:
    """The records `ferro.rest` logs at ERROR; Litestar resets the root handlers at startup."""
    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("ferro.rest")
    keep = Keep(logging.ERROR)
    logger.addHandler(keep)
    try:
        yield records
    finally:
        logger.removeHandler(keep)


# -- the resource's own member_of= ---------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_page_member_of_pages_one_owners_members_under_the_scope(db_url):
    rows = await _seed(db_url)
    east_a = {"league": "a", "region": "east"}
    async with engines.session():
        first = await players.page(
            east_a,
            sort="-rating",
            limit=2,
            member_of=(tournaments, "players", rows.open),
        )
        rest = await players.page(
            east_a,
            sort="-rating",
            limit=2,
            after=first.next_cursor,
            member_of=(tournaments, "players", rows.open),
        )
        entered = await tournaments.page(
            east_a,
            sort="name",
            member_of=(players, "tournaments", rows.bob),
        )

    listed = first.items + rest.items
    assert [type(card) for card in listed] == [PlayerCard] * 3
    assert [card.name for card in first.items] == ["Bob", "Cy"]
    assert [card.name for card in rest.items] == ["Ada"]
    assert rest.next_cursor is None
    assert [card.club and card.club.name for card in listed] == [None, "Reds", "Reds"]
    # Bob's tournaments in the east region: Far is in the west.
    assert [card.name for card in entered.items] == ["Cup", "Open"]


async def fastapi_entrant_context(
    x_region: str | None = Header(default=None),
    x_league: str | None = Header(default=None),
) -> dict[str, Any]:
    return {"region": x_region, "league": x_league}


async def litestar_entrant_context(request: Request) -> dict[str, Any]:
    return {
        "region": request.headers.get("x-region"),
        "league": request.headers.get("x-league"),
    }


def _with_entrants(framework: str) -> Any:
    """The membership app, with a hand-written route paging a tournament's entrants."""
    served = _app(framework)
    if framework == "fastapi":

        @served.get("/tournaments/{tournament_id}/entrants")
        async def entrants(
            tournament_id: int, context=Depends(fastapi_entrant_context)
        ) -> list[str]:
            async with engines.session():
                page = await players.page(
                    context, member_of=(tournaments, "players", tournament_id)
                )
            return [card.name for card in page.items]

        return served

    @litestar_get(
        "/tournaments/{tournament_id:int}/entrants",
        dependencies={"context": Provide(litestar_entrant_context)},
    )
    async def entrants_litestar(
        tournament_id: int, context: NamedDependency[dict[str, Any]]
    ) -> list[str]:
        async with engines.session():
            page = await players.page(
                context, member_of=(tournaments, "players", tournament_id)
            )
        return [card.name for card in page.items]

    served.register(entrants_litestar)
    return served


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_hand_written_member_of_route_answers_a_hidden_tournament_as_its_get(
    db_url, framework, statement_records
):
    rows = await _seed(db_url)
    app = _with_entrants(framework)
    client_of = (
        functools.partial(FastAPIClient, app, raise_server_exceptions=False)
        if framework == "fastapi"
        else functools.partial(LitestarClient, app=app)
    )
    with client_of() as client:
        opened = _answer(
            client.get(f"/tournaments/{rows.open}/entrants", headers=HEADERS)
        )
        statement_records.clear()
        far = _answer(client.get(f"/tournaments/{rows.far}/entrants", headers=HEADERS))
        far_members_read = [
            record.sql
            for record in statement_records
            if "membership_player" in record.sql
        ]
        far_got = _answer(client.get(f"/tournaments/{rows.far}", headers=HEADERS))
        missing = _answer(client.get("/tournaments/999/entrants", headers=HEADERS))

    # Ed is in league b; the rest in primary-key order.
    assert opened == (200, JSON, ["Ada", "Bob", "Cy"])
    assert (
        far == far_got == (404, PROBLEM, _not_found("MembershipTournament", rows.far))
    )
    assert far_members_read == []
    assert missing == (404, PROBLEM, _not_found("MembershipTournament", 999))


# -- one request/answer table, on both frameworks ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_membership_request_table_answers_alike_on_both_frameworks(
    db_url, framework
):
    rows = await _seed(db_url)
    members = f"/tournaments/{rows.open}/players"
    di = f"{members}/{rows.di}"
    answers = []
    with _client(framework) as client:

        def names() -> list[str]:
            listed = client.get(members, params={"sort": "-rating"}, headers=HEADERS)
            return [card["name"] for card in listed.json()["items"]]

        listed = client.get(members, params={"sort": "-rating"}, headers=HEADERS)
        answers.append(_answer(listed))
        first = client.get(
            members, params={"sort": "-rating", "page[limit]": 2}, headers=HEADERS
        ).json()
        rest = client.get(
            members,
            params={
                "sort": "-rating",
                "page[limit]": 2,
                "page[after]": first["next_cursor"],
            },
            headers=HEADERS,
        ).json()
        in_club = client.get(
            members,
            params={"sort": "-rating", "filter[club_id]": rows.reds},
            headers=HEADERS,
        ).json()
        async with engines.session():
            direct = await players.page(
                {"league": "a", "region": "east"},
                sort="-rating",
                member_of=(tournaments, "players", rows.open),
            )
        for send in (client.put, client.put):
            sent = send(di, headers=HEADERS)
            answers.append((sent.status_code, sent.text))
        after_put = names()
        links_after_put = await _links()
        for send in (client.delete, client.delete):
            sent = send(di, headers=HEADERS)
            answers.append((sent.status_code, sent.text))
        after_delete = names()

    bob = {"id": rows.bob, "name": "Bob", "rating": 9, "club": None}
    reds = {"id": rows.reds, "name": "Reds"}
    cy = {"id": rows.cy, "name": "Cy", "rating": 7, "club": reds}
    ada = {"id": rows.ada, "name": "Ada", "rating": 5, "club": reds}
    assert answers == [
        (200, JSON, {"items": [bob, cy, ada], "next_cursor": None}),
        (204, ""),
        (204, ""),
        (204, ""),
        (204, ""),
    ]
    assert [card["name"] for card in first["items"] + rest["items"]] == [
        "Bob",
        "Cy",
        "Ada",
    ]
    assert rest["next_cursor"] is None
    assert in_club == {"items": [cy, ada], "next_cursor": None}
    # A route you write answers what the generated one does.
    assert [card.model_dump() for card in direct.items] == [bob, cy, ada]
    assert after_put == ["Bob", "Di", "Cy", "Ada"]
    assert links_after_put.count((rows.open, rows.di)) == 1
    assert after_delete == ["Bob", "Cy", "Ada"]


# -- hidden and missing rows on either side ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_hidden_or_missing_row_on_either_side_is_a_404_and_writes_no_link(
    db_url, framework, statement_records
):
    rows = await _seed(db_url)
    before = await _links()
    cases = [
        (rows.open, rows.ed, "MembershipPlayer", rows.ed),
        (rows.open, 999, "MembershipPlayer", 999),
        (rows.far, rows.bob, "MembershipTournament", rows.far),
        (999, rows.bob, "MembershipTournament", 999),
    ]
    with _client(framework) as client:
        statement_records.clear()
        answers = [
            (
                _answer(send(f"/tournaments/{t}/players/{p}", headers=HEADERS)),
                (404, PROBLEM, _not_found(model, pk)),
            )
            for t, p, model, pk in cases
            for send in (client.put, client.delete)
        ]
        answers.extend(
            (
                _answer(client.get(f"/tournaments/{pk}/players", headers=HEADERS)),
                (404, PROBLEM, _not_found("MembershipTournament", pk)),
            )
            for pk in (rows.far, 999)
        )
        writes = [
            record.operation
            for record in statement_records
            if record.operation in ("m2m_add", "m2m_remove")
        ]

    for got, expected in answers:
        assert got == expected
    assert writes == []
    assert await _links() == before


# -- the routes each resource serves ----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_writes_follow_the_parents_update_and_the_list_the_childs_page(
    db_url, framework
):
    rows = await _seed(db_url)
    read_only = Resource(
        MembershipTournament, read=TournamentCard, scope={"region": "region"}
    )
    without_page = Resource(
        MembershipPlayer,
        read=PlayerCard,
        scope={"league": "league"},
        routes=("get",),
    )
    before = await _links()
    di = f"/tournaments/{rows.open}/players/{rows.di}"
    with _client(framework, tournaments_resource=read_only) as client:
        document = _document(framework, client)
        refused = client.put(di, headers=HEADERS)
    links_after_refused = await _links()
    with _client(framework, players_resource=without_page) as client:
        listless = _document(framework, client)
        unlisted = client.get(f"/tournaments/{rows.open}/players", headers=HEADERS)
        added = client.put(di, headers=HEADERS)

    item = "/tournaments/{id}/players/{membership_player_id}"
    assert item not in document["paths"]
    assert set(document["paths"]["/tournaments/{id}/players"]) == {"get"}
    assert refused.status_code in (404, 405), refused.text
    assert links_after_refused == before
    assert "/tournaments/{id}/players" not in listless["paths"]
    assert set(listless["paths"][item]) == {"put", "delete"}
    assert unlisted.status_code in (404, 405), unlisted.text
    assert added.status_code == 204, added.text


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_each_apps_document_lists_the_membership_answers(framework):
    if framework == "fastapi":
        document = FastAPIClient(_app(framework)).get("/openapi.json").json()
    else:
        with LitestarClient(app=_app(framework)) as client:
            document = _document(framework, client)
    listed = document["paths"]["/tournaments/{id}/players"]
    member = document["paths"]["/tournaments/{id}/players/{membership_player_id}"]
    assert set(listed) == {"get"}
    assert (
        listed["get"]["responses"]["200"]
        == (document["paths"]["/players"]["get"]["responses"]["200"])
    )
    assert set(member) == {"put", "delete"}
    for operation in member.values():
        responses = operation["responses"]
        assert "content" not in responses["204"], responses
        assert set(responses["404"]["content"]) == {PROBLEM}, responses


# -- both routers' checks ---------------------------------------------------------------


def _check(framework: str) -> dict[str, Any]:
    if framework == "fastapi":
        return {"dependencies": [Depends(fastapi_no_robots)]}
    return {"guards": [litestar_no_robots]}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize("checked", ["tournaments", "players"])
async def test_each_routers_check_refuses_every_membership_route(
    db_url, framework, checked, statement_records
):
    rows = await _seed(db_url)
    on = "tournament_router" if checked == "tournaments" else "player_router"
    robot = {**HEADERS, "x-robot": "yes"}
    members = f"/tournaments/{rows.open}/players"
    with _client(framework, **{on: _check(framework)}) as client:
        own = _answer(client.get(f"/{checked}", headers=robot))
        statement_records.clear()
        refused = [
            _answer(client.get(members, headers=robot)),
            _answer(client.put(f"{members}/{rows.di}", headers=robot)),
            _answer(client.delete(f"{members}/{rows.ada}", headers=robot)),
        ]
        fetched = [r for r in statement_records if r.operation == "fetch"]
        allowed = client.get(members, headers=HEADERS)

    assert own[0] == 403
    assert refused == [own, own, own]
    assert fetched == []
    assert allowed.status_code == 200, allowed.text


# -- changes at once ----------------------------------------------------------------------


def _racing(db_url: str) -> tuple[str, str | None]:
    """The URL two racing changes connect with, and the name their backends carry on Postgres.

    SQLite has no activity to watch and needs none: `BEGIN IMMEDIATE` makes
    the second change wait for the first before its first statement.
    """
    return named_url(db_url) if db_url.startswith("postgres") else (db_url, None)


def _hold_each_step_for_the_other(
    monkeypatch: pytest.MonkeyPatch, name: str | None
) -> None:
    """Hold each of two changes after its locked fetch, and after its check, until the other gets there too or waits on a lock.

    `name` is the `application_name` of the changes' Postgres backends; with
    `None`, on SQLite, nothing is held.
    """
    if name is None:
        return

    def held(method: Any, applies: Any) -> Any:
        arrived = 0
        both = asyncio.Event()

        async def run_then_wait(self: Query[Any], *args: Any, **kwargs: Any) -> Any:
            nonlocal arrived
            result = await method(self, *args, **kwargs)
            if applies(self):
                arrived += 1
                if arrived == 2:
                    both.set()
                await until_a_backend_waits_on_a_lock(name, unless=both)
            return result

        return run_then_wait

    monkeypatch.setattr(
        Query, "first", held(Query.first, lambda query: query._for_update)
    )
    monkeypatch.setattr(Query, "exists", held(Query.exists, lambda query: True))


async def _changed_at_once(*changes: Any) -> list[Any]:
    async def run(change: Any) -> None:
        async with engines.session():
            await change()

    return await asyncio.gather(*(run(c) for c in changes), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("second", ["tournament side", "player side"])
async def test_two_concurrent_adds_of_one_pair_both_return_and_leave_one_link(
    db_url, monkeypatch, second
):
    """The second add runs through the same relation, or through the player's side of it."""
    url, name = _racing(db_url)
    rows = await _seed(url)
    _hold_each_step_for_the_other(monkeypatch, name)

    from_tournament = functools.partial(
        add_member,
        tournaments,
        "players",
        players,
        owner_context={"region": "east"},
        owner_pk=rows.open,
        child_context={"league": "a"},
        child_pk=rows.di,
    )
    from_player = functools.partial(
        add_member,
        players,
        "tournaments",
        tournaments,
        owner_context={"league": "a"},
        owner_pk=rows.di,
        child_context={"region": "east"},
        child_pk=rows.open,
    )
    results = await _changed_at_once(
        from_tournament,
        from_tournament if second == "tournament side" else from_player,
    )

    assert results == [None, None]
    assert (await _links()).count((rows.open, rows.di)) == 1


class MembershipTeam(Model):
    """A team and its fans: one relation of a pair whose other model declares its own."""

    __ferro_table__ = "membership_team"
    __ferro_dtos__ = {"TeamCard": Read(lambda membership_team: (membership_team.id,))}

    id: int | None = Field(default=None, primary_key=True)

    fans: Relation[list["MembershipFan"]] = ManyToMany(through="membership_team_fans")


class MembershipFan(Model):
    __ferro_table__ = "membership_fan"
    __ferro_dtos__ = {"FanCard": Read(lambda membership_fan: (membership_fan.id,))}

    id: int | None = Field(default=None, primary_key=True)

    blocked: Relation[list[MembershipTeam]] = ManyToMany(
        through="membership_fan_blocked"
    )


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_adds_through_two_relations_of_one_pair_at_once_both_return(
    db_url, monkeypatch
):
    """A fan joins a team's fans while blocking the team, each through its own model's relation."""
    url, name = _racing(db_url)
    await ferro.connect(url, auto_migrate=True)
    async with engines.session():
        team = await MembershipTeam.create()
        fan = await MembershipFan.create()
    teams = Resource(MembershipTeam, read=MembershipTeam.dtos()["TeamCard"])
    fans = Resource(MembershipFan, read=MembershipFan.dtos()["FanCard"])
    _hold_each_step_for_the_other(monkeypatch, name)

    results = await _changed_at_once(
        functools.partial(
            add_member,
            teams,
            "fans",
            fans,
            owner_context={},
            owner_pk=team.id,
            child_context={},
            child_pk=fan.id,
        ),
        functools.partial(
            add_member,
            fans,
            "blocked",
            teams,
            owner_context={},
            owner_pk=fan.id,
            child_context={},
            child_pk=team.id,
        ),
    )

    assert results == [None, None]
    async with engines.session():
        assert [row.id for row in await team.fans.all()] == [fan.id]
        assert [row.id for row in await fan.blocked.all()] == [team.id]


# -- the owner row's lock, and a member deleted under a link ----------------------------------


def _change(side: str, change: Any, rows: type[Rows]) -> Any:
    """A membership change of Open and Di, through the tournament's relation or the player's."""
    if side == "tournament side":
        return functools.partial(
            change,
            tournaments,
            "players",
            players,
            owner_context={"region": "east"},
            owner_pk=rows.open,
            child_context={"league": "a"},
            child_pk=rows.di,
        )
    return functools.partial(
        change,
        players,
        "tournaments",
        tournaments,
        owner_context={"league": "a"},
        owner_pk=rows.di,
        child_context={"region": "east"},
        child_pk=rows.open,
    )


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("change", [add_member, remove_member], ids=["add", "remove"])
@pytest.mark.parametrize("side", ["tournament side", "player side"])
async def test_a_membership_change_locks_its_owner_row_and_reads_the_member(
    db_url, statement_records, change, side
):
    rows = await _seed(db_url)
    owner = (
        "membership_tournament" if side == "tournament side" else "membership_player"
    )
    statement_records.clear()
    async with engines.session():
        await _change(side, change, rows)()
    sent = [r.sql for r in statement_records if r.operation != "catalog"]
    [owner_fetch, member_check] = [sql for sql in sent if sql.startswith("SELECT")]

    assert f'FROM "{owner}"' in owner_fetch, owner_fetch
    if db_url.startswith("postgres"):
        assert owner_fetch.endswith(f' FOR NO KEY UPDATE OF "{owner}"'), owner_fetch
    else:
        assert sent.index("BEGIN IMMEDIATE") < sent.index(owner_fetch), sent
    assert " FOR " not in member_check, member_check


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_member_deleted_between_its_check_and_its_link_is_a_404(
    db_url, monkeypatch, framework
):
    """Another transaction deletes the player after the PUT found it and before the link is written."""
    rows = await _seed(db_url)
    async with engines.session():
        gone = await MembershipPlayer.create(name="Gil", rating=3, league="a")
    checked = Query.exists

    async def delete_after_the_check(self: Query[Any]) -> bool:
        async def delete() -> None:
            async with engines.session():
                await MembershipPlayer.where(
                    lambda membership_player: membership_player.id == gone.id
                ).delete()

        found = await checked(self)
        # A fresh context, so the delete runs and commits in its own session.
        await asyncio.create_task(delete(), context=contextvars.Context())
        return found

    monkeypatch.setattr(Query, "exists", delete_after_the_check)
    with _errors_logged() as logged, _client(framework) as client:
        answer = client.put(
            f"/tournaments/{rows.open}/players/{gone.id}", headers=HEADERS
        )

    assert _answer(answer) == (404, PROBLEM, _not_found("MembershipPlayer", gone.id))
    assert logged == []
    assert (rows.open, gone.id) not in await _links()


# -- a member table the database role can only read ----------------------------------------

READER_PASSWORD = "membership-reader"


def _role_url(db_url: str, role: str) -> str:
    parsed = urlparse(db_url)
    netloc = (
        f"{quote(role, safe='')}:{quote(READER_PASSWORD, safe='')}@{parsed.hostname}"
    )
    if parsed.port:
        netloc += f":{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_member_whose_table_the_role_can_only_read_is_linked_and_unlinked(
    db_url, pg_role, framework
):
    """The tournaments router runs as a role with SELECT alone on the players' table."""
    rows = await _seed(db_url)
    role = pg_role("reader")
    async with engines.session():
        schema = (await fetch_one("SELECT current_schema() AS s"))["s"]
        await execute(
            f"CREATE ROLE \"{role}\" LOGIN NOSUPERUSER PASSWORD '{READER_PASSWORD}'"
        )
        await execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
        await execute(f'GRANT SELECT ON "membership_player" TO "{role}"')
        await execute(f'GRANT SELECT, UPDATE ON "membership_tournament" TO "{role}"')
        await execute(f'GRANT SELECT, INSERT, DELETE ON "{LINKS}" TO "{role}"')
    await ferro.connect(_role_url(db_url, role), name="reader")
    path = f"/tournaments/{rows.cup}/players/{rows.ada}"

    reader = {"using": "reader"}
    with _client(framework, tournament_router=reader, player_router=reader) as client:
        added = client.put(path, headers=HEADERS)
        linked = await _links()
        removed = client.delete(path, headers=HEADERS)

    assert (added.status_code, removed.status_code) == (204, 204), added.text
    assert (rows.cup, rows.ada) in linked
    assert (rows.cup, rows.ada) not in await _links()


# -- the session a membership route runs in ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize("required_on", ["tournaments", "players"])
async def test_membership_routes_require_a_session_when_either_router_does(
    db_url, framework, required_on
):
    """A membership PUT with no session is refused whichever router requires one."""
    rows = await _seed(db_url)
    before = await _links()
    path = f"/tournaments/{rows.open}/players/{rows.di}"
    options = {
        "tournament_router": {"require_session": required_on == "tournaments"},
        "player_router": {"require_session": required_on == "players"},
    }
    if framework == "fastapi":
        with _client(framework, raise_server_exceptions=True, **options) as client:
            with pytest.raises(RuntimeError) as raised:
                client.put(path, headers=HEADERS)
        refused = str(raised.value)
    else:
        with _errors_logged() as logged, _client(framework, **options) as client:
            status = client.put(path, headers=HEADERS).status_code
        assert status == 500
        refused = " ".join(record.getMessage() for record in logged)
    assert "require_session=True" in refused, refused
    assert await _links() == before


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_membership_routers_naming_two_connections_are_refused_when_built(framework):
    with pytest.raises(TypeError) as refused:
        _app(
            framework,
            tournament_router={"using": "elsewhere"},
            player_router={"using": "other"},
        )
    assert (
        "names the connection 'elsewhere' and the players router names 'other'"
        in str(refused.value)
    ), refused.value


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize(
    ("tournaments_on", "players_on"),
    [("reports", None), (None, "reports")],
    ids=["parent only", "child only"],
)
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_membership_routes_run_on_the_connection_either_router_names(
    db_url, framework, tournaments_on, players_on, statement_records
):
    rows = await _seed(db_url)
    await ferro.connect(db_url, name="reports")
    statement_records.clear()
    with _client(
        framework,
        tournament_router={"using": tournaments_on},
        player_router={"using": players_on},
    ) as client:
        added = client.put(
            f"/tournaments/{rows.open}/players/{rows.di}", headers=HEADERS
        )
        listed = client.get(f"/tournaments/{rows.open}/players", headers=HEADERS)
    connections = {record.connection for record in statement_records}
    assert added.status_code == 204, added.text
    assert listed.status_code == 200, listed.text
    assert statement_records
    assert connections == {"reports"}, connections
    assert (rows.open, rows.di) in await _links()


# -- refusals -----------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_member_of_names_the_models_many_to_many_relations(db_url):
    await _seed(db_url)
    async with engines.session():
        with pytest.raises(TypeError) as not_many:
            await players.page({"league": "a"}, member_of=(tournaments, "name", 1))
        with pytest.raises(TypeError) as other_target:
            await players.page({"league": "a"}, member_of=(players, "tournaments", 1))

    assert "MembershipTournament.name" in str(not_many.value)
    assert "players (to MembershipPlayer)" in str(not_many.value)
    assert "MembershipPlayer.tournaments relates MembershipTournament" in str(
        other_target.value
    )
    for refusal in (not_many, other_target):
        assert "Fix it" in str(refusal.value), refusal.value


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_member_of_given_a_model_is_refused_naming_the_resource_form(
    db_url, statement_records
):
    rows = await _seed(db_url)
    context = {"league": "a", "region": "east"}
    statement_records.clear()
    async with engines.session():
        with pytest.raises(TypeError) as a_model:
            await players.page(
                context, member_of=(MembershipTournament, "players", rows.open)
            )
        with pytest.raises(TypeError) as a_name:
            await players.page(context, member_of=("tournaments", "players", rows.open))

    assert "MembershipTournament" in str(a_model.value)
    assert "'tournaments'" in str(a_name.value)
    for refusal in (a_model, a_name):
        assert "Resource" in str(refusal.value), refusal.value
        assert "Fix it" in str(refusal.value), refusal.value
    assert statement_records == []


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_many_to_many_entry_over_another_models_router_is_refused(framework):
    if framework == "fastapi":
        clubs_router: Any = FastAPIRouter(clubs, prefix="/clubs")
        build: Any = lambda: FastAPIRouter(  # noqa: E731
            tournaments,
            prefix="/tournaments",
            context=fastapi_tournament_context,
            children={"players": clubs_router},
        )
    else:
        clubs_router = LitestarRouter(clubs, path="/clubs")
        build = lambda: LitestarRouter(  # noqa: E731
            tournaments,
            path="/tournaments",
            context=litestar_tournament_context,
            children={"players": clubs_router},
        )
    with pytest.raises(TypeError) as refused:
        build()
    router = "FastAPIRouter" if framework == "fastapi" else "LitestarRouter"
    assert str(refused.value) == (
        f"{router}(children={{'players': ...}}): MembershipTournament.players "
        f"relates MembershipPlayer, and the router given serves MembershipClub. "
        f"Fix it: pass the {router} that serves MembershipPlayer."
    )


class MembershipSeries(Model):
    """A model whose own key has the name of the players' member parameter."""

    __ferro_table__ = "membership_series"
    __ferro_dtos__ = {
        "SeriesCard": Read(
            lambda membership_series: (
                membership_series.membership_player_id,
                membership_series.name,
            )
        ),
        "SeriesEdit": Update(lambda membership_series: (membership_series.name,)),
    }

    membership_player_id: int | None = Field(default=None, primary_key=True)
    name: str

    players: Relation[list[MembershipPlayer]] = ManyToMany(
        through="membership_series_players"
    )


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_parent_key_named_as_the_member_parameter_is_refused(framework):
    series = Resource(
        MembershipSeries,
        read=MembershipSeries.dtos()["SeriesCard"],
        update=MembershipSeries.dtos()["SeriesEdit"],
    )
    with pytest.raises(TypeError) as refused:
        if framework == "fastapi":
            child: Any = FastAPIRouter(
                players, prefix="/players", context=fastapi_player_context
            )
            FastAPIRouter(series, prefix="/series", children={"players": child})
        else:
            child = LitestarRouter(
                players, path="/players", context=litestar_player_context
            )
            LitestarRouter(series, path="/series", children={"players": child})
    router = "FastAPIRouter" if framework == "fastapi" else "LitestarRouter"
    assert str(refused.value) == (
        f"{router}(children={{'players': ...}}): MembershipSeries's primary key "
        f"membership_player_id has the name of the path parameter that names one "
        f"of its players, so /{{membership_player_id}}/players/"
        f"{{membership_player_id}} would read one parameter twice. Fix it: "
        f"rename MembershipSeries.membership_player_id, or leave 'players' out "
        f"of children=."
    ), refused.value


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_children_key_naming_no_relation_lists_the_many_to_many_ones(framework):
    with pytest.raises(TypeError) as refused:
        if framework == "fastapi":
            child: Any = FastAPIRouter(
                players, prefix="/players", context=fastapi_player_context
            )
            FastAPIRouter(
                tournaments,
                prefix="/tournaments",
                context=fastapi_tournament_context,
                children={"playerz": child},
            )
        else:
            child = LitestarRouter(
                players, path="/players", context=litestar_player_context
            )
            LitestarRouter(
                tournaments,
                path="/tournaments",
                context=litestar_tournament_context,
                children={"playerz": child},
            )
    message = str(refused.value)
    assert "players (to MembershipPlayer)" in message, message
    assert "Fix it: name one of them" in message, message
