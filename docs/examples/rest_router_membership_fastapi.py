"""Runnable companion to the REST router guide's many-to-many membership, FastAPI tab (docs/pages/guide/rest-router.md).

A FastAPI app serving the tournaments and players of ``relationships.py``,
with each tournament's players served as its membership. It runs through
FastAPI's sync ``TestClient`` used with ``with``, so the app's own lifespan
connects Ferro, and the rows are added on the app's own loop before the
requests.
"""

import json

from fastapi.testclient import TestClient

from ferro import engines
from relationships import Team

# --8<-- [start:app]
from contextlib import asynccontextmanager

from fastapi import FastAPI

from ferro import Read, Update, connect, create_dto
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
from relationships import Player, Tournament

PlayerCard = create_dto(
    "PlayerCard", Player, Read(lambda player: (player.id, player.name))
)
TournamentCard = create_dto(
    "TournamentCard",
    Tournament,
    Read(lambda tournament: (tournament.id, tournament.name)),
)
TournamentEdit = create_dto(
    "TournamentEdit", Tournament, Update(lambda tournament: (tournament.name,))
)

players = Resource(Player, read=PlayerCard, sorts=lambda player: (player.name,))
tournaments = Resource(Tournament, read=TournamentCard, update=TournamentEdit)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect("sqlite::memory:", auto_migrate=True)
    yield


players_router = FastAPIRouter(players, prefix="/players")
tournaments_router = FastAPIRouter(
    tournaments, prefix="/tournaments", children={"players": players_router}
)

app = FastAPI(lifespan=lifespan)
app.include_router(tournaments_router)
app.include_router(players_router)
install(app)
# --8<-- [end:app]


async def add_tournaments() -> None:
    """Ada (1), Bob (2) and Cy (3) of one team; the Open (1) holds Ada and Bob."""
    async with engines.session():
        team = await Team.create(name="Rustaceans")
        ada, bob, cy = [
            await Player.create(name=name, team_id=team.id)
            for name in ("Ada", "Bob", "Cy")
        ]
        open_ = await Tournament.create(name="Open")
        await open_.players.add(ada, bob)


def main() -> None:
    with TestClient(app) as client:
        client.portal.call(add_tournaments)

        # --8<-- [start:requests]
        members = client.get("/tournaments/1/players", params={"sort": "-name"})
        print(json.dumps(members.json(), indent=2))

        added = client.put("/tournaments/1/players/3")
        print(added.status_code, repr(added.text))
        again = client.put("/tournaments/1/players/3")
        print(again.status_code, repr(again.text))

        removed = client.delete("/tournaments/1/players/1")
        print(removed.status_code, repr(removed.text))
        listed = client.get("/tournaments/1/players").json()["items"]
        print([card["name"] for card in listed])

        missing = client.put("/tournaments/1/players/99")
        print(missing.status_code, missing.headers["content-type"])
        print(json.dumps(missing.json(), indent=2))
        # --8<-- [end:requests]


if __name__ == "__main__":
    main()
