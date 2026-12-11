"""Runnable companion to the REST router guide's many-to-many membership, Litestar tab (docs/pages/guide/rest-router.md).

A Litestar app serving the tournaments and players of ``relationships.py``,
with each tournament's players served as its membership. It runs through
Litestar's sync ``TestClient`` used with ``with``, so the app's own startup
connects Ferro, and the rows are added on the app's own loop before the
requests.
"""

import json

from litestar.testing import TestClient

from ferro import engines
from relationships import Team

# --8<-- [start:app]
from litestar import Litestar

from ferro import Read, Update, connect, create_dto
from ferro.rest import Resource
from ferro.rest.litestar import FerroPlugin, LitestarRouter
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


async def connect_ferro() -> None:
    await connect("sqlite::memory:", auto_migrate=True)


players_router = LitestarRouter(players, path="/players")
tournaments_router = LitestarRouter(
    tournaments, path="/tournaments", children={"players": players_router}
)

app = Litestar(
    [tournaments_router, players_router],
    on_startup=[connect_ferro],
    plugins=[FerroPlugin()],
)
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
    with TestClient(app=app) as client:
        client.blocking_portal.call(add_tournaments)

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
