"""Runnable companion to the REST router guide's Relations section (docs/pages/guide/rest-router.md).

The models of ``rest_router_relations.py`` with their fields declared in the
``Annotated`` style.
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


async def main() -> None:
    await connect("sqlite::memory:", auto_migrate=True)
    async with engines.session():
        owls = await Team.create(name="Owls")
        await Player.create(name="Ada", team_id=owls.id)
        print([player.name for player in await owls.players.all()])


if __name__ == "__main__":
    asyncio.run(main())
