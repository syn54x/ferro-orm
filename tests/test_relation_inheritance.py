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

from typing import Annotated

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
