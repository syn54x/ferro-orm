"""#1157 proof: the many-to-many members query composes with a read DTO's page.

Claim: a read DTO's query narrowed to one owner's many-to-many members
composes with the child resource's where (scope), sort, page cursor
(position_of + after), count, exists and nested forward relation, on SQLite
and Postgres, and lists each member once.
"""

import pytest

import ferro
from ferro import Field, ManyToMany, Model, Read, Relation, Reverse, Forward
from ferro.rest._membership import members_query
from tests._pass_harness import auto_migrate

pytestmark = [pytest.mark.asyncio, pytest.mark.backend_matrix]


@pytest.fixture
def models():
    from ferro import clear_registry, reset_engine
    from ferro.registry import REGISTRY

    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()

    class Club(Model):
        __ferro_dtos__ = {"ClubCard": Read(lambda club: (club.id, club.name))}

        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Player(Model):
        __ferro_dtos__ = {
            "PlayerCard": Read(
                lambda player: (player.id, player.name, player.rating),
                nested={"club": "ClubCard"},
            )
        }

        id: int | None = Field(default=None, primary_key=True)
        name: str
        rating: int
        league: str
        club_id: int | None = Field(default=None, foreign_key=Club)

        club: Relation[Club | None] = Forward("club_id")
        tournaments: Relation[list["Tournament"]] = Reverse("players")

    class Tournament(Model):
        __ferro_dtos__ = {
            "TournamentCard": Read(lambda tournament: (tournament.id, tournament.name))
        }

        id: int | None = Field(default=None, primary_key=True)
        name: str

        players: Relation[list[Player]] = ManyToMany(through="tournament_players")

    return Club, Player, Tournament


async def test_members_page_composes_with_scope_sort_cursor_and_nesting(
    db_url, models
):
    Club, Player, Tournament = models
    PlayerCard = Player.dtos()["PlayerCard"]
    await auto_migrate(db_url)
    async with ferro.engines.session():
        reds = await Club.create(name="Reds")
        ada = await Player.create(name="Ada", rating=5, league="a", club_id=reds.id)
        bob = await Player.create(name="Bob", rating=9, league="a")
        cy = await Player.create(name="Cy", rating=7, league="a", club_id=reds.id)
        di = await Player.create(name="Di", rating=9, league="a")
        ed = await Player.create(name="Ed", rating=8, league="b")
        open_ = await Tournament.create(name="Open")
        cup = await Tournament.create(name="Cup")
        await open_.players.add(ada, bob, cy, ed)
        await cup.players.add(bob, di)

        members = (
            members_query(PlayerCard, Tournament, "players", open_.id)
            .where(lambda player: player.league == "a")
            .order_by(lambda player: player.rating, "desc")
            .order_by(lambda player: player.id)
        )
        first = await members.limit(2).all()
        rest = await members.after(members.position_of(first[-1])).limit(2).all()
        count = await members.count()
        has_bob = await members.where(lambda player: player.id == bob.id).exists()
        has_di = await members.where(lambda player: player.id == di.id).exists()
        TournamentCard = Tournament.dtos()["TournamentCard"]
        entered = (
            members_query(TournamentCard, Player, "tournaments", bob.id)
            .order_by(lambda tournament: tournament.name)
            .order_by(lambda tournament: tournament.id)
        )
        bobs = await entered.all()
        cys = await members_query(TournamentCard, Player, "tournaments", cy.id).all()

    assert [type(row) for row in first + rest] == [PlayerCard] * 3
    assert [row.name for row in first] == ["Bob", "Cy"]
    assert [row.name for row in rest] == ["Ada"]
    assert members.position_of(first[-1]) == (7, cy.id)
    assert [row.club and row.club.name for row in first + rest] == [None, "Reds", "Reds"]
    assert count == 3
    assert (has_bob, has_di) == (True, False)
    assert [row.name for row in bobs] == ["Cup", "Open"]
    assert [row.name for row in cys] == ["Open"]
