"""Proof prototype for #1156: a sub-route carries the child router's checks.

Claim: a Litestar sub-route handler that the parent router registers, with the
child router's guards and `Provide` dependencies copied onto it, runs the
guards of both routers and resolves the child's dependencies; a dependency
both sides' context functions take resolves once per request, whether the app
provides it or both routers do; and two routers given the same context
function serve the sub-route with that function run once per request.
"""

from litestar import Litestar
from litestar.connection import ASGIConnection
from litestar.di import Provide
from litestar.exceptions import NotAuthorizedException, PermissionDeniedException
from litestar.handlers.base import BaseRouteHandler
from litestar.testing import TestClient
import pytest

from ferro import Field, Model, Read
from ferro.rest import Resource
from ferro.rest.litestar import FerroPlugin, LitestarRouter

pytestmark = [pytest.mark.filterwarnings("ignore")]


class ProofTeam(Model):
    __ferro_dtos__ = {"ProofTeamCard": Read(lambda proof_team: (proof_team.id, proof_team.name))}

    id: int | None = Field(default=None, primary_key=True)
    name: str


class ProofPlayer(Model):
    __ferro_dtos__ = {"ProofPlayerCard": Read(lambda proof_player: (proof_player.id, proof_player.name))}

    id: int | None = Field(default=None, primary_key=True)
    name: str
    team_id: int = Field(foreign_key=ProofTeam)


teams = Resource(ProofTeam, read=ProofTeam.dtos()["ProofTeamCard"])
players = Resource(ProofPlayer, read=ProofPlayer.dtos()["ProofPlayerCard"])
calls: list[str] = []


def current_user(request: "Request") -> str:  # noqa: F821
    calls.append("current_user")
    return request.headers.get("x-user", "anon")


def roster() -> str:
    calls.append("roster")
    return "spring"


async def team_context(current_user: str) -> dict:
    calls.append("team_context")
    return {"side": "team", "user": current_user}


async def player_context(current_user: str, roster: str) -> dict:
    calls.append("player_context")
    return {"side": "player", "user": current_user, "roster": roster}


def require_coach(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if connection.headers.get("x-coach") != "yes":
        raise NotAuthorizedException("coaches only")


def require_member(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if connection.headers.get("x-member") != "yes":
        raise PermissionDeniedException("members only")


def _client(player_ctx, team_ctx, *, user_on="app") -> TestClient:
    user = {"current_user": Provide(current_user, sync_to_thread=False)}
    players_router = LitestarRouter(
        players,
        path="/players",
        context=player_ctx,
        guards=[require_member],
        dependencies={
            "roster": Provide(roster, sync_to_thread=False),
            **(user if user_on == "routers" else {}),
        },
    )
    teams_router = LitestarRouter(
        teams,
        path="/teams",
        context=team_ctx,
        guards=[require_coach],
        children={"players": players_router},
        dependencies=user if user_on == "routers" else {},
    )
    app = Litestar(
        [teams_router, players_router],
        plugins=[FerroPlugin()],
        dependencies=user if user_on == "app" else {},
    )
    return TestClient(app=app)


both = {"x-coach": "yes", "x-member": "yes", "x-user": "ada"}


@pytest.mark.parametrize("user_on", ["app", "routers"])
def test_a_sub_route_runs_both_routers_checks_and_contexts(user_on):
    with _client(player_context, team_context, user_on=user_on) as client:
        calls.clear()
        served = client.get("/teams/3/players", headers=both)
        served_calls = list(calls)
        no_member = client.get("/teams/3/players", headers={**both, "x-member": "no"})
        no_coach = client.get("/teams/3/players", headers={**both, "x-coach": "no"})

    assert served.status_code == 200, served.text
    assert served.json() == {
        "parent": {"side": "team", "user": "ada"},
        "child": {"side": "player", "user": "ada", "roster": "spring"},
    }
    assert served_calls.count("current_user") == 1, served_calls
    assert no_member.status_code == 403, no_member.text
    assert no_coach.status_code == 401, no_coach.text


def test_two_routers_with_one_context_function_run_it_once():
    with _client(team_context, team_context) as client:
        calls.clear()
        served = client.get("/teams/3/players", headers=both)
        served_calls = list(calls)

    assert served.status_code == 200, served.text
    assert served.json() == {
        "parent": {"side": "team", "user": "ada"},
        "child": {"side": "team", "user": "ada"},
    }
    assert served_calls.count("team_context") == 1, served_calls
