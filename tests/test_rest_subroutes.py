"""A team's players served under the team, with the players router's own checks.

```python
players_router = FastAPIRouter(
    players, prefix="/players", context=player_context, dependencies=[Depends(require_coach)]
)
teams_router = FastAPIRouter(
    teams, prefix="/teams", context=team_context, children={"players": players_router}
)
```

`GET /teams/1/players` is the players resource's page with `team_id` fixed to
1, and `POST /teams/1/players` its create with `team_id` filled from the path.
The team is fetched first through the teams resource's get, so a missing or
hidden team is a 404. Each sub-route runs the checks of both routers and reads
each side's rows under that side's own context.
"""

import logging
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any, ClassVar

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar, Request
from litestar.connection import ASGIConnection
from litestar.di import NamedDependency, Provide
from litestar.exceptions import NotAuthorizedException, PermissionDeniedException
from litestar.handlers.base import BaseRouteHandler
from litestar.middleware import ASGIMiddleware
from litestar.testing import TestClient as LitestarClient

import ferro
from ferro import (
    Field,
    Forward,
    Model,
    Read,
    Relation,
    Reverse,
    RowPolicy,
    RowSecurity,
    Update,
    Write,
    engines,
)
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter

pytestmark = [
    pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality"),
    pytest.mark.filterwarnings("ignore:ferro auto-migrate.*row-level security"),
]

FRAMEWORKS = ["fastapi", "litestar"]
JSON = "application/json"
PROBLEM = "application/problem+json"


class SubrouteTeam(Model):
    __ferro_table__ = "subroute_team"
    __ferro_dtos__ = {"TeamCard": Read(lambda team: (team.id, team.name))}

    id: int | None = Field(default=None, primary_key=True)
    name: str
    league_id: str | None = None

    players: Relation[list["SubroutePlayer"]] = Reverse("team_id")
    badges: Relation[list["SubrouteBadge"]] = Reverse("team_id")


class SubroutePlayer(Model):
    __ferro_table__ = "subroute_player"
    __ferro_dtos__ = {
        "PlayerCard": Read(lambda player: (player.id, player.name, player.team_id)),
        "PlayerCreate": Write(lambda player: (player.name,)),
        "PlayerSigned": Write(lambda player: (player.name, player.team_id)),
        "PlayerMove": Update(lambda player: (player.team_id,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str
    team_id: int = Field(foreign_key=SubrouteTeam)
    club_id: str | None = None

    team: Relation[SubrouteTeam] = Forward("team_id")


class SubrouteArticle(Model):
    __ferro_table__ = "subroute_article"
    __ferro_dtos__ = {"ArticleCard": Read(lambda article: (article.id, article.title))}

    id: int | None = Field(default=None, primary_key=True)
    title: str


class SubrouteBadge(Model):
    """A model with row security, which SQLite would serve unfiltered."""

    __ferro_table__ = "subroute_badge"
    __ferro_dtos__ = {"BadgeCard": Read(lambda badge: (badge.id, badge.team_id))}
    __ferro_rls__: ClassVar = RowSecurity(
        RowPolicy(column="tenant_id", setting="app.tenant_id")
    )

    id: int | None = Field(default=None, primary_key=True)
    tenant_id: int
    team_id: int = Field(foreign_key=SubrouteTeam)


class SubrouteLeague(Model):
    """A parent model with row security, which SQLite would serve unfiltered."""

    __ferro_table__ = "subroute_league"
    __ferro_dtos__ = {"LeagueCard": Read(lambda league: (league.id,))}
    __ferro_rls__: ClassVar = RowSecurity(
        RowPolicy(column="tenant_id", setting="app.tenant_id")
    )

    id: int | None = Field(default=None, primary_key=True)
    tenant_id: int

    clubs: Relation[list["SubrouteClub"]] = Reverse("league_id")


class SubrouteClub(Model):
    __ferro_table__ = "subroute_club"
    __ferro_dtos__ = {
        "ClubCard": Read(lambda club: (club.id, club.league_id)),
        "ClubSigned": Write(lambda club: (club.league_id,)),
        "ClubMove": Update(lambda club: (club.league_id,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    league_id: int = Field(foreign_key=SubrouteLeague)


class SubrouteRegion(Model):
    """A squad's parent, so a squads resource can have a parent rule of its own."""

    __ferro_table__ = "subroute_region"
    __ferro_dtos__ = {"RegionCard": Read(lambda region: (region.id,))}

    id: int | None = Field(default=None, primary_key=True)


class SubrouteSquad(Model):
    __ferro_table__ = "subroute_squad"
    __ferro_dtos__ = {"SquadCard": Read(lambda squad: (squad.id, squad.region_id))}

    id: int | None = Field(default=None, primary_key=True)
    region_id: int = Field(foreign_key=SubrouteRegion)

    players: Relation[list["SubrouteSquadPlayer"]] = Reverse("squad_id")


class SubrouteSquadPlayer(Model):
    __ferro_table__ = "subroute_squad_player"
    __ferro_dtos__ = {
        "SquadPlayerCard": Read(
            lambda squad_player: (squad_player.id, squad_player.squad_id)
        ),
        "SquadPlayerSigned": Write(
            lambda squad_player: (squad_player.name, squad_player.squad_id)
        ),
        "SquadPlayerMove": Update(lambda squad_player: (squad_player.squad_id,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str
    squad_id: int = Field(foreign_key=SubrouteSquad)


TeamCard = SubrouteTeam.dtos()["TeamCard"]
PlayerCard = SubroutePlayer.dtos()["PlayerCard"]
PlayerCreate = SubroutePlayer.dtos()["PlayerCreate"]
PlayerSigned = SubroutePlayer.dtos()["PlayerSigned"]
PlayerMove = SubroutePlayer.dtos()["PlayerMove"]

teams = Resource(SubrouteTeam, read=TeamCard)
players = Resource(SubroutePlayer, read=PlayerCard, create=PlayerCreate)
scoped_teams = Resource(SubrouteTeam, read=TeamCard, scope={"league_id": "league"})
scoped_players = Resource(
    SubroutePlayer, read=PlayerCard, create=PlayerCreate, scope={"club_id": "club"}
)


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


async def _seed(db_url: str) -> None:
    """Teams 1 (league l1) and 2 (league l2); Ada, Bea (club c1) and Cy (c2) in team 1, Dee in team 2."""
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await SubrouteTeam.bulk_create(
            [
                SubrouteTeam(name="Owls", league_id="l1"),
                SubrouteTeam(name="Hawks", league_id="l2"),
            ]
        )
        await SubroutePlayer.bulk_create(
            [
                SubroutePlayer(name="Ada", team_id=1, club_id="c1"),
                SubroutePlayer(name="Bea", team_id=1, club_id="c1"),
                SubroutePlayer(name="Cy", team_id=1, club_id="c2"),
                SubroutePlayer(name="Dee", team_id=2, club_id="c1"),
            ]
        )


def _app(
    framework: str,
    *,
    teams_resource: Resource[Any] = teams,
    players_resource: Resource[Any] = players,
    team_router: dict[str, Any] | None = None,
    player_router: dict[str, Any] | None = None,
    app: dict[str, Any] | None = None,
) -> Any:
    """An app serving the teams router, with the players router as its child, and the players router."""
    if framework == "fastapi":
        players_router: Any = FastAPIRouter(
            players_resource, prefix="/players", **(player_router or {})
        )
        teams_router: Any = FastAPIRouter(
            teams_resource,
            prefix="/teams",
            children={"players": players_router},
            **(team_router or {}),
        )
        served = FastAPI(**(app or {}))
        served.include_router(teams_router)
        served.include_router(players_router)
        install(served)
        return served
    players_router = LitestarRouter(
        players_resource, path="/players", **(player_router or {})
    )
    teams_router = LitestarRouter(
        teams_resource,
        path="/teams",
        children={"players": players_router},
        **(team_router or {}),
    )
    return Litestar(
        [teams_router, players_router], plugins=[FerroPlugin()], **(app or {})
    )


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


calls: list[str] = []


# -- Litestar copies the child router's guards and dependencies onto the sub-route ----


def litestar_user(request: Request) -> dict[str, Any]:
    calls.append("current_user")
    return {
        "league": request.headers.get("x-league"),
        "club": request.headers.get("x-club"),
    }


def roster() -> str:
    calls.append("roster")
    return "spring"


async def litestar_team_context(
    current_user: NamedDependency[dict[str, Any]],
) -> dict[str, Any]:
    calls.append("team_context")
    return {"league": current_user["league"], "club": "c1"}


async def litestar_player_context(
    current_user: NamedDependency[dict[str, Any]], roster: NamedDependency[str]
) -> dict[str, Any]:
    calls.append("player_context")
    assert roster == "spring"
    return {"club": current_user["club"]}


def require_coach(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if connection.headers.get("x-coach") != "yes":
        raise NotAuthorizedException("coaches only")


def require_member(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if connection.headers.get("x-member") != "yes":
        raise PermissionDeniedException("members only")


def _litestar_checked(team_context: Any, player_context: Any, user_on: str) -> Any:
    user = {"current_user": Provide(litestar_user, sync_to_thread=False)}
    return {
        "teams_resource": scoped_teams,
        "players_resource": scoped_players,
        "team_router": {
            "context": team_context,
            "guards": [require_coach],
            "dependencies": user if user_on == "routers" else {},
        },
        "player_router": {
            "context": player_context,
            "guards": [require_member],
            "dependencies": {
                "roster": Provide(roster, sync_to_thread=False),
                **(user if user_on == "routers" else {}),
            },
        },
        "app": {"dependencies": user if user_on == "app" else {}},
    }


BOTH = {"x-coach": "yes", "x-member": "yes", "x-league": "l1", "x-club": "c2"}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("user_on", ["app", "routers"])
async def test_a_litestar_sub_route_runs_both_routers_checks_and_contexts(
    db_url, user_on
):
    await _seed(db_url)
    app = _litestar_checked(litestar_team_context, litestar_player_context, user_on)
    with _client("litestar", **app) as client:
        calls.clear()
        served = client.get("/teams/1/players", headers=BOTH)
        served_calls = list(calls)
        no_member = client.get("/teams/1/players", headers={**BOTH, "x-member": "no"})
        no_coach = client.get("/teams/1/players", headers={**BOTH, "x-coach": "no"})

    # Team 1 is in the team context's league; Cy is the one player in the player context's club.
    assert _answer(served) == (
        200,
        JSON,
        {"items": [{"id": 3, "name": "Cy", "team_id": 1}], "next_cursor": None},
    )
    assert served_calls.count("current_user") == 1, served_calls
    assert served_calls.count("roster") == 1, served_calls
    assert no_member.status_code == 403, no_member.text
    assert no_coach.status_code == 401, no_coach.text


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_two_litestar_routers_given_one_context_function_run_it_once(db_url):
    await _seed(db_url)
    app = _litestar_checked(litestar_team_context, litestar_team_context, "app")
    with _client("litestar", **app) as client:
        calls.clear()
        served = client.get("/teams/1/players", headers=BOTH)
        served_calls = list(calls)

    # Both sides read the team context: club c1.
    assert _answer(served) == (
        200,
        JSON,
        {
            "items": [
                {"id": 1, "name": "Ada", "team_id": 1},
                {"id": 2, "name": "Bea", "team_id": 1},
            ],
            "next_cursor": None,
        },
    )
    assert served_calls.count("team_context") == 1, served_calls


async def fastapi_shared_context(
    x_league: str | None = Header(default=None),
) -> dict[str, Any]:
    calls.append("shared_context")
    return {"league": x_league, "club": "c1"}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_two_fastapi_routers_given_one_context_function_run_it_once(db_url):
    await _seed(db_url)
    app = {
        "teams_resource": scoped_teams,
        "players_resource": scoped_players,
        "team_router": {"context": fastapi_shared_context},
        "player_router": {"context": fastapi_shared_context},
    }
    with _client("fastapi", **app) as client:
        calls.clear()
        served = client.get("/teams/1/players", headers={"x-league": "l1"})
        served_calls = list(calls)

    # Both sides read the one context: team 1 in league l1, players in club c1.
    assert _answer(served) == (
        200,
        JSON,
        {
            "items": [
                {"id": 1, "name": "Ada", "team_id": 1},
                {"id": 2, "name": "Bea", "team_id": 1},
            ],
            "next_cursor": None,
        },
    )
    assert served_calls.count("shared_context") == 1, served_calls


# -- one request/answer table, on both frameworks ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_sub_route_request_table_answers_alike_on_both_frameworks(
    db_url, framework
):
    """Each framework against the same expected table, so they answer alike."""
    await _seed(db_url)
    with _client(framework) as client:
        every = client.get("/teams/1/players")
        first = client.get("/teams/1/players", params={"page[limit]": 2})
        rest = client.get(
            "/teams/1/players",
            params={"page[limit]": 2, "page[after]": first.json()["next_cursor"]},
        )
        created = client.post("/teams/1/players", json={"name": "Grace"})
        missing_list = client.get("/teams/99/players")
        missing_create = client.post("/teams/99/players", json={"name": "Hal"})

    ada, bea, cy = (
        {"id": 1, "name": "Ada", "team_id": 1},
        {"id": 2, "name": "Bea", "team_id": 1},
        {"id": 3, "name": "Cy", "team_id": 1},
    )
    assert _answer(every) == (
        200,
        JSON,
        {"items": [ada, bea, cy], "next_cursor": None},
    )
    status, content_type, body = _answer(first)
    assert (status, content_type, body["items"]) == (200, JSON, [ada, bea])
    assert isinstance(body["next_cursor"], str)
    assert _answer(rest) == (200, JSON, {"items": [cy], "next_cursor": None})
    assert _answer(created) == (201, JSON, {"id": 5, "name": "Grace", "team_id": 1})
    assert _answer(missing_list) == (404, PROBLEM, _not_found("SubrouteTeam", 99))
    assert _answer(missing_create) == (404, PROBLEM, _not_found("SubrouteTeam", 99))
    async with engines.session():
        names = [
            player.name for player in await SubroutePlayer.select().order_by("id").all()
        ]
    assert names == ["Ada", "Bea", "Cy", "Dee", "Grace"]


# -- both routers' checks ---------------------------------------------------------------


async def fastapi_require_coach(x_coach: str | None = Header(default=None)) -> None:
    if x_coach != "yes":
        raise HTTPException(403, "coaches only")


async def fastapi_require_login(x_login: str | None = Header(default=None)) -> None:
    if x_login is None:
        raise HTTPException(401, "Sign in first")


def litestar_require_login(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if "x-login" not in connection.headers:
        raise NotAuthorizedException("Sign in first")


def _checks(framework: str) -> dict[str, Any]:
    if framework == "fastapi":
        return {
            "team_router": {"dependencies": [Depends(fastapi_require_login)]},
            "player_router": {"dependencies": [Depends(fastapi_require_coach)]},
        }
    return {
        "team_router": {"guards": [litestar_require_login]},
        "player_router": {"guards": [require_coach]},
    }


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_each_routers_check_refuses_both_sub_routes_with_its_own_answer(
    db_url, framework, statement_records
):
    await _seed(db_url)
    with _client(framework, **_checks(framework)) as client:
        coach_refusal = _answer(client.get("/players", headers={"x-login": "ada"}))
        login_refusal = _answer(client.get("/teams", headers={"x-coach": "yes"}))
        statement_records.clear()
        refused = [
            _answer(send("/teams/1/players", headers=headers, **body))
            for send, body in (
                (client.get, {}),
                (client.post, {"json": {"name": "Hal"}}),
            )
            for headers in ({"x-login": "ada"}, {"x-coach": "yes"})
        ]
        sent = list(statement_records)
        allowed = client.get(
            "/teams/1/players", headers={"x-login": "ada", "x-coach": "yes"}
        )

    assert coach_refusal[0] == (403 if framework == "fastapi" else 401)
    assert login_refusal[0] == 401
    assert refused == [coach_refusal, login_refusal, coach_refusal, login_refusal]
    assert [record for record in sent if record.operation == "fetch"] == []
    assert allowed.status_code == 200, allowed.text


# -- each side's own context and scope --------------------------------------------------


def fastapi_user(
    x_league: str | None = Header(default=None),
    x_club: str | None = Header(default=None),
) -> dict[str, Any]:
    calls.append("current_user")
    return {"league": x_league, "club": x_club}


async def fastapi_team_context(
    user: dict[str, Any] = Depends(fastapi_user),
) -> dict[str, Any]:
    return {"league": user["league"]}


async def fastapi_player_context(
    user: dict[str, Any] = Depends(fastapi_user),
) -> dict[str, Any]:
    return {"club": user["club"]}


async def litestar_scope_team_context(
    current_user: NamedDependency[dict[str, Any]],
) -> dict[str, Any]:
    return {"league": current_user["league"]}


async def litestar_scope_player_context(
    current_user: NamedDependency[dict[str, Any]],
) -> dict[str, Any]:
    return {"club": current_user["club"]}


def _scoped(framework: str) -> dict[str, Any]:
    if framework == "fastapi":
        team_context, player_context, app = (
            fastapi_team_context,
            fastapi_player_context,
            {},
        )
    else:
        team_context, player_context = (
            litestar_scope_team_context,
            litestar_scope_player_context,
        )
        app = {
            "dependencies": {
                "current_user": Provide(litestar_user, sync_to_thread=False)
            }
        }
    return {
        "teams_resource": scoped_teams,
        "players_resource": scoped_players,
        "team_router": {"context": team_context},
        "player_router": {"context": player_context},
        "app": app,
    }


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_each_side_reads_its_own_context_and_scope(
    db_url, framework, statement_records
):
    await _seed(db_url)
    headers = {"x-league": "l1", "x-club": "c1"}
    with _client(framework, **_scoped(framework)) as client:
        calls.clear()
        listed = client.get("/teams/1/players", headers=headers)
        listed_calls = list(calls)
        # Team 2 is in another league, and team 99 does not exist.
        refused = []
        for pk in (2, 99):
            for send, body in (
                (client.get, {}),
                (client.post, {"json": {"name": "Hal"}}),
            ):
                calls.clear()
                statement_records.clear()
                answer = _answer(send(f"/teams/{pk}/players", headers=headers, **body))
                sent = [
                    (record.operation, 'FROM "subroute_team"' in record.sql)
                    for record in statement_records
                ]
                refused.append((answer, sent, calls.count("current_user")))

    assert _answer(listed) == (
        200,
        JSON,
        {
            "items": [
                {"id": 1, "name": "Ada", "team_id": 1},
                {"id": 2, "name": "Bea", "team_id": 1},
            ],
            "next_cursor": None,
        },
    )
    assert listed_calls.count("current_user") == 1, listed_calls
    # One fetch, on the team table, and no statement on the players table.
    assert refused == [
        ((404, PROBLEM, _not_found("SubrouteTeam", pk)), [("fetch", True)], 1)
        for pk in (2, 2, 99, 99)
    ]


# -- the routes the child resource serves -----------------------------------------------


@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize(
    ("child", "absent", "present"),
    [
        (Resource(SubroutePlayer, read=PlayerCard), "post", "get"),
        (
            Resource(
                SubroutePlayer,
                read=PlayerCard,
                create=PlayerCreate,
                routes=("create", "get"),
            ),
            "get",
            "post",
        ),
    ],
    ids=["no-create", "no-page"],
)
def test_a_route_the_child_does_not_serve_is_not_added(
    framework, child, absent, present
):
    with _client(framework, players_resource=child) as client:
        refused = getattr(client, absent)("/teams/1/players")
        schema = "/openapi.json" if framework == "fastapi" else "/schema/openapi.json"
        document = client.get(schema).json()
    assert refused.status_code == 405, refused.text
    assert set(document["paths"]["/teams/{id}/players"]) == {present}


# -- the session a sub-route runs in -----------------------------------------------------

SUB_ROUTE_REQUESTS = [
    ("get", "/teams/1/players", {}),
    ("post", "/teams/1/players", {"json": {"name": "Hal"}}),
]


def _per_request_session(framework: str) -> dict[str, Any]:
    """The app's keywords that open `engines.session()` around every request."""
    if framework == "fastapi":

        async def request_session() -> AsyncIterator[None]:
            async with engines.session():
                yield

        return {"dependencies": [Depends(request_session)]}

    class RequestSession(ASGIMiddleware):
        async def handle(self, scope: Any, receive: Any, send: Any, next_app: Any):
            async with engines.session():
                await next_app(scope, receive, send)

    return {"middleware": [RequestSession()]}


def _refusals(
    framework: str, *, error: type[Exception] = RuntimeError, **app: Any
) -> list[str]:
    """Each sub-route request's server error: raised on FastAPI, logged on Litestar."""
    answers = []
    if framework == "fastapi":
        with _client(framework, raise_server_exceptions=True, **app) as client:
            for method, path, body in SUB_ROUTE_REQUESTS:
                with pytest.raises(error) as raised:
                    getattr(client, method)(path, **body)
                answers.append(str(raised.value))
        return answers
    with _errors_logged() as logged, _client(framework, **app) as client:
        for method, path, body in SUB_ROUTE_REQUESTS:
            logged.clear()
            answer = getattr(client, method)(path, **body)
            assert answer.status_code == 500, answer.text
            answers.append(" ".join(record.getMessage() for record in logged))
    return answers


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("required_on", ["teams", "players"])
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_sub_route_requires_a_session_when_either_router_does(
    db_url, framework, required_on
):
    await _seed(db_url)
    routers = {
        "team_router": {"require_session": required_on == "teams"},
        "player_router": {"require_session": required_on == "players"},
    }
    refused = _refusals(framework, **routers)
    with _client(framework, app=_per_request_session(framework), **routers) as client:
        listed = client.get("/teams/1/players")
        created = client.post("/teams/1/players", json={"name": "Hal"})
    assert len(refused) == 2, refused
    assert all("require_session=True" in answer for answer in refused), refused
    assert listed.status_code == 200, listed.text
    assert [card["name"] for card in listed.json()["items"]] == ["Ada", "Bea", "Cy"]
    assert created.status_code == 201, created.text


REFUSED_CONNECTIONS = [("reports", "tenant_rw"), ("tenant_rw", "reports")]


def _two_connections(router: str, parent: str, child: str, name: str) -> str:
    """The refusal of a parent and a child router that name two connections."""
    return (
        f"{router}(children={{'{name}': ...}}): this router names the connection "
        f"{parent!r} and the {name} router names {child!r}, and a sub-route runs "
        f"in one session, on one connection. Fix it: give both routers the same "
        f"using=, leave using= unset on one of them, or leave '{name}' out of "
        f"children=."
    )


@pytest.mark.parametrize(("teams_on", "players_on"), REFUSED_CONNECTIONS)
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_routers_naming_two_connections_are_refused_when_the_parent_router_is_built(
    framework, teams_on, players_on
):
    """Building a router touches no database, so this runs once, not per backend."""
    with pytest.raises(TypeError) as refused:
        _app(
            framework,
            team_router={"using": teams_on},
            player_router={"using": players_on},
        )
    router = "FastAPIRouter" if framework == "fastapi" else "LitestarRouter"
    assert str(refused.value) == _two_connections(
        router, teams_on, players_on, "players"
    ), refused.value


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize(
    ("teams_on", "players_on"),
    [("reports", "reports"), ("reports", None), (None, "reports")],
    ids=["both", "parent only", "child only"],
)
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_sub_route_runs_on_the_connection_either_router_names(
    db_url, framework, teams_on, players_on, statement_records
):
    """A router with no using= names no connection, so the other router's is the sub-route's."""
    await _seed(db_url)
    await ferro.connect(db_url, name="reports")
    statement_records.clear()
    with _client(
        framework,
        team_router={"using": teams_on},
        player_router={"using": players_on},
    ) as client:
        listed = client.get("/teams/1/players")
        created = client.post("/teams/1/players", json={"name": "Hal"})
    assert listed.status_code == 200, listed.text
    assert [card["name"] for card in listed.json()["items"]] == ["Ada", "Bea", "Cy"]
    assert created.status_code == 201, created.text
    assert statement_records
    assert {record.connection for record in statement_records} == {"reports"}


# Where using="reports" is set, and the routers the refusal names for it.
SESSION_ELSEWHERE = {
    "both": ("reports", "reports", "both the parent router and the players router"),
    "parent only": ("reports", None, "the parent router"),
    "child only": (None, "reports", "the players router"),
}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("placement", list(SESSION_ELSEWHERE))
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_session_elsewhere_is_refused_naming_a_fix_that_serves_the_sub_route(
    db_url, framework, placement
):
    """The refusal names each router whose using= names the connection; dropping it there serves the request."""
    teams_on, players_on, routers = SESSION_ELSEWHERE[placement]
    await _seed(db_url)
    await ferro.connect(db_url, name="reports")
    refused = _refusals(
        framework,
        error=ValueError,
        team_router={"using": teams_on},
        player_router={"using": players_on},
        app=_per_request_session(framework),
    )
    assert refused == [
        "This sub-route runs on the connection 'reports', named with using= by "
        f"{routers}, but the request's session is on 'default'. Fix it: open the "
        "request's session on 'reports' for these routes, with "
        "engines.session('reports'), or drop using= from "
        f"{routers} so this sub-route runs in the request's session."
    ] * len(SUB_ROUTE_REQUESTS), refused
    fix = re.search(r"drop using= from (.+?) so", refused[0])
    assert fix is not None, refused[0]
    with _client(
        framework,
        team_router={"using": None if "parent router" in fix[1] else teams_on},
        player_router={"using": None if "players router" in fix[1] else players_on},
        app=_per_request_session(framework),
    ) as client:
        listed = client.get("/teams/1/players")
    assert listed.status_code == 200, listed.text
    assert [card["name"] for card in listed.json()["items"]] == ["Ada", "Bea", "Cy"]


# -- refusals when the parent router is built --------------------------------------------


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_each_children_entry_the_router_cannot_serve_is_refused_naming_the_fix(
    framework,
):
    router = FastAPIRouter if framework == "fastapi" else LitestarRouter
    root = "prefix" if framework == "fastapi" else "path"

    def build(resource: Resource[Any], **options: Any) -> Any:
        return router(resource, **{root: "/x"}, **options)

    players_router = build(players)
    articles_router = build(
        Resource(SubrouteArticle, read=SubrouteArticle.dtos()["ArticleCard"])
    )
    signed_router = build(
        Resource(SubroutePlayer, read=PlayerCard, create=PlayerSigned)
    )

    with pytest.raises(TypeError) as roster:
        build(teams, children={"roster": players_router})
    with pytest.raises(TypeError) as article:
        build(teams, children={"players": articles_router})
    with pytest.raises(TypeError) as resource:
        build(teams, children={"players": players})
    with pytest.raises(TypeError) as signed:
        build(teams, children={"players": signed_router})
    with pytest.raises(TypeError) as server_filled:
        Resource._refuse_server_filled(
            PlayerSigned, {"team_id": "id"}, from_path="players"
        )

    assert "roster" in str(roster.value)
    assert "its reverse relations are players and badges" in str(roster.value)
    assert 'roster: Relation[list[SubroutePlayer]] = Reverse("team_id")' in str(
        roster.value
    )
    assert "SubroutePlayer" in str(article.value) and "SubrouteArticle" in str(
        article.value
    )
    assert f"the {router.__name__} that serves SubroutePlayer" in str(article.value)
    assert router.__name__ in str(resource.value)
    assert "Resource" in str(resource.value)
    # The one server-filled check, naming the path key and fixes that work for it.
    assert str(signed.value) == str(server_filled.value)
    assert str(signed.value) == (
        "PlayerSigned lists team_id, which the players sub-route fills from the "
        "path key 'id', so a client could set it. Fix it: leave team_id out of "
        "PlayerSigned, or leave 'players' out of children=."
    )
    for refusal in (roster, article, resource, signed):
        assert "Fix it" in str(refusal.value), refusal.value


# A teams resource that hides teams, each with the options it hides them with.
HIDING_TEAMS = {
    "scope": (scoped_teams, "scope="),
    "where": (
        Resource(
            SubrouteTeam, read=TeamCard, where=lambda team: team.league_id == "l1"
        ),
        "where=",
    ),
    "within": (
        Resource(
            SubrouteSquad,
            read=SubrouteSquad.dtos()["SquadCard"],
            within={
                "region_id": Resource(
                    SubrouteRegion, read=SubrouteRegion.dtos()["RegionCard"]
                )
            },
        ),
        "within=",
    ),
    "scope-and-where": (
        Resource(
            SubrouteTeam,
            read=TeamCard,
            scope={"league_id": "league"},
            where=lambda team: team.name != "Hidden",
        ),
        "scope= and where=",
    ),
    # Postgres row security alone, with no scope: each tenant reads only its leagues.
    "row-security": (
        Resource(SubrouteLeague, read=SubrouteLeague.dtos()["LeagueCard"]),
        "row security",
    ),
}

# Each parent model's child: its model, read DTO, the write and update DTOs
# listing the key, the key, and the parent's relation naming the children.
CHILD_OF: dict[type[Model], tuple[Any, ...]] = {
    SubrouteTeam: (
        SubroutePlayer,
        PlayerCard,
        PlayerSigned,
        PlayerMove,
        "team_id",
        "players",
    ),
    SubrouteSquad: (
        SubrouteSquadPlayer,
        SubrouteSquadPlayer.dtos()["SquadPlayerCard"],
        SubrouteSquadPlayer.dtos()["SquadPlayerSigned"],
        SubrouteSquadPlayer.dtos()["SquadPlayerMove"],
        "squad_id",
        "players",
    ),
    SubrouteLeague: (
        SubrouteClub,
        SubrouteClub.dtos()["ClubCard"],
        SubrouteClub.dtos()["ClubSigned"],
        SubrouteClub.dtos()["ClubMove"],
        "league_id",
        "clubs",
    ),
}


def _child_listing_the_key(
    parent: Resource[Any], dto: str, *, within: Resource[Any] | None
) -> tuple[Resource[Any], Any]:
    """A child of `parent` whose update DTO, or unserved create DTO, lists the key, and that DTO."""
    model, card, signed, move, key, _ = CHILD_OF[parent.model]
    options: dict[str, Any] = (
        {"update": move}
        if dto == "update"
        else {"create": signed, "routes": ("page", "get")}
    )
    if within is not None:
        options["within"] = {key: within}
    return Resource(model, read=card, **options), move if dto == "update" else signed


def _teams_router(framework: str, parent: Resource[Any], child: Resource[Any]) -> Any:
    """The parent's router serving `child` under each row; building touches no database."""
    router: Any = FastAPIRouter if framework == "fastapi" else LitestarRouter
    root = "prefix" if framework == "fastapi" else "path"
    context = auth.fastapi_context if framework == "fastapi" else auth.litestar_context
    child_router = router(child, **{root: "/children"}, context=context)
    return router(
        parent,
        **{root: "/teams"},
        context=context,
        children={CHILD_OF[parent.model][-1]: child_router},
    )


@pytest.mark.parametrize("dto", ["update", "unserved-create"])
@pytest.mark.parametrize("hiding", list(HIDING_TEAMS))
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_children_router_whose_child_could_set_the_key_to_a_hidden_parent_is_refused(
    framework, hiding, dto
):
    parent, hides = HIDING_TEAMS[hiding]
    child, listing = _child_listing_the_key(parent, dto, within=None)
    *_, key, name = CHILD_OF[parent.model]
    model, target = child.model.__name__, parent.model.__name__
    router = "FastAPIRouter" if framework == "fastapi" else "LitestarRouter"
    with pytest.raises(TypeError) as refused:
        _teams_router(framework, parent, child)
    assert str(refused.value) == (
        f"{router}(children={{{name!r}: ...}}): {listing.__name__} lists {key}, so a "
        f"client could set it to a {target} the parent resource hides with its "
        f"{hides}, and Resource({model}) declares no parent rule for {key}. Fix it: "
        f"declare within={{{key!r}: <the {target} resource this router serves>}} "
        f"on Resource({model}), or leave {key} out of {listing.__name__}."
    )
    if (framework, hiding, dto) == ("fastapi", "row-security", "update"):
        assert str(refused.value) == (
            "FastAPIRouter(children={'clubs': ...}): ClubMove lists league_id, so a "
            "client could set it to a SubrouteLeague the parent resource hides with "
            "its row security, and Resource(SubrouteClub) declares no parent rule "
            "for league_id. Fix it: declare within={'league_id': <the "
            "SubrouteLeague resource this router serves>} on Resource(SubrouteClub), "
            "or leave league_id out of ClubMove."
        )


@pytest.mark.parametrize("dto", ["update", "unserved-create"])
@pytest.mark.parametrize("hiding", [*HIDING_TEAMS, "none"])
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_children_router_builds_when_the_child_checks_the_parent_or_none_is_hidden(
    framework, hiding, dto
):
    """A child whose parent rule names this router's resource, or under one reaching every row, is served."""
    parent = teams if hiding == "none" else HIDING_TEAMS[hiding][0]
    child, _ = _child_listing_the_key(
        parent, dto, within=None if hiding == "none" else parent
    )
    built = _teams_router(framework, parent, child)
    # Litestar spells the path parameter with its type, as {id:int}.
    paths = [re.sub(r":\w+}", "}", route.path) for route in built.routes]
    assert f"/teams/{{id}}/{CHILD_OF[parent.model][-1]}" in paths, paths


@pytest.mark.parametrize(
    ("parent", "named", "dto"),
    [
        (scoped_teams, teams, "update"),
        (scoped_teams, HIDING_TEAMS["scope-and-where"][0], "unserved-create"),
        # A child that cannot set the key is refused too: its reads would
        # check the team under other rules than the sub-route fetches it by.
        (teams, scoped_teams, None),
    ],
    ids=["looser", "other-hiding", "under-an-unrestricted-parent"],
)
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_child_whose_parent_rule_names_another_resource_than_the_router_is_refused(
    framework, parent, named, dto
):
    child = (
        Resource(SubroutePlayer, read=PlayerCard, within={"team_id": named})
        if dto is None
        else _child_listing_the_key(parent, dto, within=named)[0]
    )
    router = "FastAPIRouter" if framework == "fastapi" else "LitestarRouter"
    with pytest.raises(TypeError) as refused:
        _teams_router(framework, parent, child)
    assert str(refused.value) == (
        f"{router}(children={{'players': ...}}): Resource(SubroutePlayer) declares "
        "within={'team_id': Resource(SubrouteTeam)} with another SubrouteTeam "
        "resource than this router serves, so its own routes would check team_id "
        "under other rules than the players sub-route reads each SubrouteTeam "
        "through. Fix it: declare within={'team_id': <the SubrouteTeam resource this router "
        "serves>} on Resource(SubroutePlayer)."
    )


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_served_create_listing_the_key_names_within_when_the_parent_hides_rows(
    framework,
):
    signed = Resource(SubroutePlayer, read=PlayerCard, create=PlayerSigned)
    checked = Resource(
        SubroutePlayer,
        read=PlayerCard,
        create=PlayerSigned,
        within={"team_id": scoped_teams},
    )
    with pytest.raises(TypeError) as unchecked_refusal:
        _teams_router(framework, scoped_teams, signed)
    with pytest.raises(TypeError) as checked_refusal:
        _teams_router(framework, scoped_teams, checked)
    assert str(unchecked_refusal.value) == (
        "PlayerSigned lists team_id, which the players sub-route fills from the "
        "path key 'id', so a client could set it. Fix it: leave team_id out of "
        "PlayerSigned, or leave 'players' out of children= and declare "
        "within={'team_id': <the SubrouteTeam resource this router serves>} on "
        "Resource(SubroutePlayer)."
    )
    assert str(checked_refusal.value) == (
        "PlayerSigned lists team_id, which the players sub-route fills from the "
        "path key 'id', so a client could set it. Fix it: leave team_id out of "
        "PlayerSigned, or leave 'players' out of children=."
    )


def test_a_litestar_dependency_both_routers_provide_differently_is_refused():
    def other_user() -> dict[str, Any]:
        return {}

    players_router = LitestarRouter(
        players,
        path="/players",
        dependencies={"current_user": Provide(litestar_user, sync_to_thread=False)},
    )
    with pytest.raises(TypeError) as refused:
        LitestarRouter(
            teams,
            path="/teams",
            children={"players": players_router},
            dependencies={"current_user": Provide(other_user, sync_to_thread=False)},
        )
    assert "'current_user'" in str(refused.value)
    assert "another key" in str(refused.value)


async def litestar_async_user(request: Request) -> dict[str, Any]:
    calls.append("current_user")
    return {"league": request.headers.get("x-league"), "club": "c1"}


async def litestar_user_context(
    current_user: NamedDependency[dict[str, Any]],
) -> dict[str, Any]:
    return dict(current_user)


class Auth:
    """The app's own authentication, whose `current_user` is a bound method."""

    async def current_user(self, request: Request) -> dict[str, Any]:
        calls.append("current_user")
        return {"league": request.headers.get("x-league"), "club": "c1"}

    async def litestar_context(self, request: Request) -> dict[str, Any]:
        calls.append("shared_context")
        return {"league": request.headers.get("x-league"), "club": "c1"}

    async def fastapi_context(
        self, x_league: str | None = Header(default=None)
    ) -> dict[str, Any]:
        calls.append("shared_context")
        return {"league": x_league, "club": "c1"}


auth = Auth()


async def other_async_user(request: Request) -> dict[str, Any]:
    return {"league": "l1", "club": "c2"}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_one_bound_method_given_to_both_routers_as_context_runs_once(
    db_url, framework
):
    await _seed(db_url)
    # Each read of `auth.<name>` makes a new bound method object.
    name = f"{framework}_context"
    app = {
        "teams_resource": scoped_teams,
        "players_resource": scoped_players,
        "team_router": {"context": getattr(auth, name)},
        "player_router": {"context": getattr(auth, name)},
    }
    with _client(framework, **app) as client:
        calls.clear()
        served = client.get("/teams/1/players", headers={"x-league": "l1"})
        served_calls = list(calls)
    assert served.status_code == 200, served.text
    assert [card["name"] for card in served.json()["items"]] == ["Ada", "Bea"]
    assert served_calls.count("shared_context") == 1, served_calls


# Each case: the teams router's keywords, the players router's, and the keys the refusal names.
TWO_KEYS = {
    "two dependencies": (
        {"dependencies": {"user": Provide(litestar_async_user)}},
        {"dependencies": {"current_user": auth.current_user}},
        "Auth.current_user",
    ),
    "a dependency and the context": (
        {"context": litestar_user_context},
        {"dependencies": {"scope": Provide(litestar_user_context)}},
        "litestar_user_context",
    ),
    "the context and a dependency": (
        {"dependencies": {"scope": litestar_user_context}},
        {"context": litestar_user_context},
        "litestar_user_context",
    ),
}


@pytest.mark.parametrize("case", list(TWO_KEYS))
def test_a_litestar_function_both_routers_provide_under_two_keys_is_refused(case):
    team_router, player_router, function = TWO_KEYS[case]
    if case == "two dependencies":
        # The same method, read on each router, so equal and not identical.
        team_router = {"dependencies": {"user": Provide(auth.current_user)}}
    players_router = LitestarRouter(players, path="/players", **player_router)
    with pytest.raises(TypeError) as refused:
        LitestarRouter(
            teams,
            path="/teams",
            children={"players": players_router},
            **team_router,
        )
    message = str(refused.value)
    assert function in message, message
    assert "Fix it:" in message, message
    if case == "two dependencies":
        assert "'user'" in message and "'current_user'" in message, message
    else:
        assert "'scope'" in message and "context=" in message, message


# Each case: the teams router's `current_user`, the players router's, and whether it is refused.
PROVIDERS = {
    "function": (lambda: litestar_async_user, lambda: litestar_async_user, False),
    "provide": (
        lambda: Provide(litestar_async_user),
        lambda: Provide(litestar_async_user),
        False,
    ),
    # Each read of `auth.current_user` makes a new bound method object.
    "bound method": (
        lambda: auth.current_user,
        lambda: Provide(auth.current_user),
        False,
    ),
    "different functions": (
        lambda: litestar_async_user,
        lambda: other_async_user,
        True,
    ),
}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("case", list(PROVIDERS))
async def test_a_litestar_key_both_routers_provide_is_refused_only_for_two_functions(
    db_url, case
):
    teams_provider, players_provider, refused = PROVIDERS[case]
    app = {
        "teams_resource": scoped_teams,
        "players_resource": scoped_players,
        "team_router": {
            "context": litestar_user_context,
            "dependencies": {"current_user": teams_provider()},
        },
        "player_router": {
            "context": litestar_user_context,
            "dependencies": {"current_user": players_provider()},
        },
    }
    if refused:
        with pytest.raises(TypeError, match="'current_user', each with its own"):
            _app("litestar", **app)
        return
    await _seed(db_url)
    with _client("litestar", **app) as client:
        calls.clear()
        served = client.get("/teams/1/players", headers={"x-league": "l1"})
        served_calls = list(calls)
    assert served.status_code == 200, served.text
    assert [card["name"] for card in served.json()["items"]] == ["Ada", "Bea"]
    assert served_calls.count("current_user") == 1, served_calls


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("plain_on", ["teams", "players"])
async def test_a_litestar_function_given_plain_and_as_provide_is_one_provider(
    db_url, plain_on
):
    """One router lists `current_user` as the function, the other as `Provide` of it."""
    await _seed(db_url)
    plain = {"current_user": litestar_async_user}
    provided = {"current_user": Provide(litestar_async_user)}
    app = {
        "teams_resource": scoped_teams,
        "players_resource": scoped_players,
        "team_router": {
            "context": litestar_user_context,
            "dependencies": plain if plain_on == "teams" else provided,
        },
        "player_router": {
            "context": litestar_user_context,
            "dependencies": provided if plain_on == "teams" else plain,
        },
    }
    with _client("litestar", **app) as client:
        calls.clear()
        served = client.get("/teams/1/players", headers={"x-league": "l1"})
        served_calls = list(calls)
    assert served.status_code == 200, served.text
    assert [card["name"] for card in served.json()["items"]] == ["Ada", "Bea"]
    assert served_calls.count("current_user") == 1, served_calls


# -- the OpenAPI document ---------------------------------------------------------------


def test_each_apps_document_lists_the_sub_routes_answers():
    fastapi = FastAPIClient(_app("fastapi")).get("/openapi.json").json()
    with LitestarClient(app=_app("litestar")) as client:
        litestar = client.get("/schema/openapi.json").json()
    for document in (fastapi, litestar):
        operations = document["paths"]["/teams/{id}/players"]
        listed, posted = operations["get"]["responses"], operations["post"]["responses"]
        own = document["paths"]["/players"]["get"]["responses"]
        assert listed["200"] == own["200"]
        assert posted["201"]["content"][JSON]["schema"] == {
            "$ref": "#/components/schemas/PlayerCard"
        }
        for responses in (listed, posted):
            assert PROBLEM in responses["404"]["content"], responses
    page = fastapi["paths"]["/players"]["get"]["responses"]["200"]["content"][JSON]
    assert "PlayerCard" in page["schema"]["$ref"]


# -- the app's startup check reaches the child resource ---------------------------------


@pytest.mark.sqlite_only
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_child_resource_sqlite_would_serve_unfiltered_stops_the_app(
    db_url, framework
):
    """Only the teams router is served; its sub-route serves the badges resource."""
    badges = Resource(SubrouteBadge, read=SubrouteBadge.dtos()["BadgeCard"])

    @asynccontextmanager
    async def lifespan(app: Any):
        await ferro.connect(db_url, auto_migrate=True)
        yield

    if framework == "fastapi":
        badges_router: Any = FastAPIRouter(badges, prefix="/badges")
        app: Any = FastAPI(lifespan=lifespan)
        app.include_router(
            FastAPIRouter(teams, prefix="/teams", children={"badges": badges_router})
        )
        install(app)
        client: Any = FastAPIClient(app)
    else:
        badges_router = LitestarRouter(badges, path="/badges")
        app = Litestar(
            [LitestarRouter(teams, path="/teams", children={"badges": badges_router})],
            plugins=[FerroPlugin()],
            lifespan=[lifespan],
        )
        client = LitestarClient(app=app)
    with pytest.raises(BaseException) as info:
        with client:
            pass
    error = info.value
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    assert isinstance(error, TypeError), repr(error)
    assert "SubrouteBadge, which declares row security" in str(error)


def _refused_on_the_childs_sqlite_connection(
    db_url: str, framework: str, parent: Resource[Any], name: str, child: Resource[Any]
) -> BaseException:
    """What stops an app whose default connection is Postgres, serving only the parent's router.

    The child router names the SQLite connection `"local"`, so the sub-route
    reads both resources there.
    """

    @asynccontextmanager
    async def lifespan(app: Any):
        await ferro.connect(db_url, auto_migrate=True)
        await ferro.connect("sqlite::memory:", name="local")
        yield

    if framework == "fastapi":
        child_router: Any = FastAPIRouter(child, prefix=f"/{name}", using="local")
        app: Any = FastAPI(lifespan=lifespan)
        app.include_router(
            FastAPIRouter(parent, prefix="/parents", children={name: child_router})
        )
        install(app)
        client: Any = FastAPIClient(app)
    else:
        child_router = LitestarRouter(child, path=f"/{name}", using="local")
        app = Litestar(
            [LitestarRouter(parent, path="/parents", children={name: child_router})],
            plugins=[FerroPlugin()],
            lifespan=[lifespan],
        )
        client = LitestarClient(app=app)
    with pytest.raises(BaseException) as info:
        with client:
            pass
    error = info.value
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    return error


def _serves_every_row_on_sqlite(model: str) -> str:
    """The start of the refusal of a row-secured resource served on SQLite."""
    return (
        f"Resource({model}) serves {model}, which declares row security, on "
        f"SQLite, which does not apply row security, so it would answer every "
        f"{model} row. Fix it: declare scope= on the resource"
    )


@pytest.mark.postgres_only
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_child_resource_on_a_sqlite_connection_only_the_child_names_stops_the_app(
    db_url, framework
):
    """The default connection is Postgres; the sub-route runs on the child's SQLite one."""
    badges = Resource(SubrouteBadge, read=SubrouteBadge.dtos()["BadgeCard"])
    error = _refused_on_the_childs_sqlite_connection(
        db_url, framework, teams, "badges", badges
    )
    assert isinstance(error, TypeError), repr(error)
    assert str(error).startswith(_serves_every_row_on_sqlite("SubrouteBadge")), error


@pytest.mark.postgres_only
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_parent_resource_on_a_sqlite_connection_only_the_child_names_stops_the_app(
    db_url, framework
):
    """The sub-route fetches the league on the clubs router's SQLite connection, where no row policy hides it."""
    leagues = Resource(SubrouteLeague, read=SubrouteLeague.dtos()["LeagueCard"])
    clubs = Resource(SubrouteClub, read=SubrouteClub.dtos()["ClubCard"])
    error = _refused_on_the_childs_sqlite_connection(
        db_url, framework, leagues, "clubs", clubs
    )
    assert isinstance(error, TypeError), repr(error)
    assert str(error).startswith(_serves_every_row_on_sqlite("SubrouteLeague")), error


# -- the resource's own fixed= -------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_page_and_create_fix_a_column_on_top_of_the_scope(db_url):
    await _seed(db_url)
    async with engines.session():
        page = await scoped_players.page({"club": "c1"}, fixed={"team_id": 1})
        created = await scoped_players.create(
            {"club": "c1"}, PlayerCreate(name="Lin"), fixed={"team_id": 1}
        )
        row = await SubroutePlayer.get(created.id)
    assert [card.name for card in page.items] == ["Ada", "Bea"]
    assert (created.team_id, row.team_id, row.club_id) == (1, 1, "c1")


# -- the path key never overrides a column the server fills ------------------------------


def _filling_key_column(option: str) -> Resource[Any]:
    """A players resource whose `option` fills the key column from the context key 'team'."""
    return Resource(
        SubroutePlayer,
        read=PlayerCard,
        create=PlayerCreate,
        **{option: {"team_id": "team"}},
    )


@pytest.mark.parametrize("option", ["scope", "server_values"])
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_child_resource_that_fills_the_key_column_itself_stops_the_parent_router(
    framework, option
):
    """Building a router touches no database, so this runs once, not per backend."""
    filled = _filling_key_column(option)
    with pytest.raises(TypeError) as refused:
        if framework == "fastapi":
            child: Any = FastAPIRouter(
                filled, prefix="/players", context=auth.fastapi_context
            )
            FastAPIRouter(teams, prefix="/teams", children={"players": child})
        else:
            child = LitestarRouter(
                filled, path="/players", context=auth.litestar_context
            )
            LitestarRouter(teams, path="/teams", children={"players": child})
    assert str(refused.value) == (
        f"Resource(SubroutePlayer, {option}={{'team_id': 'team'}}) fills team_id "
        f"from the request context key 'team', and the players sub-route fills "
        f"it from the path key 'id', so one would overwrite the other. Fix it: "
        f"leave team_id out of {option}=, or leave 'players' out of children=."
    ), refused.value


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("option", ["scope", "server_values"])
async def test_create_refuses_a_fixed_value_for_a_column_the_server_fills(
    db_url, option
):
    await _seed(db_url)
    filled = _filling_key_column(option)
    async with engines.session():
        with pytest.raises(TypeError) as refused:
            await filled.create(
                {"team": 1}, PlayerCreate(name="Mallory"), fixed={"team_id": 2}
            )
        names = [player.name for player in await SubroutePlayer.select().all()]
    assert str(refused.value) == (
        f"Resource(SubroutePlayer, {option}={{'team_id': 'team'}}) fills team_id "
        f"from the request context key 'team', and create(fixed=) gives it a "
        f"value, so one would overwrite the other. Fix it: leave team_id out "
        f"of {option}=, or leave it out of fixed=."
    ), refused.value
    assert "Mallory" not in names
