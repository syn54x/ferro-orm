"""PROTOTYPE proof (#1098): the core fills a model reader's rows directly."""

import datetime
import decimal
import enum
import uuid
from typing import Annotated

import pytest
from pydantic import BaseModel, Base64Bytes, field_validator

import ferro
from ferro import FerroField, Model, clear_registry, reset_engine
from ferro.reader import make_reader

pytestmark = pytest.mark.backend_matrix

VALIDATOR_RUNS = []


class Role(enum.StrEnum):
    ADMIN = "admin"
    MEMBER = "member"


class Shade(BaseModel):
    width: int
    color: str


@pytest.fixture(autouse=True)
def cleanup():
    from ferro.registry import REGISTRY

    REGISTRY.reset_for_test()
    reset_engine()
    clear_registry()
    yield
    REGISTRY.reset_for_test()


@pytest.mark.asyncio
async def test_reader_rows_are_filled_by_the_core_and_dump_as_the_model(db_url):
    class Specimen(Model):
        id: Annotated[int | None, FerroField(primary_key=True)] = None
        aware_at: datetime.datetime
        day: datetime.date
        token: uuid.UUID
        amount: decimal.Decimal
        payload: dict
        labels: list[str]
        shade: Shade
        avatar: Base64Bytes
        role: Role
        name: str
        secret_note: str
        note: str | None = None

        @field_validator("name")
        @classmethod
        def count(cls, value: str) -> str:
            VALIDATOR_RUNS.append(value)
            return value

    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    async with ferro.engines.session():
        await Specimen(
            aware_at=datetime.datetime(2024, 3, 15, 13, 45, tzinfo=datetime.UTC),
            day=datetime.date(2024, 3, 15),
            token=uuid.UUID("0192aef3-4c92-7d21-a3ee-cdd8ab21b1c4"),
            amount=decimal.Decimal("123.45"),
            payload={"k": [1, {"z": None}]},
            labels=["x", "y"],
            shade=Shade(width=3, color="amber"),
            avatar=b"aGkh",
            role=Role.ADMIN,
            name="specimen",
            secret_note="never selected",
        ).save()

        listed = tuple(c for c in Specimen.model_fields if c != "secret_note")
        SpecimenRead = make_reader("SpecimenRead", Specimen, tuple(reversed(listed)))
        full = (await Specimen.all())[0]
        VALIDATOR_RUNS.clear()

        sql = await SpecimenRead.where(lambda specimen: specimen.secret_note != "").all.sql()
        assert '"secret_note" AS' not in sql.sql and "secret_note" in sql.sql

        [row] = await SpecimenRead.where(lambda specimen: specimen.secret_note != "").all()

        assert type(row) is SpecimenRead
        assert row.__pydantic_extra__ is None
        assert list(row.__dict__) == list(listed)
        assert row.__pydantic_fields_set__ == set(listed)
        assert type(row.role) is Role and type(row.shade) is Shade
        assert row.model_dump() == full.model_dump(include=set(listed))
        assert row.model_dump_json() == full.model_dump_json(include=set(listed))
        assert VALIDATOR_RUNS == []
        with pytest.raises(Exception, match="frozen"):
            row.name = "changed"


@pytest.mark.asyncio
async def test_a_nested_forward_reader_is_loaded_in_one_statement_and_filled_by_the_core(db_url):
    """PROTOTYPE proof (#1099)."""
    from ferro import Field, Forward, Relation

    class Author(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str
        role: Role
        email: str

        @field_validator("name")
        @classmethod
        def count(cls, value: str) -> str:
            VALIDATOR_RUNS.append(value)
            return value

    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str
        author_id: int | None = Field(default=None, foreign_key=Author)

        author: Relation[Author | None] = Forward("author_id")

    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    sent: list[str] = []
    async with ferro.engines.session():
        ada = Author(name="Ada", role=Role.ADMIN, email="ada@example.com")
        await ada.save()
        await Article(title="one", author_id=ada.id).save()
        await Article(title="two").save()

        AuthorRead = make_reader("AuthorRead", Author, ("id", "name", "role"))
        ArticleRead = make_reader(
            "ArticleRead", Article, ("id", "title"), nested={"author": AuthorRead}
        )
        VALIDATOR_RUNS.clear()

        import logging

        class Tap(logging.Handler):
            def emit(self, record):
                sent.append(record.getMessage())

        logger = logging.getLogger("ferro.sql")
        handler = Tap()
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        try:
            rows = await (
                ArticleRead.where(lambda article: article.id > 0)
                .order_by(lambda article: article.id)
                .all()
            )
        finally:
            logger.removeHandler(handler)

    assert len(sent) == 1 and "LEFT JOIN" in sent[0], sent
    assert '"email"' not in sent[0]
    one, two = rows
    assert type(one) is ArticleRead
    assert list(one.__dict__) == ["id", "title", "author"]
    assert type(one.author) is AuthorRead
    assert one.author.__dict__ == {"id": ada.id, "name": "Ada", "role": Role.ADMIN}
    assert type(one.author.role) is Role
    assert one.author.__pydantic_extra__ is None
    assert one.author.__pydantic_fields_set__ == {"id", "name", "role"}
    assert two.author is None
    assert one.model_dump(mode="json") == {
        "id": one.id,
        "title": "one",
        "author": {"id": ada.id, "name": "Ada", "role": "admin"},
    }
    assert two.model_dump() == {"id": two.id, "title": "two", "author": None}
    assert VALIDATOR_RUNS == []
