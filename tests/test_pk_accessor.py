"""`instance.pk`, the primary-key accessor, and `Model[K]`, the stated key type (#906)."""

import inspect
import typing
import uuid
import warnings
from datetime import UTC, datetime
from typing import Annotated

import pytest
from pydantic import BaseModel, StringConstraints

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
        'Rename the field and declare renamed_from="pk" on it, so your next '
        "migration renames the column and keeps its data."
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


def test_a_stated_model_with_no_key_is_refused():
    from ferro.registry import REGISTRY

    before = set(REGISTRY.models())
    with pytest.raises(TypeError) as refusal:

        class Tag(Model[str]):
            label: str

    assert str(refusal.value) == (
        "Tag states Model[str], but declares no primary key. "
        "Declare one with Field(primary_key=True), or write Model."
    )
    assert set(REGISTRY.models()) == before


def test_an_inherited_statement_is_checked_against_a_redeclared_key():
    _, Article = _models()
    with pytest.raises(TypeError) as refusal:

        class Sub(Article):
            slug: int | None = Field(default=None, primary_key=True)

    assert str(refusal.value) == (
        "Sub states Model[str], but its primary key slug is declared int. "
        "Write Model[int]."
    )


def test_the_stated_type_is_compared_with_the_key_under_its_annotated_metadata():
    class Article(Model[str]):
        slug: Annotated[str, StringConstraints(max_length=8)] | None = Field(
            default=None, primary_key=True
        )

    assert Article(slug="s").pk == "s"

    with pytest.raises(TypeError) as refusal:

        class Entry(Model[int]):
            slug: Annotated[str, StringConstraints(max_length=8)] | None = Field(
                default=None, primary_key=True
            )

    assert str(refusal.value) == (
        "Entry states Model[int], but its primary key slug is declared str. "
        "Write Model[str]."
    )


def test_the_type_to_write_is_printed_by_its_real_name():
    with pytest.raises(TypeError, match=r"is declared UUID\. Write Model\[UUID\]\.$"):

        class Token(Model[tuple[int, str]]):
            id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)

    with pytest.raises(TypeError, match=r"^Token states Model\[tuple\[int, str\]\],"):

        class Token(Model[tuple[int, str]]):  # noqa: F811
            id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)


@pytest.mark.usefixtures("clean_registry")
def test_a_recorded_snapshot_with_a_column_named_pk_still_builds():
    from ferro.migrations import historical
    from tests.test_historical_models import col, model, snapshot
    from tests.test_historical_models import pk as key_column

    recorded = snapshot(model("ledger", key_column(), col("pk", "integer")))

    models = historical.build(recorded, recorded, rev="0002_pk")

    assert sorted(models.Ledger.model_fields) == ["id", "pk"]
    assert models.Ledger(id=1, pk=7).pk == 7


def test_an_unstated_key_beside_a_non_key_field_named_id_is_refused():
    with pytest.raises(TypeError) as refusal:

        class Legacy(Model):
            code: str | None = Field(default=None, primary_key=True)
            id: int | None = None

    assert str(refusal.value) == (
        "Legacy.id: a type checker reads pk from a field named id, but the "
        "primary key is code. State the key type: class Legacy(Model[str])."
    )

    class Stated(Model[str]):
        code: str | None = Field(default=None, primary_key=True)
        id: int | None = None

    assert Stated(code="c", id=3).pk == "c"


@pytest.mark.usefixtures("clean_registry")
def test_a_recorded_snapshot_keyed_beside_a_column_named_id_still_builds():
    from ferro.migrations import historical
    from tests.test_historical_models import col, model, snapshot
    from tests.test_historical_models import pk as key_column

    recorded = snapshot(model("legacy", key_column("code"), col("id", "integer")))

    models = historical.build(recorded, recorded, rev="0002_legacy")

    assert models.Legacy(code=1, id=7).pk == 1


def test_a_key_type_stated_as_a_string_is_refused():
    with pytest.raises(TypeError) as refusal:

        class Article(Model["str"]):
            slug: str | None = Field(default=None, primary_key=True)

    assert str(refusal.value) == (
        'Article states Model["str"], a string. Write the type itself, Model[str].'
    )


def test_model_of_a_key_type_is_a_generic_alias_of_model():
    _, Article = _models()
    alias = Model[str]

    assert repr(alias) == "Model[str]"
    assert typing.get_origin(alias) is Model
    assert typing.get_args(alias) == (str,)
    assert (alias.__origin__, alias.__args__) == (Model, (str,))

    class Stated(BaseModel):
        owner: Model[str]

    class Bare(BaseModel):
        owner: Model

    article = Article(slug="s")
    assert Stated(owner=article).owner is article
    assert Bare(owner=article).owner is article
    for holder in (Stated, Bare):
        with pytest.raises(ValueError):
            holder(owner="s")
    assert typing.get_type_hints(Stated) == {"owner": Model[str]}
    assert not issubclass(Stated, Model)


def test_a_pk_with_no_value_reads_as_a_missing_attribute():
    _, Article = _models()
    unsaved = Article(title="t")

    assert not hasattr(unsaved, "pk")
    assert getattr(unsaved, "pk", None) is None
    with warnings.catch_warnings():
        # Pydantic's own deprecated attributes warn when they are read.
        warnings.simplefilter("ignore")
        assert "title" in dict(inspect.getmembers(unsaved))
    with pytest.raises(AttributeError) as refusal:
        unsaved.pk
    assert isinstance(refusal.value, RuntimeError)
    assert str(refusal.value) == (
        "Article.pk has no value: slug is None until the row is saved. "
        "Call `await article.save()` first."
    )

    class Tag(Model):
        label: str

    assert not hasattr(Tag(label="x"), "pk")
    with pytest.raises(
        AttributeError, match="^Model Tag does not define a primary key"
    ):
        Tag(label="x").pk
