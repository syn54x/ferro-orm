"""A Pydantic computed field is a Python value, never a column (#1058).

A write lists only the model's columns and never reads the property; a query
that names the computed field is refused with a message that says what it is
and names `Field(generated=...)`.
"""

import pytest
from pydantic import computed_field

import ferro
from ferro import Field, Model

pytestmark = pytest.mark.backend_matrix


class CfPerson(Model):
    id: int | None = Field(default=None, primary_key=True)
    first: str
    last: str

    @computed_field
    @property
    def full(self) -> str:
        return f"{self.first} {self.last}"


class CfBoom(Model):
    id: int | None = Field(default=None, primary_key=True)
    label: str

    @computed_field
    @property
    def loud(self) -> str:
        raise RuntimeError("boom")


REFUSAL = (
    "CfPerson has no queryable column 'full': it is a Pydantic computed field, "
    "which Python computes on each read and no table stores. To filter, sort "
    "or select by it in the database, declare it as a generated column with "
    "Field(generated=...)."
)


async def _rows(table: str) -> list[dict]:
    return [
        dict(row)
        for row in await ferro.fetch_all(f'SELECT * FROM "{table}" ORDER BY id')
    ]


@pytest.mark.asyncio
async def test_a_model_with_a_computed_field_saves_and_updates(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        person = CfPerson(first="Ada", last="Lovelace")
        await person.save()
        person.last = "King"
        await person.save()
        assert await _rows("cfperson") == [{"id": 1, "first": "Ada", "last": "King"}]
    assert person.model_dump() == {
        "id": 1,
        "first": "Ada",
        "last": "King",
        "full": "Ada King",
    }
    async with ferro.engines.session():
        assert (await CfPerson.get(1)).model_dump() == person.model_dump()


@pytest.mark.asyncio
async def test_create_and_bulk_create_store_only_columns(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await CfPerson.create(first="Ada", last="Lovelace")
        await CfPerson.bulk_create([CfPerson(first="Grace", last="Hopper")])
        assert await _rows("cfperson") == [
            {"id": 1, "first": "Ada", "last": "Lovelace"},
            {"id": 2, "first": "Grace", "last": "Hopper"},
        ]


@pytest.mark.asyncio
async def test_a_write_never_reads_the_computed_property(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        boom = CfBoom(label="a")
        await boom.save()
        boom.label = "b"
        await boom.save()
        await CfBoom.bulk_create([CfBoom(label="c")])
        assert [row["label"] for row in await _rows("cfboom")] == ["b", "c"]


@pytest.mark.parametrize(
    "call",
    [
        lambda: CfPerson.where(lambda person: person.full == "x").all(),
        lambda: CfPerson.select(lambda person: person.full).all(),
        lambda: CfPerson.select().order_by("full").all(),
        lambda: CfPerson.select().order_by(lambda person: person.full).all(),
        lambda: CfPerson.where(lambda person: person.id == 1).update(full="x"),
    ],
    ids=["where", "select", "order_by-string", "order_by-lambda", "update"],
)
@pytest.mark.asyncio
async def test_a_query_naming_a_computed_field_says_what_it_is(db_url, call):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(AttributeError) as raised:
            await call()
    assert str(raised.value) == REFUSAL
    assert raised.value.name == "full"
    assert raised.value.obj is CfPerson
