"""Prototype proof: a parent rule as `key IS NULL OR EXISTS (parent by key AND parent's rules)`.

Claim: a players resource whose parent rule is the teams resource's
reachable conditions inside one EXISTS correlated on the team's primary key
(a null key passing) hides every player whose team the teams resource
hides, for page, a filter, count, get, update and delete, on SQLite and
Postgres, when the teams resource's `where` tests a reverse relation and
the teams resource has its own parent rule over clubs (rules chain).

The prototype sets `within` after the resource is built, so the base run
fails on the rows answered, not on an unknown keyword.
"""

from typing import Any

import pytest

from ferro import Field, Model, Read, Relation, Reverse, Update, connect, engines
from ferro.rest import Problem, Resource

pytestmark = [pytest.mark.backend_matrix]


class RuleClub(Model):
    __ferro_table__ = "rule_club"
    __ferro_dtos__ = {"ClubCard": Read(lambda rule_club: (rule_club.id,))}

    id: int | None = Field(default=None, primary_key=True)
    league_id: int


class RuleTeam(Model):
    __ferro_table__ = "rule_team"
    __ferro_dtos__ = {"TeamCard": Read(lambda rule_team: (rule_team.id,))}

    id: int | None = Field(default=None, primary_key=True)
    club_id: int = Field(foreign_key=RuleClub)

    sponsors: Relation[list["RuleSponsor"]] = Reverse("team_id")


class RuleSponsor(Model):
    __ferro_table__ = "rule_sponsor"

    id: int | None = Field(default=None, primary_key=True)
    team_id: int = Field(foreign_key=RuleTeam)


class RulePlayer(Model):
    __ferro_table__ = "rule_player"
    __ferro_dtos__ = {
        "PlayerCard": Read(
            lambda rule_player: (rule_player.id, rule_player.name, rule_player.team_id)
        ),
        "PlayerRename": Update(lambda rule_player: (rule_player.name,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str
    team_id: int | None = Field(default=None, foreign_key=RuleTeam)


clubs = Resource(
    RuleClub, read=RuleClub.dtos()["ClubCard"], scope={"league_id": "league_id"}
)
teams = Resource(
    RuleTeam,
    read=RuleTeam.dtos()["TeamCard"],
    where=lambda rule_team: rule_team.sponsors.exists(),
)
teams.within = {"club_id": clubs}
players = Resource(
    RulePlayer,
    read=RulePlayer.dtos()["PlayerCard"],
    update=RulePlayer.dtos()["PlayerRename"],
    filters=lambda rule_player: (rule_player.team_id,),
)
players.within = {"team_id": teams}

CONTEXT = {"league_id": 1}


async def _status(call: Any) -> Any:
    try:
        return await call
    except Problem as problem:
        return problem.status


@pytest.mark.asyncio
async def test_a_hidden_parent_hides_its_rows_from_every_read(db_url):
    """Team 2 has no sponsor (parent where); team 3's club is in league 2 (chain)."""
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await RuleClub.bulk_create([RuleClub(id=1, league_id=1), RuleClub(id=2, league_id=2)])
        await RuleTeam.bulk_create(
            [RuleTeam(id=1, club_id=1), RuleTeam(id=2, club_id=1), RuleTeam(id=3, club_id=2)]
        )
        await RuleSponsor.bulk_create([RuleSponsor(team_id=1), RuleSponsor(team_id=3)])
        await RulePlayer.bulk_create(
            [
                RulePlayer(id=1, name="Ada", team_id=1),
                RulePlayer(id=2, name="Bea", team_id=2),
                RulePlayer(id=3, name="Cy", team_id=3),
                RulePlayer(id=4, name="Dee", team_id=None),
            ]
        )
        page = await players.page(CONTEXT)
        filtered = await players.page(CONTEXT, filters={"team_id": 2})
        fixed = await players.page(CONTEXT, fixed={"team_id": 3})
        answers = {
            "page": [row.id for row in page.items],
            "filter": [row.id for row in filtered.items],
            "fixed": [row.id for row in fixed.items],
            "count": await players.count(CONTEXT),
            "get": [
                await _status(players.get(CONTEXT, pk)) for pk in (1, 2, 3, 4)
            ],
            "update": [
                await _status(players.update(CONTEXT, pk, {"name": "X"}))
                for pk in (2, 3)
            ],
            "delete": [await _status(players.delete(CONTEXT, pk)) for pk in (2, 3)],
        }
        left = sorted(player.id for player in await RulePlayer.select().all())
        names = {p.id: p.name for p in await RulePlayer.select().all()}
    get_ok = [a if isinstance(a, int) else a.id for a in answers["get"]]
    assert answers["page"] == [1, 4]
    assert answers["filter"] == []
    assert answers["fixed"] == []
    assert answers["count"] == 2
    assert get_ok == [1, 404, 404, 4]
    assert answers["update"] == [404, 404]
    assert answers["delete"] == [404, 404]
    assert left == [1, 2, 3, 4]
    assert names[2] == "Bea" and names[3] == "Cy"
