"""A parent rule: a child resource serves only rows whose parent another resource reaches.

```python
teams = Resource(Team, read=TeamCard, where=lambda team: team.sponsors.exists(), within={"club_id": clubs})
players = Resource(Player, read=PlayerCard, update=PlayerRename, within={"team_id": teams})
# GET /players/9   player 9 on a hidden team: 404, the same body as GET /players/99
```

A player is reachable only when the teams resource would answer its team under
the same request context, through the teams resource's scope, its `where` and
its own parent rule. A player with no team passes the rule, and only the players
resource's own rules apply to it.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any, ClassVar

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar
from litestar import delete as litestar_delete
from litestar import get as litestar_get
from litestar import patch as litestar_patch
from litestar.di import NamedDependency, Provide
from litestar.middleware import ASGIMiddleware
from litestar.params import Parameter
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
    connect,
    engines,
)
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter

pytestmark = [
    pytest.mark.backend_matrix,
    pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality"),
    pytest.mark.filterwarnings("ignore:ferro auto-migrate.*row-level security"),
]

FRAMEWORKS = ["fastapi", "litestar"]
JSON = "application/json"
PROBLEM = "application/problem+json"


class WithinClub(Model):
    __ferro_table__ = "within_club"
    __ferro_dtos__ = {"ClubCard": Read(lambda within_club: (within_club.id,))}

    id: int | None = Field(default=None, primary_key=True)
    league_id: int


class WithinTeam(Model):
    __ferro_table__ = "within_team"
    __ferro_dtos__ = {"TeamCard": Read(lambda within_team: (within_team.id,))}

    id: int | None = Field(default=None, primary_key=True)
    club_id: int = Field(foreign_key=WithinClub)

    sponsors: Relation[list["WithinSponsor"]] = Reverse("team_id")


class WithinSponsor(Model):
    __ferro_table__ = "within_sponsor"

    id: int | None = Field(default=None, primary_key=True)
    team_id: int = Field(foreign_key=WithinTeam)


class WithinPlayer(Model):
    __ferro_table__ = "within_player"
    __ferro_dtos__ = {
        "PlayerCard": Read(
            lambda within_player: (
                within_player.id,
                within_player.name,
                within_player.team_id,
            )
        ),
        "PlayerRename": Update(lambda within_player: (within_player.name,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str
    team_id: int | None = Field(default=None, foreign_key=WithinTeam)


PlayerCard = WithinPlayer.dtos()["PlayerCard"]

clubs = Resource(
    WithinClub, read=WithinClub.dtos()["ClubCard"], scope={"league_id": "league_id"}
)
teams = Resource(
    WithinTeam,
    read=WithinTeam.dtos()["TeamCard"],
    where=lambda within_team: within_team.sponsors.exists(),
    within={"club_id": clubs},
)
players = Resource(
    WithinPlayer,
    read=PlayerCard,
    update=WithinPlayer.dtos()["PlayerRename"],
    filters=lambda within_player: (within_player.team_id,),
    within={"team_id": teams},
)
# The same players, keeping their own players with no team out.
named_players = Resource(
    WithinPlayer,
    read=PlayerCard,
    where=lambda within_player: within_player.name != "Dee",
    within={"team_id": teams},
)

CONTEXT = {"league_id": 1}


class ForwardClub(Model):
    __ferro_table__ = "within_forward_club"

    id: int | None = Field(default=None, primary_key=True)
    public: bool


class ForwardTeam(Model):
    __ferro_table__ = "within_forward_team"
    __ferro_dtos__ = {"TeamCard": Read(lambda forward_team: (forward_team.id,))}

    id: int | None = Field(default=None, primary_key=True)
    club_id: int = Field(foreign_key=ForwardClub)

    club: Relation[ForwardClub] = Forward("club_id")


class ForwardPlayer(Model):
    __ferro_table__ = "within_forward_player"
    __ferro_dtos__ = {
        "PlayerCard": Read(
            lambda forward_player: (
                forward_player.id,
                forward_player.name,
                forward_player.team_id,
            )
        ),
        "PlayerRename": Update(lambda forward_player: (forward_player.name,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str
    team_id: int | None = Field(default=None, foreign_key=ForwardTeam)


# A parent `where` that follows a forward relation, so the rule's existence
# test carries the join to the club inside it.
public_club_teams = Resource(
    ForwardTeam,
    read=ForwardTeam.dtos()["TeamCard"],
    where=lambda forward_team: forward_team.club.public == True,  # noqa: E712
)
public_club_players = Resource(
    ForwardPlayer,
    read=ForwardPlayer.dtos()["PlayerCard"],
    update=ForwardPlayer.dtos()["PlayerRename"],
    filters=lambda forward_player: (forward_player.team_id,),
    within={"team_id": public_club_teams},
)


async def _seed(db_url: str) -> None:
    """Team 1 sponsored in league 1, team 2 unsponsored in league 1, team 3 sponsored in league 2.

    Players 1, 2 and 3 play for teams 1, 2 and 3; player 4 has no team.
    """
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await WithinClub.bulk_create(
            [WithinClub(id=1, league_id=1), WithinClub(id=2, league_id=2)]
        )
        await WithinTeam.bulk_create(
            [
                WithinTeam(id=1, club_id=1),
                WithinTeam(id=2, club_id=1),
                WithinTeam(id=3, club_id=2),
            ]
        )
        await WithinSponsor.bulk_create(
            [WithinSponsor(team_id=1), WithinSponsor(team_id=3)]
        )
        await WithinPlayer.bulk_create(
            [
                WithinPlayer(id=1, name="Ada", team_id=1),
                WithinPlayer(id=2, name="Bea", team_id=2),
                WithinPlayer(id=3, name="Cy", team_id=3),
                WithinPlayer(id=4, name="Dee", team_id=None),
            ]
        )


def _not_found(model: str, pk: int) -> dict[str, Any]:
    return {
        "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
        "title": "Not found",
        "status": 404,
        "detail": f"No {model} has the id {pk}.",
    }


def _answer(response: Any) -> tuple[int, str, Any]:
    kind = response.headers.get("content-type", "").split(";")[0]
    return (response.status_code, kind, response.json() if response.content else None)


# -- the app: the generated players routes and a hand-written route ------------------


async def league_context() -> dict[str, Any]:
    return dict(CONTEXT)


def _fastapi(resource: Resource[Any]) -> FastAPI:
    app = FastAPI()
    app.include_router(
        FastAPIRouter(resource, prefix="/players", context=league_context)
    )

    @app.get("/roster")
    async def roster(ctx: dict = Depends(league_context)) -> dict:
        async with engines.session():
            listed = await resource.page(ctx)
            fixed = [
                await resource.page(ctx, fixed={"team_id": team}) for team in (2, 3)
            ]
            return {
                "ids": [card.id for card in listed.items],
                "fixed": [[card.id for card in page.items] for page in fixed],
                "count": await resource.count(ctx),
            }

    @app.get("/mine/{pk}")
    async def one(pk: int, ctx: dict = Depends(league_context)) -> dict:
        async with engines.session():
            return (await resource.get(ctx, pk)).model_dump()

    @app.patch("/mine/{pk}")
    async def rename(pk: int, ctx: dict = Depends(league_context)) -> dict:
        async with engines.session():
            return (await resource.update(ctx, pk, {"name": "X"})).model_dump()

    @app.delete("/mine/{pk}", status_code=204)
    async def remove(pk: int, ctx: dict = Depends(league_context)) -> None:
        async with engines.session():
            await resource.delete(ctx, pk)

    install(app)
    return app


def _litestar(resource: Resource[Any]) -> Litestar:
    context = {"ctx": Provide(league_context)}

    @litestar_get("/roster", dependencies=context)
    async def roster(ctx: NamedDependency[dict[str, Any]]) -> dict[str, Any]:
        async with engines.session():
            listed = await resource.page(ctx)
            fixed = [
                await resource.page(ctx, fixed={"team_id": team}) for team in (2, 3)
            ]
            return {
                "ids": [card.id for card in listed.items],
                "fixed": [[card.id for card in page.items] for page in fixed],
                "count": await resource.count(ctx),
            }

    @litestar_get("/mine/{pk:int}", dependencies=context)
    async def one(
        pk: Annotated[int, Parameter()], ctx: NamedDependency[dict[str, Any]]
    ) -> dict[str, Any]:
        async with engines.session():
            return (await resource.get(ctx, pk)).model_dump()

    @litestar_patch("/mine/{pk:int}", dependencies=context)
    async def rename(
        pk: Annotated[int, Parameter()], ctx: NamedDependency[dict[str, Any]]
    ) -> dict[str, Any]:
        async with engines.session():
            return (await resource.update(ctx, pk, {"name": "X"})).model_dump()

    @litestar_delete("/mine/{pk:int}", dependencies=context)
    async def remove(
        pk: Annotated[int, Parameter()], ctx: NamedDependency[dict[str, Any]]
    ) -> None:
        async with engines.session():
            await resource.delete(ctx, pk)

    return Litestar(
        [
            LitestarRouter(resource, path="/players", context=league_context),
            roster,
            one,
            rename,
            remove,
        ],
        plugins=[FerroPlugin()],
    )


@contextmanager
def _client(framework: str, resource: Resource[Any]) -> Iterator[Any]:
    if framework == "fastapi":
        with FastAPIClient(_fastapi(resource), raise_server_exceptions=False) as client:
            yield client
    else:
        with LitestarClient(app=_litestar(resource)) as client:
            yield client


# -- every read leaves out the players of a hidden team ------------------------------


@pytest.mark.asyncio
async def test_a_hidden_teams_players_are_left_out_of_every_route_on_both_frameworks(
    db_url,
):
    """Team 2 is hidden by the teams resource's `where`, team 3 by its parent rule over clubs."""
    await _seed(db_url)
    answers: dict[str, list[tuple[int, str, Any]]] = {}
    for framework in FRAMEWORKS:
        with _client(framework, players) as client:
            answers[framework] = [
                _answer(client.get("/players")),
                _answer(client.get("/players", params={"filter[team_id]": 2})),
                *(_answer(client.get(f"/players/{pk}")) for pk in (1, 2, 3, 4, 99)),
                *(
                    _answer(client.patch(f"/players/{pk}", json={"name": "X"}))
                    for pk in (2, 3)
                ),
                *(_answer(client.delete(f"/players/{pk}")) for pk in (2, 3)),
                _answer(client.get("/roster")),
                *(_answer(client.get(f"/mine/{pk}")) for pk in (2, 3, 99)),
                *(_answer(client.patch(f"/mine/{pk}")) for pk in (2, 3)),
                *(_answer(client.delete(f"/mine/{pk}")) for pk in (2, 3)),
            ]
    async with engines.session():
        left = {player.id: player.name for player in await WithinPlayer.select().all()}

    ada = {"id": 1, "name": "Ada", "team_id": 1}
    dee = {"id": 4, "name": "Dee", "team_id": None}

    def missing(pk: int) -> tuple[int, str, Any]:
        return (404, PROBLEM, _not_found("WithinPlayer", pk))

    assert answers["fastapi"] == [
        (200, JSON, {"items": [ada, dee], "next_cursor": None}),
        (200, JSON, {"items": [], "next_cursor": None}),
        (200, JSON, ada),
        missing(2),
        missing(3),
        (200, JSON, dee),
        missing(99),
        missing(2),
        missing(3),
        missing(2),
        missing(3),
        (200, JSON, {"ids": [1, 4], "fixed": [[], []], "count": 2}),
        missing(2),
        missing(3),
        missing(99),
        missing(2),
        missing(3),
        missing(2),
        missing(3),
    ]
    assert answers["litestar"] == answers["fastapi"]
    assert left == {1: "Ada", 2: "Bea", 3: "Cy", 4: "Dee"}


@pytest.mark.asyncio
async def test_a_player_with_no_team_is_left_out_when_the_players_own_where_excludes_it(
    db_url,
):
    await _seed(db_url)
    answers: dict[str, list[tuple[int, str, Any]]] = {}
    for framework in FRAMEWORKS:
        with _client(framework, named_players) as client:
            answers[framework] = [
                _answer(client.get("/players")),
                _answer(client.get("/players/4")),
            ]
    assert answers["fastapi"] == [
        (
            200,
            JSON,
            {"items": [{"id": 1, "name": "Ada", "team_id": 1}], "next_cursor": None},
        ),
        (404, PROBLEM, _not_found("WithinPlayer", 4)),
    ]
    assert answers["litestar"] == answers["fastapi"]


@pytest.mark.asyncio
async def test_a_parent_where_over_a_forward_relation_leaves_its_hidden_teams_players_out(
    db_url,
):
    """Team 2's club is private, so the teams resource hides it and every read leaves player 2 out."""
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await ForwardClub.bulk_create(
            [ForwardClub(id=1, public=True), ForwardClub(id=2, public=False)]
        )
        await ForwardTeam.bulk_create(
            [
                ForwardTeam(id=1, club_id=1),
                ForwardTeam(id=2, club_id=2),
                ForwardTeam(id=3, club_id=1),
            ]
        )
        await ForwardPlayer.bulk_create(
            [
                ForwardPlayer(id=1, name="Ada", team_id=1),
                ForwardPlayer(id=2, name="Bea", team_id=2),
                ForwardPlayer(id=3, name="Cy", team_id=3),
                ForwardPlayer(id=4, name="Dee", team_id=None),
            ]
        )
    answers: dict[str, list[tuple[int, str, Any]]] = {}
    for framework in FRAMEWORKS:
        with _client(framework, public_club_players) as client:
            answers[framework] = [
                _answer(client.get("/players")),
                *(_answer(client.get(f"/players/{pk}")) for pk in (2, 3)),
                _answer(client.get("/roster")),
            ]

    def card(pk: int, name: str, team: int | None) -> dict[str, Any]:
        return {"id": pk, "name": name, "team_id": team}

    assert answers["fastapi"] == [
        (
            200,
            JSON,
            {
                "items": [card(1, "Ada", 1), card(3, "Cy", 3), card(4, "Dee", None)],
                "next_cursor": None,
            },
        ),
        (404, PROBLEM, _not_found("ForwardPlayer", 2)),
        (200, JSON, card(3, "Cy", 3)),
        (200, JSON, {"ids": [1, 3, 4], "fixed": [[], [3]], "count": 3}),
    ]
    assert answers["litestar"] == answers["fastapi"]


def test_a_resource_keeps_its_parents_and_one_without_within_keeps_none():
    assert players.within == {"team_id": teams}
    assert teams.within == {"club_id": clubs}
    assert clubs.within == {}


# -- the parents' context keys --------------------------------------------------------

unscoped_players = Resource(WithinPlayer, read=PlayerCard, within={"team_id": teams})


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_router_over_a_resource_whose_parents_read_the_context_needs_context(
    framework,
):
    assert unscoped_players.context_keys == {"league_id"}
    with pytest.raises(TypeError) as refused:
        if framework == "fastapi":
            FastAPIRouter(unscoped_players, prefix="/players")
        else:
            LitestarRouter(unscoped_players, path="/players")
    assert "context=" in str(refused.value)
    assert "'league_id'" in str(refused.value)


@pytest.mark.asyncio
async def test_a_context_without_a_parents_key_is_refused_before_any_statement(
    db_url, statement_records
):
    await _seed(db_url)
    statement_records.clear()
    async with engines.session():
        with pytest.raises(ValueError) as refused:
            await unscoped_players.page({})
    assert "has no value for the key 'league_id'" in str(refused.value)
    assert [r for r in statement_records if r.operation == "fetch"] == []


# -- refused when built ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("within", "named"),
    [
        ({"nope": teams}, ("nope", "not a column of WithinPlayer", "team_id")),
        ({"name": teams}, ("name", "not a foreign key", "team_id")),
        (
            {"team_id": clubs},
            ("team_id", "points at WithinTeam", "serves WithinClub"),
        ),
        ({"team_id": WithinTeam}, ("team_id", "not a Resource", "Resource(WithinTeam")),
    ],
    ids=["not-a-column", "not-a-foreign-key", "another-model", "not-a-resource"],
)
def test_a_bad_within_is_refused_naming_the_key_and_the_fix(within, named):
    with pytest.raises(TypeError) as refused:
        Resource(WithinPlayer, read=PlayerCard, within=within)
    message = str(refused.value)
    for name in (*named, "Fix it"):
        assert name in message, (name, message)


# -- row security on the parent's model -----------------------------------------------


class GuardedTeam(Model):
    __ferro_table__ = "within_guarded_team"
    __ferro_dtos__ = {"GuardedTeamCard": Read(lambda guarded_team: (guarded_team.id,))}
    __ferro_rls__: ClassVar = RowSecurity(
        RowPolicy(column="tenant_id", setting="app.tenant_id")
    )

    id: int | None = Field(default=None, primary_key=True)
    tenant_id: int


class GuardedPlayer(Model):
    __ferro_table__ = "within_guarded_player"
    __ferro_dtos__ = {
        "GuardedPlayerCard": Read(
            lambda guarded_player: (guarded_player.id, guarded_player.name)
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str
    team_id: int = Field(foreign_key=GuardedTeam)


GuardedTeamCard = GuardedTeam.dtos()["GuardedTeamCard"]
GuardedPlayerCard = GuardedPlayer.dtos()["GuardedPlayerCard"]
guarded_players = Resource(
    GuardedPlayer,
    read=GuardedPlayerCard,
    within={
        "team_id": Resource(
            GuardedTeam, read=GuardedTeamCard, scope={"tenant_id": "tenant_id"}
        )
    },
)
unguarded_players = Resource(
    GuardedPlayer,
    read=GuardedPlayerCard,
    within={"team_id": Resource(GuardedTeam, read=GuardedTeamCard)},
)


def _settings(db_url: str, tenant: int) -> dict[str, str] | None:
    """The tenant setting row security reads, on Postgres; SQLite takes none."""
    return {"app.tenant_id": str(tenant)} if db_url.startswith("postgres") else None


async def tenant_context() -> dict[str, Any]:
    return {"tenant_id": 1}


@pytest.mark.asyncio
async def test_a_parent_under_row_security_hides_another_tenants_players_on_both_databases(
    db_url,
):
    await connect(db_url, auto_migrate=True)
    for tenant in (1, 2):
        async with engines.session(settings=_settings(db_url, tenant)):
            await GuardedTeam.create(id=tenant, tenant_id=tenant)
            await GuardedPlayer.create(
                id=tenant, name=f"Player {tenant}", team_id=tenant
            )

    async def request_session() -> AsyncIterator[None]:
        async with engines.session(settings=_settings(db_url, 1)):
            yield

    class RequestSession(ASGIMiddleware):
        async def handle(self, scope, receive, send, next_app) -> None:
            async with engines.session(settings=_settings(db_url, 1)):
                await next_app(scope, receive, send)

    fastapi_app = FastAPI(dependencies=[Depends(request_session)])
    fastapi_app.include_router(
        FastAPIRouter(guarded_players, prefix="/players", context=tenant_context)
    )
    install(fastapi_app)
    litestar_app = Litestar(
        [LitestarRouter(guarded_players, path="/players", context=tenant_context)],
        middleware=[RequestSession()],
        plugins=[FerroPlugin()],
    )
    answers = []
    for client in (
        FastAPIClient(fastapi_app, raise_server_exceptions=False),
        LitestarClient(app=litestar_app),
    ):
        with client:
            answers.append(
                [_answer(client.get("/players")), _answer(client.get("/players/2"))]
            )
    assert answers[0] == [
        (200, JSON, {"items": [{"id": 1, "name": "Player 1"}], "next_cursor": None}),
        (404, PROBLEM, _not_found("GuardedPlayer", 2)),
    ]
    assert answers[1] == answers[0]


def _startup_refusal(info: pytest.ExceptionInfo[BaseException]) -> str:
    """The TypeError the startup raised, unwrapped from a test client's exception group."""
    error = info.value
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    assert isinstance(error, TypeError), repr(error)
    return str(error)


@pytest.mark.sqlite_only
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_on_sqlite_a_parent_with_unscoped_row_security_stops_the_app_at_startup(
    db_url, framework
):
    @asynccontextmanager
    async def lifespan(app: Any):
        await ferro.connect(db_url, auto_migrate=True)
        yield

    if framework == "fastapi":
        app = FastAPI(lifespan=lifespan)
        app.include_router(FastAPIRouter(unguarded_players, prefix="/players"))
        install(app)
        client: Any = FastAPIClient(app)
    else:
        client = LitestarClient(
            app=Litestar(
                [LitestarRouter(unguarded_players, path="/players")],
                plugins=[FerroPlugin()],
                lifespan=[lifespan],
            )
        )
    with pytest.raises(BaseException) as info:
        with client:
            pass
    message = _startup_refusal(info)
    for name in ("Resource(GuardedTeam)", "row security", "scope="):
        assert name in message, (name, message)
