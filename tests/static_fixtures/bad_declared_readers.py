"""Reads `ty` flags on a declared reader's rows.

Checked by tests/test_static_contracts.py with `ty check`; never run.
"""

from ferro import Field, Model, ModelReader


class Feuilleton(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str


class FeuilletonCard(ModelReader[Feuilleton]):
    id: int
    title: str


async def misuse() -> None:
    row = await FeuilletonCard.get(1)
    row.body  # line 22: unresolved-attribute, a column the reader does not list
    model: Feuilleton = row  # line 23: invalid-assignment
    models: list[Feuilleton] = await FeuilletonCard.all()  # line 24: invalid-assignment
    del model, models
