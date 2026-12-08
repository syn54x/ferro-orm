"""A declared reader is a real type to `ty`: every line here type-checks.

Checked by tests/test_static_contracts.py with `ty check`; never run.
"""

from typing import assert_type

from ferro import Field, Forward, Model, ModelReader, Relation


class Columnist(Model):
    id: int | None = Field(default=None, primary_key=True)
    name: str


class Column(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=80)
    body: str
    is_draft: bool = False
    columnist_id: int | None = Field(default=None, foreign_key=Columnist)

    columnist: Relation[Columnist | None] = Forward("columnist_id")


class ColumnistCard(ModelReader[Columnist]):
    id: int
    name: str


class ColumnCard(ModelReader[Column]):
    id: int
    title: str

    columnist: ColumnistCard | None


assert_type(ColumnCard.dto_columns, tuple[str, ...])


async def reads() -> list[ColumnCard]:
    assert_type(await ColumnCard.get(1), ColumnCard)
    assert_type(await ColumnCard.get_or_none(1), ColumnCard | None)
    rows = await ColumnCard.all()
    assert_type(rows, list[ColumnCard])
    assert_type(rows[0].title, str)
    assert_type(rows[0].columnist, ColumnistCard | None)
    assert_type(
        await ColumnCard.where(lambda column: column.is_draft == False).all(),  # noqa: E712
        list[ColumnCard],
    )
    assert_type(
        await ColumnCard.where(lambda column: column.body == "x").first(),
        ColumnCard | None,
    )
    assert_type(await ColumnCard.using("archive").all(), list[ColumnCard])
    # a filter on a column the reader does not list
    return await ColumnCard.where(lambda column: column.body == "x").all()
