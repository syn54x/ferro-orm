"""`instance.pk`, the primary-key accessor, and `Model[K]`, the stated key type (#906)."""

from datetime import UTC, datetime
from typing import Annotated

import pytest
from pydantic import BaseModel

import ferro
from ferro import Field, Model


def _models():
    class Account(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Article(Model[str]):
        slug: str | None = Field(default=None, primary_key=True)
        title: str = ""

    return Account, Article


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_pk_is_the_key_columns_value_after_create_save_and_get(db_url):
    Account, Article = _models()
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        ada = await Account.create(name="ada")
        article = Article(slug="s")
        await article.save()
        assert ada.id is not None
        assert ada.pk == ada.id
        assert article.pk == "s"
    async with ferro.engines.session():
        assert (await Account.get(ada.id)).pk == ada.id
        assert (await Article.get("s")).pk == "s"


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_pk_is_the_rows_id_through_a_named_connection(db_url):
    Account, _ = _models()
    await ferro.connect(db_url, name="app", default=True, auto_migrate=True)
    await ferro.connect(db_url, name="archive")

    ada = await Account.using("archive").create(name="ada")

    rows = await Account.using("archive").all()
    assert [row.id for row in rows] == [ada.pk]


def test_pk_on_an_unsaved_instance_names_the_key_and_the_save():
    _, Article = _models()
    with pytest.raises(RuntimeError) as refusal:
        Article(title="t").pk
    assert str(refusal.value) == (
        "Article.pk has no value: slug is None until the row is saved. "
        "Call `await article.save()` first."
    )


def test_pk_names_the_instance_after_the_model_in_snake_case():
    class LineItem(Model):
        id: int | None = Field(default=None, primary_key=True)

    with pytest.raises(RuntimeError, match=r"Call `await line_item\.save\(\)` first\."):
        LineItem().pk


def test_pk_on_a_model_with_no_key_says_to_declare_one():
    class Tag(Model):
        label: str

    with pytest.raises(RuntimeError) as refusal:
        Tag(label="x").pk
    assert str(refusal.value) == (
        "Model Tag does not define a primary key. "
        "Declare one with Field(primary_key=True)."
    )


def test_a_stated_type_that_is_not_the_keys_is_refused_naming_the_type_to_write():
    from ferro.registry import REGISTRY

    before = set(REGISTRY.models())
    with pytest.raises(TypeError) as refusal:

        class Article(Model[int]):
            slug: str | None = Field(default=None, primary_key=True)

    assert str(refusal.value) == (
        "Article states Model[int], but its primary key slug is declared str. "
        "Write Model[str]."
    )
    assert set(REGISTRY.models()) == before


def test_a_field_named_pk_is_refused():
    with pytest.raises(TypeError) as refusal:

        class Article(Model):
            id: int | None = Field(default=None, primary_key=True)
            pk: int = 0

    assert str(refusal.value) == (
        "Article.pk: pk is the primary-key accessor and cannot be a field. "
        "Rename the field."
    )


def test_a_mixins_field_named_pk_is_refused():
    class Keyed(BaseModel):
        pk: int = 0

    with pytest.raises(TypeError, match=r"^Article\.pk: pk is the primary-key"):

        class Article(Keyed, Model):
            id: int | None = Field(default=None, primary_key=True)


def test_stating_the_key_type_creates_no_class_and_pk_is_no_field():
    declared = set(Model.__subclasses__())
    _, Article = _models()

    class Sub(Article):
        extra: str = ""

    assert Article.__mro__[:2] == (Article, Model)
    assert Sub.__mro__[:3] == (Sub, Article, Model)
    assert Sub(slug="x").pk == "x"
    created = set(Model.__subclasses__()) - declared
    assert {cls.__name__ for cls in created} == {"Account", "Article"}

    article = Article(slug="s", title="t")
    assert list(Article.model_fields) == ["slug", "title"]
    assert article.model_dump() == {"slug": "s", "title": "t"}
    assert "pk" not in Article.__ferro_fields__
    assert "pk" not in Article.__ferro_columns__
    with pytest.raises(Exception, match="pk"):
        Article(slug="s", pk="s")


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_a_stated_model_takes_a_pydantic_mixin_before_it(db_url):
    class Stamped(BaseModel):
        created_at: datetime

    class Entry(Stamped, Model[str]):
        slug: str | None = Field(default=None, primary_key=True)

    assert Entry.__mro__[:3] == (Entry, Stamped, Model)
    created_at = datetime(2026, 12, 1, tzinfo=UTC)
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await Entry(slug="s", created_at=created_at).save()
    async with ferro.engines.session():
        fetched = await Entry.get("s")
        assert fetched.created_at == created_at
        assert fetched.pk == "s"


def test_the_key_is_stated_over_both_declaration_styles():
    class Assigned(Model[str]):
        slug: str | None = Field(default=None, primary_key=True)

    class Annotated_(Model[str]):
        slug: Annotated[str | None, Field(default=None, primary_key=True)]

    assert Assigned(slug="a").pk == "a"
    assert Annotated_(slug="b").pk == "b"
