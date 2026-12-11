"""Runnable companion to the REST router guide's Relations section (docs/pages/guide/rest-router.md).

Teams and their players. ``rest_router_fastapi.py`` and
``rest_router_litestar.py`` import the models from here and serve the players
under their team, so importing this module only declares them.
"""

import asyncio
from typing import Annotated

from ferro import connect, engines

# --8<-- [start:models]
from ferro import Field, Forward, Model, Read, Relation, Reverse, Write


class Team(Model):
    __ferro_dtos__ = {"TeamCard": Read(lambda team: (team.id, team.name))}

    id: Annotated[int | None, Field(primary_key=True)] = None
    name: str

    players: Relation[list["Player"]] = Reverse("team_id")


class Player(Model):
    __ferro_dtos__ = {
        "PlayerCard": Read(lambda player: (player.id, player.name, player.team_id)),
        "PlayerCreate": Write(lambda player: (player.name,)),
    }

    id: Annotated[int | None, Field(primary_key=True)] = None
    name: str
    team_id: Annotated[int, Field(foreign_key=Team)]

    team: Relation[Team] = Forward("team_id")


# --8<-- [end:models]


async def add_teams() -> None:
    """Teams 1 and 2, with Ada, Bea and Cy in team 1 and Dee in team 2."""
    async with engines.session():
        await Team.bulk_create([Team(name="Owls"), Team(name="Hawks")])
        await Player.bulk_create(
            [
                Player(name="Ada", team_id=1),
                Player(name="Bea", team_id=1),
                Player(name="Cy", team_id=1),
                Player(name="Dee", team_id=2),
            ]
        )


async def main() -> None:
    await connect("sqlite::memory:", auto_migrate=True)
    await add_teams()
    async with engines.session():
        owls = await Team.get(1)
        print([player.name for player in await owls.players.all()])


if __name__ == "__main__":
    asyncio.run(main())
