"""A relation is never inherited: a subclass declares each one again.

```python
class Veteran(Player):
    pass
# TypeError: Veteran.team: Player.team is not inherited, since a relation
# belongs to the class that declares it. Fix it by hand: (1) on Veteran, add
# `team: Relation[Team] = Forward("team_id")`
```

Each test declares its own models in an empty registry, so the names in the
refusals read as a user's would.
"""

import importlib.util
import sys
from typing import Annotated

import pydantic
import pytest
from pydantic import BaseModel

import ferro
from ferro import (
    Field,
    Forward,
    ManyToMany,
    Model,
    Relation,
    Reverse,
    clear_registry,
    engines,
    reset_engine,
)
from ferro.exceptions import InstanceNotLoaded
from ferro.registry import REGISTRY
from ferro.relations.fixes import DeclarationRefusal

pytestmark = pytest.mark.backend_matrix

_NOT_INHERITED = "since a relation belongs to the class that declares it"


@pytest.fixture(autouse=True)
def _empty_registry():
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()
    yield
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()


def _model_names() -> set[str]:
    return {model.__name__ for model in REGISTRY.models().values()}


@pytest.mark.asyncio
async def test_a_subclass_that_inherits_a_forward_relation_is_refused_with_the_line_to_add(
    db_url,
):
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        team_id: int = Field(foreign_key=Team)

        team: Relation[Team] = Forward("team_id")

    with pytest.raises(DeclarationRefusal) as refused:

        class Veteran(Player):
            pass

    assert str(refused.value) == (
        f"Veteran.team: Player.team is not inherited, {_NOT_INHERITED}. Fix it by "
        'hand: (1) on Veteran, add `team: Relation[Team] = Forward("team_id")`'
    )
    assert _model_names() == {"Team", "Player"}


def _league(*relations: str):
    """Team, Tag and a Player declaring those of ``team`` and ``tags`` named."""

    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str = ""

    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)
        label: str = ""

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        team_id: int = Field(foreign_key=Team)

        if "team" in relations:
            team: Relation[Team] = Forward("team_id")
        if "tags" in relations:
            tags: Relation[list[Tag]] = ManyToMany(through="player_tags")

    return Team, Tag, Player


_TEAM_LINE = '`team: Relation[Team] = Forward("team_id")`'
_TAGS_LINE = '`tags: Relation[list[Tag]] = ManyToMany(through="veteran_tags")`'


@pytest.mark.asyncio
async def test_an_inherited_many_to_many_is_refused_with_a_join_table_of_its_own(
    db_url,
):
    Team, Tag, Player = _league("tags")

    with pytest.raises(DeclarationRefusal) as refused:

        class Veteran(Player):
            pass

    assert str(refused.value) == (
        f"Veteran.tags: Player.tags is not inherited, {_NOT_INHERITED}. Fix it by "
        f"hand: (1) on Veteran, add {_TAGS_LINE}"
    )


@pytest.mark.asyncio
async def test_several_inherited_relations_are_one_refusal_with_a_step_each(db_url):
    Team, Tag, Player = _league("team", "tags")

    with pytest.raises(DeclarationRefusal) as refused:

        class Veteran(Player):
            pass

    assert str(refused.value) == (
        f"Veteran.team: Player.team and Player.tags are not inherited, "
        f"{_NOT_INHERITED}. Fix it by hand: (1) on Veteran, add {_TEAM_LINE}; "
        f"(2) on Veteran, add {_TAGS_LINE}"
    )
    assert [(edit.model, edit.action) for edit in refused.value.edits] == [
        ("Veteran", "add"),
        ("Veteran", "add"),
    ]


@pytest.mark.asyncio
async def test_a_subclass_that_redeclares_one_relation_is_refused_for_the_rest(db_url):
    Team, Tag, Player = _league("team", "tags")

    with pytest.raises(DeclarationRefusal) as refused:

        class Veteran(Player):
            team: Relation[Team] = Forward("team_id")

    assert str(refused.value) == (
        f"Veteran.tags: Player.tags is not inherited, {_NOT_INHERITED}. Fix it by "
        f"hand: (1) on Veteran, add {_TAGS_LINE}"
    )


_PRO_TEAM = (
    "ProTeam.players: Team.players is not inherited, and Player.team_id points at "
    "Team, not ProTeam, so ProTeam has no rows for it to read. Declare ProTeam's "
    "columns on a class that subclasses Model alone, sharing behaviour through a "
    "plain class, or declare players on ProTeam over a column that points at it"
)


@pytest.mark.asyncio
async def test_an_inherited_reverse_relation_is_refused_in_words(db_url):
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)

        players: Relation[list["Player"]] = Reverse("team_id")

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        team_id: int = Field(foreign_key=Team)

    with pytest.raises(DeclarationRefusal) as refused:

        class ProTeam(Team):
            pass

    assert str(refused.value) == _PRO_TEAM
    assert refused.value.alternatives == ()


@pytest.mark.asyncio
async def test_an_inherited_reverse_relation_is_refused_ahead_of_any_line(db_url):
    class League(Model):
        id: int | None = Field(default=None, primary_key=True)

    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)
        league_id: int = Field(foreign_key=League)

        league: Relation[League] = Forward("league_id")
        players: Relation[list["Player"]] = Reverse("team_id")  # noqa: F821

    with pytest.raises(DeclarationRefusal) as refused:
        # Before Player is defined: the words are the same.
        class ProTeam(Team):
            pass

    assert str(refused.value) == _PRO_TEAM
    assert refused.value.alternatives == ()


@pytest.mark.asyncio
async def test_an_inherited_reverse_over_a_many_to_many_says_what_it_links(db_url):
    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)

        players: Relation[list["Player"]] = Reverse("tags")

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)

        tags: Relation[list[Tag]] = ManyToMany(through="player_tags")

    with pytest.raises(DeclarationRefusal) as refused:

        class SpecialTag(Tag):
            pass

    assert str(refused.value) == (
        "SpecialTag.players: Tag.players is not inherited, and Player.tags links "
        "Tag, not SpecialTag, so SpecialTag has no rows for it to read. Declare "
        "SpecialTag's columns on a class that subclasses Model alone, sharing "
        "behaviour through a plain class, or declare players on SpecialTag over a "
        "column that points at it"
    )


def _plain_mixin(Team):
    class OnTeam:
        team_id: int = Field(foreign_key=Team)

        team: Relation[Team] = Forward("team_id")

    return OnTeam


def _pydantic_mixin(Team):
    class OnTeam(BaseModel):
        team_id: int = Field(foreign_key=Team)

        team: Relation[Team] = Forward("team_id")

    return OnTeam


def _annotated_mixin(Team):
    class OnTeam:
        team_id: Annotated[int, Field(foreign_key=Team)]

        team: Annotated[Relation[Team], Forward("team_id")]

    return OnTeam


@pytest.mark.asyncio
@pytest.mark.parametrize("mixin", [_plain_mixin, _pydantic_mixin, _annotated_mixin])
async def test_a_relation_inherited_from_a_mixin_is_refused_with_the_line_to_add(
    db_url, mixin
):
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)

    OnTeam = mixin(Team)

    with pytest.raises(DeclarationRefusal) as refused:

        class Member(OnTeam, Model):
            id: int | None = Field(default=None, primary_key=True)

    assert str(refused.value) == (
        f"Member.team: OnTeam.team is not inherited, {_NOT_INHERITED}. Fix it by "
        f"hand: (1) on Member, add {_TEAM_LINE}"
    )
    assert _model_names() == {"Team"}


@pytest.mark.asyncio
async def test_a_subclass_that_redeclares_its_relations_reads_and_writes_its_own_rows(
    db_url,
):
    Team, Tag, Player = _league("team", "tags")

    class Veteran(Player):
        team: Relation[Team] = Forward("team_id")
        tags: Relation[list[Tag]] = ManyToMany(through="veteran_tags")

    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        team_one = await Team.create(name="Rustaceans")
        await Team.create(name="Crabs")
        player = await Player.create(team_id=1)
        veteran = await Veteran.create(team_id=1)
        tag = await Tag.create(label="captain")

        assert veteran.team.id == 1
        veteran.team_id = 2
        assert veteran.team.id == 2
        veteran.team = team_one
        assert veteran.team_id == 1

        (loaded,) = await Veteran.select().include(lambda veteran: veteran.team).all()
        assert loaded.id == veteran.id
        assert loaded.team.name == "Rustaceans"

        await veteran.tags.add(tag)
        assert [linked.id for linked in await veteran.tags.all()] == [tag.id]
        assert await player.tags.all() == []


@pytest.mark.asyncio
async def test_a_model_that_redeclares_its_mixins_relation_reads_it(db_url):
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str = ""

    OnTeam = _plain_mixin(Team)

    class Member(OnTeam, Model):
        id: int | None = Field(default=None, primary_key=True)

        team: Relation[Team] = Forward("team_id")

    assert "team" not in Member.__ferro_columns__
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Team.create(name="Rustaceans")
        member = await Member.create(team_id=1)

        assert member.team.id == 1


# -- beyond the five refusals ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refused_class_leaves_the_registry_as_it_was_and_loads_once_fixed(
    db_url,
):
    Team, Tag, Player = _league("team")
    before = REGISTRY.snapshot()

    with pytest.raises(DeclarationRefusal):

        class Veteran(Player):
            pass

    # No model, table or queued relation of the refused class.
    assert REGISTRY.snapshot() == before

    # The notebook cell, fixed and run again under the same name.
    class Veteran(Player):  # noqa: F811
        team: Relation[Team] = Forward("team_id")

    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Team.create(name="Rustaceans")
        veteran = await Veteran.create(team_id=1)

        assert veteran.team.id == 1


@pytest.mark.asyncio
async def test_a_subclass_levels_down_redeclares_and_is_told_the_nearest_base(db_url):
    Team, Tag, Player = _league("team")

    class Veteran(Player):
        team: Relation[Team] = Forward("team_id")

    with pytest.raises(DeclarationRefusal) as refused:

        class Legend(Veteran):
            pass

    assert str(refused.value) == (
        f"Legend.team: Veteran.team is not inherited, {_NOT_INHERITED}. Fix it by "
        f"hand: (1) on Legend, add {_TEAM_LINE}"
    )

    class Legend(Veteran):  # noqa: F811
        team: Relation[Team] = Forward("team_id")

    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Team.create(name="Rustaceans")
        legend = await Legend.create(team_id=1)

        assert legend.team.id == 1


@pytest.mark.asyncio
async def test_a_subclass_of_two_models_redeclares_the_relations_of_both(db_url):
    Team, Tag, Player = _league("team")

    class Coach(Model):
        id: int | None = Field(default=None, primary_key=True)
        club_id: int = Field(foreign_key=Team)

        club: Relation[Team] = Forward("club_id")

    with pytest.raises(DeclarationRefusal) as refused:

        class PlayerCoach(Player, Coach):
            pass

    assert str(refused.value) == (
        "PlayerCoach.team: Player.team and Coach.club are not inherited, "
        f"{_NOT_INHERITED}. Fix it by hand: (1) on PlayerCoach, add {_TEAM_LINE}; "
        '(2) on PlayerCoach, add `club: Relation[Team] = Forward("club_id")`'
    )

    class PlayerCoach(Player, Coach):  # noqa: F811
        team: Relation[Team] = Forward("team_id")
        club: Relation[Team] = Forward("club_id")

    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Team.create(name="Rustaceans")
        await Team.create(name="Crabs")
        both = await PlayerCoach.create(team_id=1, club_id=2)

        assert (both.team.id, both.club.id) == (1, 2)


@pytest.mark.asyncio
async def test_three_inherited_relations_are_listed_and_keep_their_options(db_url):
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)

    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)

    class Roster(Model):
        __ferro_table__ = "veteran_tags"

        id: int | None = Field(default=None, primary_key=True)

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        team_id: int = Field(foreign_key=Team)
        mentor_id: int | None = Field(
            default=None, foreign_key="Player", on_delete="SET NULL"
        )

        team: Relation[Team] = Forward("team_id")
        mentor: Relation["Player | None"] = Forward("mentor_id")
        tags: Relation[list[Tag]] = ManyToMany(
            through="player_tags", renamed_from="player_labels", reverse_index=False
        )

    with pytest.raises(DeclarationRefusal) as refused:

        class Veteran(Player):
            pass

    assert str(refused.value) == (
        "Veteran.team: Player.team, Player.mentor and Player.tags are not "
        f"inherited, {_NOT_INHERITED}. Fix it by hand: (1) on Veteran, add "
        f"{_TEAM_LINE}; (2) on Veteran, add "
        '`mentor: Relation[Player | None] = Forward("mentor_id")`; (3) on Veteran, '
        "add `tags: Relation[list[Tag]] = "
        'ManyToMany(through="veteran_tags_2", reverse_index=False)`'
    )


@pytest.mark.asyncio
async def test_a_mixins_many_to_many_keeps_its_join_table_until_it_is_taken(db_url):
    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)

    class Tagged:
        tags: Relation[list[Tag]] = ManyToMany(through="member_tags")

    with pytest.raises(DeclarationRefusal) as refused:

        class Member(Tagged, Model):
            id: int | None = Field(default=None, primary_key=True)

    assert refused.value.edits[0].lines == (
        'tags: Relation[list[Tag]] = ManyToMany(through="member_tags")',
    )

    class Member(Tagged, Model):  # noqa: F811
        id: int | None = Field(default=None, primary_key=True)

        tags: Relation[list[Tag]] = ManyToMany(through="member_tags")

    with pytest.raises(DeclarationRefusal) as refused:

        class Guest(Tagged, Model):
            id: int | None = Field(default=None, primary_key=True)

    assert refused.value.edits[0].lines == (
        'tags: Relation[list[Tag]] = ManyToMany(through="guest_tags")',
    )


@pytest.mark.asyncio
async def test_a_mixins_reverse_relation_is_written_as_the_mixin_wrote_it(db_url):
    class Rostered:
        players: Relation[list["Player"]] = Reverse("team_id")  # noqa: F821

    with pytest.raises(DeclarationRefusal) as refused:

        class Team(Rostered, Model):
            id: int | None = Field(default=None, primary_key=True)

    assert str(refused.value) == (
        f"Team.players: Rostered.players is not inherited, {_NOT_INHERITED}. Fix "
        "it by hand: (1) on Team, add "
        '`players: Relation[list["Player"]] = Reverse("team_id")`'
    )


@pytest.mark.asyncio
async def test_an_inherited_relation_that_names_no_model_is_refused_in_words(db_url):
    class OnTeam:
        team_id: int

        team: Relation = Forward("team_id")

    with pytest.raises(DeclarationRefusal) as refused:

        class Member(OnTeam, Model):
            id: int | None = Field(default=None, primary_key=True)

    assert str(refused.value) == (
        "Member.team: OnTeam.team is not inherited, and it names no model, so no "
        "line can be written for Member. Annotate OnTeam.team as Relation[...] of "
        "the model it reads, then declare team on Member the same way"
    )
    assert refused.value.alternatives == ()


# -- the name is free in the subclass ---------------------------------------------------
#
# A relation never reaches the subclass, so a body that declares the name as
# something else has inherited nothing, and nothing of the base's relation
# acts on it.


async def _column_named_team_is_its_own(db_url, Team, Veteran) -> None:
    """``Veteran.team`` is a text column beside ``team_id``; neither moves the other."""
    assert Veteran.__ferro_columns__["team"].python_type is str
    assert Veteran.__ferro_relations__ == {}
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Team.create(name="Rustaceans")
        await Team.create(name="Crabs")
        veteran = await Veteran.create(team_id=1, team="red")
        veteran_id = veteran.id

        veteran.team = "blue"
        assert (veteran.team, veteran.team_id) == ("blue", 1)
        veteran.team_id = 2
        assert (veteran.team, veteran.team_id) == ("blue", 2)
        await veteran.save()

    async with engines.session():
        stored = await Veteran.get(veteran_id)
        assert (stored.team, stored.team_id) == ("blue", 2)
        assert await Veteran.where(lambda veteran: veteran.team == "blue").count() == 1
        row = await ferro.fetch_one(
            f'SELECT "team", "team_id" FROM "{Veteran.__ferro_table__}"'
        )
        assert row == {"team": "blue", "team_id": 2}
        # The column's own default, not anything of the base's relation.
        assert (await Veteran.create(team_id=1)).team == "x"


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:Field name .* shadows an attribute:UserWarning")
async def test_a_column_under_a_model_bases_relation_name_is_the_subclasss_own(db_url):
    Team, Tag, Player = _league("team")

    class Veteran(Player):
        team: str = "x"

    assert _model_names() == {"Team", "Tag", "Player", "Veteran"}
    await _column_named_team_is_its_own(db_url, Team, Veteran)


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:Field name .* shadows an attribute:UserWarning")
async def test_a_column_under_a_mixins_relation_name_is_the_models_own(db_url):
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str = ""

    OnTeam = _plain_mixin(Team)

    class Member(OnTeam, Model):
        id: int | None = Field(default=None, primary_key=True)
        team: str = "x"

    await _column_named_team_is_its_own(db_url, Team, Member)


@pytest.mark.asyncio
async def test_a_plain_attribute_under_a_relations_name_is_the_subclasss_own(db_url):
    Team, Tag, Player = _league("team")

    class Veteran(Player):
        team = None

    assert Veteran.__ferro_relations__ == {}
    assert "team" not in Veteran.__ferro_columns__
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Team.create(name="Rustaceans")
        veteran = await Veteran.create(team_id=1)

        assert veteran.team is None
        veteran.team_id = 2
        assert veteran.team is None


@pytest.mark.asyncio
async def test_a_method_under_a_relations_name_is_the_subclasss_own(db_url):
    Team, Tag, Player = _league("team")

    class Veteran(Player):
        def team(self) -> str:
            return f"team {self.team_id}"

    assert Veteran.__ferro_relations__ == {}
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Team.create(name="Rustaceans")
        veteran = await Veteran.create(team_id=1)

        assert veteran.team() == "team 1"
        veteran.team_id = 2
        assert veteran.team() == "team 2"


# -- the nearest declaration owns the name ----------------------------------------------
#
# One rule: a name belongs to the nearest class in the resolution order whose
# body declares it. Each cell is a root that declares `team` as a relation,
# a nearer declaration of `team` of one kind, and a leaf model that many
# levels below it.

_PK = "id: int | None = Field(default=None, primary_key=True)"
_ROOTS = {
    "model": f"class Root(Model):\n    {_PK}\n",
    "mixin": "class Root:\n",
    "pydantic mixin": "class Root(BaseModel):\n",
}
_ROOT_BODY = (
    "    team_id: int = Field(foreign_key=Team)\n\n"
    '    team: Relation[Team] = Forward("team_id")\n'
)
_NEAREST = {
    "relation": 'team: Relation[Team] = Forward("team_id")',
    "column": 'team: str = "x"',
    "attribute": "team = None",
    "method": 'def team(self): return "m"',
}
_HEAD = (
    "from pydantic import BaseModel\n"
    "from ferro import Field, Forward, Model, Relation\n\n"
    f'class Team(Model):\n    {_PK}\n    name: str = ""\n'
)


def _cell_source(base: str, kind: str, levels_up: int) -> str:
    """The cell's module: Root, the classes between, and the model Leaf."""
    model = base == "model"
    leaf = "class Leaf({})" if model else "class Leaf({}, Model)"
    own = "" if model else f"    {_PK}\n"
    source = _HEAD + _ROOTS[base] + _ROOT_BODY
    if levels_up == 0:
        return source + f"{leaf.format('Root')}:\n{own}    {_NEAREST[kind]}\n"
    source += f"class Mid(Root):\n    {_NEAREST[kind]}\n"
    above = "Mid"
    if levels_up == 2:
        source += "class Mid2(Mid):\n    pass\n"
        above = "Mid2"
    return source + f"{leaf.format(above)}:\n{own or '    pass' + chr(10)}"


def _load(tmp_path, source: str):
    """``source`` imported as a module of its own."""
    name = f"inheritance_cell_{abs(hash(source))}"
    path = tmp_path / f"{name}.py"
    path.write_text(source)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


# A plain attribute or a method over a relation that a base which is not a
# model declares is left out. Pydantic keeps the mixin's `Relation[...]`
# annotation as a field whose default is the attribute or the method, so the
# model is defined and `connect()` raises `ValueError: unresolvable type on
# column 'team'`, as a model body's own `team: Relation[Team] = None` does.
# That failure is not about inheritance and is as it was before this rule.
_CELLS = [
    (base, kind, levels_up)
    for base in _ROOTS
    for kind in _NEAREST
    for levels_up in (0, 1, 2)
    if base == "model" or kind in ("relation", "column")
]


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:Field name .* shadows an attribute:UserWarning")
@pytest.mark.parametrize(("base", "kind", "levels_up"), _CELLS)
async def test_the_nearest_declaration_of_a_name_owns_it(
    db_url, tmp_path, base, kind, levels_up
):
    source = _cell_source(base, kind, levels_up)
    if kind == "relation" and levels_up:
        # The first class below the relation that does not declare it.
        refused = "Mid2" if base == "model" and levels_up == 2 else "Leaf"
        with pytest.raises(DeclarationRefusal) as refusal:
            _load(tmp_path, source)
        assert str(refusal.value) == (
            f"{refused}.team: Mid.team is not inherited, {_NOT_INHERITED}. Fix it "
            f"by hand: (1) on {refused}, add {_TEAM_LINE}"
        )
        return

    cell = _load(tmp_path, source)
    Team, Leaf = cell.Team, cell.Leaf
    if kind == "column":
        await _column_named_team_is_its_own(db_url, Team, Leaf)
        return
    assert "team" not in Leaf.__ferro_columns__
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Team.create(name="Rustaceans")
        leaf = await Leaf.create(team_id=1)
        if kind == "relation":
            assert leaf.team.id == 1
        elif kind == "attribute":
            assert leaf.team is None
        else:
            assert leaf.team() == "m"


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:Field name .* shadows an attribute:UserWarning")
async def test_of_two_bases_the_first_in_the_resolution_order_owns_the_name(db_url):
    Team, Tag, Player = _league("team")

    class Scout(Model):
        id: int | None = Field(default=None, primary_key=True)
        team: str = "x"

    with pytest.raises(DeclarationRefusal) as refused:

        class PlayerScout(Player, Scout):
            pass

    assert str(refused.value) == (
        f"PlayerScout.team: Player.team is not inherited, {_NOT_INHERITED}. Fix it "
        f"by hand: (1) on PlayerScout, add {_TEAM_LINE}"
    )

    class ScoutPlayer(Scout, Player):
        pass

    await _column_named_team_is_its_own(db_url, Team, ScoutPlayer)


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:Field name .* shadows an attribute:UserWarning")
async def test_a_column_over_a_reverse_relation_leaves_no_reverse_of_the_bases(db_url):
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)

        players: Relation[list["Player"]] = Reverse("team_id")  # noqa: F821

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        team_id: int = Field(foreign_key=Team)

    # Defined before relations resolve, while Team.players is unresolved.
    class ProTeam(Team):
        players: str = "x"

    ferro.ensure_resolved_modelset()

    # Defined after, once Team.players is the resolved relation.
    class Rookies(ProTeam):
        pass

    ferro.ensure_resolved_modelset()
    assert "players" in Team.__ferro_reverse_specs__
    for model in (ProTeam, Rookies):
        assert model.__ferro_reverse_specs__ == {}
        assert model.__ferro_columns__["players"].python_type is str
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        rookies = await Rookies.create()
        assert rookies.players == "x"
        rookies.players = "y"
        assert rookies.players == "y"


@pytest.mark.asyncio
async def test_a_model_made_by_create_model_is_refused_like_any_subclass(db_url):
    Team, Tag, Player = _league("team")

    with pytest.raises(DeclarationRefusal) as refused:
        pydantic.create_model("Vet", __base__=Player)

    assert (refused.value.model, refused.value.field) == ("Vet", "team")
    assert refused.value.reason == f"Player.team is not inherited, {_NOT_INHERITED}"

    Vet = pydantic.create_model(
        "Vet", __base__=Player, team=(Relation[Team], Forward("team_id"))
    )
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Team.create(name="Rustaceans")
        assert (await Vet.create(team_id=1)).team.id == 1


@pytest.mark.asyncio
async def test_a_relations_attribute_reads_on_its_own_class_as_it_always_has(db_url):
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)

        players: Relation[list["Player"]] = Reverse("team_id")  # noqa: F821

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        team_id: int = Field(foreign_key=Team)

        team: Relation[Team] = Forward("team_id")

    assert Team.players is None
    assert Team(id=1).players is None
    assert Player.team.field_name == "team"
    ferro.ensure_resolved_modelset()
    assert Team.players.field_name == "players"
    assert Team.__ferro_reverse_specs__["players"].child_fk_column == "team_id"


# -- a column over a base's relation is a column, at every entry ------------------------
#
# A relation is several attributes and records that Python inheritance hands
# to a subclass. Each cell declares `link` as a relation on Base and as a
# column on a subclass, and holds the subclass (Subject) to one thing at
# every way in: it behaves exactly as Control does, a model with the same
# columns and no base that holds a relation.

_BASE_RELATION = {
    "forward": 'link: Relation[Team] = Forward("team_id")',
    "reverse": 'link: Relation[list["Fan"]] = Reverse("base_id")',
    "many-to-many": 'link: Relation[list[Tag]] = ManyToMany(through="base_links")',
}
_ENTRY_HEAD = f"""\
from typing import ClassVar

import ferro
from ferro import Field, Forward, ManyToMany, Model, Relation, Reverse

class Slot:
    def __get__(self, instance, owner):
        return self if instance is None else instance.__dict__.get("_link", "x")

    def __set__(self, instance, value):
        instance.__dict__["_link"] = value

class Team(Model):
    {_PK}

class Tag(Model):
    {_PK}

class Base(Model):
    {_PK}
    team_id: int = Field(foreign_key=Team)

    RELATION

class Fan(Model):
    {_PK}
    base_id: int = Field(foreign_key=Base)

"""
_ENTRY_TAIL = f"""\
class Control(Model):
    {_PK}
    team_id: int = Field(foreign_key=Team)
DECLARED

class RequiredControl(Model):
    {_PK}
    team_id: int = Field(foreign_key=Team)
    link: str

class Required(Base):
    link: str

class Holder(Model):
    {_PK}
    subject_id: int = Field(foreign_key=Subject)
    control_id: int = Field(foreign_key=Control)

    subject: Relation[Subject] = Forward("subject_id")
    control: Relation[Control] = Forward("control_id")
"""
_SUBJECT = {
    "the class": "class Subject(Base):\nDECLARED\n\n",
    "one level up": ("class Mid(Base):\nDECLARED\n\nclass Subject(Mid):\n    pass\n\n"),
}
# What the subclass declares under the relation's name.
_DECLARED = {
    "column": '    link: str = "x"',
    "property": """\
    @property
    def link(self):
        return self.__dict__.get("_link", "x")

    @link.setter
    def link(self, value):
        self.__dict__["_link"] = value""",
    # A descriptor Pydantic accepts in a model body is annotated ClassVar.
    "descriptor": "    link: ClassVar[Slot] = Slot()",
}


def _entry_source(
    relation: str, declared_on: str, resolved: bool, declares: str = "column"
) -> str:
    """Base with `link` a relation, then Subject, Control and Holder, defined
    before relations resolve or after."""
    resolve = "ferro.ensure_resolved_modelset()\n\n" if resolved else ""
    head = _ENTRY_HEAD.replace("RELATION", _BASE_RELATION[relation])
    source = head + resolve + _SUBJECT[declared_on] + _ENTRY_TAIL
    return source.replace("DECLARED", _DECLARED[declares])


def _same(text: str) -> str:
    """``text`` with the two models' names made one, so outcomes compare."""
    for name in ("Subject", "Control", "Required"):
        text = text.replace(name, "M").replace(name.lower(), "m")
    return text


def _outcome(read) -> tuple[str, str]:
    """What ``read`` gives: its value, or the error it raises."""
    try:
        return "value", _same(repr(read()))
    except Exception as error:
        return type(error).__name__, _same(str(error))


def _on_instance(instance) -> dict[str, tuple[str, str]]:
    """Every way into `link` on one instance, in order: read, dump, copy,
    assign, key change."""

    def assign():
        instance.link = "y"
        return instance.link, instance.team_id

    def change_key():
        instance.team_id = 2
        return instance.link, instance.team_id

    return {
        "read": _outcome(lambda: instance.link),
        "dump": _outcome(lambda: instance.model_dump()),
        "copy": _outcome(lambda: instance.model_copy(update={"link": "c"}).link),
        "assign": _outcome(assign),
        "key change": _outcome(change_key),
    }


async def _through_queries(model) -> dict[str, tuple[str, str]]:
    """`link` named in a query: filtered on, ordered by, and included."""
    outcomes = {}
    for entry, query in {
        "where": lambda: model.where(lambda row: row.link == "x").count(),
        "order_by": lambda: model.order_by(lambda row: row.link).all(),
        "include": lambda: model.select().include(lambda row: row.link).all(),
    }.items():
        try:
            outcomes[entry] = "value", _same(repr(await query()))
        except Exception as error:
            outcomes[entry] = type(error).__name__, _same(str(error))
    return outcomes


_ENTRY_CELLS = [
    (relation, declared_on, resolved)
    for relation in _BASE_RELATION
    for declared_on in _SUBJECT
    for resolved in (False, True)
]


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:Field name .* shadows an attribute:UserWarning")
@pytest.mark.parametrize(("relation", "declared_on", "resolved"), _ENTRY_CELLS)
async def test_a_column_over_a_bases_relation_is_a_column_at_every_entry(
    db_url, tmp_path, relation, declared_on, resolved
):
    cell = _load(tmp_path, _entry_source(relation, declared_on, resolved))
    Subject, Control, Holder = cell.Subject, cell.Control, cell.Holder

    # The declaration: the same field, the same column, no relation record.
    for model, control in ((Subject, Control), (cell.Required, cell.RequiredControl)):
        assert repr(model.model_fields["link"]) == repr(control.model_fields["link"])
        assert model.model_fields["link"].is_required() is (model is cell.Required)
        assert model.__ferro_columns__["link"] == control.__ferro_columns__["link"]
        assert model.__ferro_relations__ == {}
    assert _outcome(lambda: Subject.link) == _outcome(lambda: Control.link)

    # Constructed, before any connection.
    assert _on_instance(Subject(team_id=1)) == _on_instance(Control(team_id=1))

    ferro.ensure_resolved_modelset()
    assert Subject.__ferro_relation_specs__ == Subject.__ferro_reverse_specs__ == {}
    assert Subject.__ferro_relation_key_columns__ == frozenset()
    assert _outcome(lambda: Subject.link) == _outcome(lambda: Control.link)
    assert _on_instance(Subject(team_id=1)) == _on_instance(Control(team_id=1))

    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await cell.Team.create()
        await cell.Team.create()
        for model in (Subject, Control):
            await model.create(team_id=1)
            await model.create(team_id=1, link="z")
        await Holder.create(subject_id=1, control_id=1)

    async with engines.session():
        assert await _through_queries(Subject) == await _through_queries(Control)
        fetched = await Subject.get(1), await Control.get(1)
        assert fetched[0].link == "x"
        assert _on_instance(fetched[0]) == _on_instance(fetched[1])
        # Saved by name, as a column is.
        for row in fetched:
            await row.save(only={"link"})

    async with engines.session():
        assert (await Subject.get(1)).link == (await Control.get(1)).link == "y"

    async with engines.session():
        holder = await Holder.get(1)
        unloaded = _on_instance(holder.subject)
        assert unloaded == _on_instance(holder.control)
        # Nothing but its key: every entry is the refusal, naming how to load.
        for kind, message in unloaded.values():
            assert kind == "InstanceNotLoaded", unloaded
            assert "include(lambda holder: holder.m)" in message, message
            assert "await holder.m.load()" in message, message
        with pytest.raises(InstanceNotLoaded):
            holder.subject.link

        await holder.subject.load()
        await holder.control.load()
        assert holder.subject.link == "y"
        assert _on_instance(holder.subject) == _on_instance(holder.control)

    async with engines.session():
        # An unloaded instance a later fetch of its row fills in place.
        holder = await Holder.get(1)
        held = holder.subject, holder.control
        assert await Subject.get(1) is held[0] and await Control.get(1) is held[1]
        assert _on_instance(held[0]) == _on_instance(held[1])

    async with engines.session():
        (holder,) = await (
            Holder.select()
            .include(lambda holder: holder.subject)
            .include(lambda holder: holder.control)
            .all()
        )
        assert holder.subject.link == "y"
        assert _on_instance(holder.subject) == _on_instance(holder.control)


_ATTRIBUTE_CELLS = [
    (relation, declares, declared_on)
    for relation in _BASE_RELATION
    for declares in ("property", "descriptor")
    for declared_on in _SUBJECT
]


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:Field name .* shadows an attribute:UserWarning")
@pytest.mark.parametrize(("relation", "declares", "declared_on"), _ATTRIBUTE_CELLS)
async def test_an_attribute_over_a_bases_relation_is_its_own_at_every_entry(
    db_url, tmp_path, relation, declares, declared_on
):
    source = _entry_source(relation, declared_on, False, declares)
    cell = _load(tmp_path, source)
    Subject, Control, Holder = cell.Subject, cell.Control, cell.Holder

    # No relation, no column, and Pydantic's own mark for the name and no other.
    assert Subject.__ferro_relations__ == {}
    assert "link" not in Subject.__ferro_columns__
    assert ("link" in Subject.__class_vars__) is ("link" in Control.__class_vars__)
    assert _on_instance(Subject(team_id=1)) == _on_instance(Control(team_id=1))
    if declares == "property":
        # Assigned through its setter, as on a model with no such base.
        subject = Subject(team_id=1)
        subject.link = "z"
        assert subject.link == "z"

    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await cell.Team.create()
        await cell.Team.create()
        await Subject.create(team_id=1)
        await Control.create(team_id=1)
        await Holder.create(subject_id=1, control_id=1)

    async with engines.session():
        assert await _through_queries(Subject) == await _through_queries(Control)
        fetched = await Subject.get(1), await Control.get(1)
        assert _on_instance(fetched[0]) == _on_instance(fetched[1])

    async with engines.session():
        holder = await Holder.get(1)
        assert _on_instance(holder.subject) == _on_instance(holder.control)
        await holder.subject.load()
        await holder.control.load()
        assert _on_instance(holder.subject) == _on_instance(holder.control)
