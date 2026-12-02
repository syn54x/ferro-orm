"""`instance.patch(sent)`: a partial update validated as a whole row.

```python
article = await Article.get(1)
sent = article.patch({"summary": None, "low": 5})
await article.save(only=sent)
# UPDATE "article" SET "summary" = $1, "low" = $2 WHERE "id" = $3
```

The sent fields are merged into the stored row and validated through the
model, so a model validator comparing two fields sees both. A refusal leaves
the instance as it was.
"""

import re
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ValidationError, model_validator

import ferro
from ferro import (
    Field,
    Forward,
    Model,
    Relation,
    Reverse,
    clear_registry,
    engines,
    fn,
    reset_engine,
)
from ferro.registry import REGISTRY


@pytest.fixture(autouse=True)
def _empty_registry():
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()
    yield
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()


def _declare() -> SimpleNamespace:
    class Author(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str

        articles: Relation[list["Article"]] = Reverse("author_id")

    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = Field(min_length=1)
        summary: str | None = None
        low: int = 0
        high: int = 10
        author_id: int = Field(foreign_key=Author)
        spread: int = Field(
            generated=lambda article: fn.abs(article.high - article.low)
        )

        author: Relation[Author] = Forward("author_id")

        @model_validator(mode="after")
        def _low_within_high(self):
            if self.low > self.high:
                raise ValueError("low must not exceed high")
            return self

    return SimpleNamespace(Author=Author, Article=Article)


async def _seed(db_url: str) -> SimpleNamespace:
    """Ada (author 1) and her article 1: summary "s", low 0, high 10."""
    m = _declare()
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        ada = await m.Author.create(name="Ada")
        await m.Article.create(title="Notes", summary="s", author_id=ada.id)
    return m


def _state(instance: Model) -> tuple[dict, set[str]]:
    return dict(instance.__dict__), set(instance.model_fields_set)


def _unsaved(m: SimpleNamespace) -> Model:
    return m.Article(id=1, title="Notes", summary="s", author_id=1)


def _set_columns(sql: str) -> list[str]:
    set_clause = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
    return re.findall(r'"(\w+)" = ', set_clause)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_patch_then_save_only_updates_just_the_sent_columns(
    db_url, statement_records
):
    m = await _seed(db_url)
    async with engines.session():
        article = await m.Article.get(1)
        statement_records.clear()

        sent = article.patch({"summary": None, "low": 5})
        await article.save(only=sent)

        assert sent == {"summary", "low"}
        writes = [r.sql for r in statement_records if not r.sql.startswith("SELECT")]
        assert len(writes) == 1
        assert writes[0].startswith('UPDATE "article"')
        assert _set_columns(writes[0]) == ["summary", "low"]
    async with engines.session():
        fresh = await m.Article.get(1)
        assert (fresh.summary, fresh.low, fresh.title) == (None, 5, "Notes")


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_patch_title_then_save_names_only_title(db_url, statement_records):
    m = await _seed(db_url)
    async with engines.session():
        article = await m.Article.get(1)
        statement_records.clear()

        sent = article.patch({"title": "New"})
        await article.save(only=sent)

        assert sent == frozenset({"title"})
        assert article.title == "New"
        (update,) = [r.sql for r in statement_records if r.sql.startswith("UPDATE")]
        assert _set_columns(update) == ["title"]
        assert not [r for r in statement_records if r.sql.startswith("INSERT")]


def test_patch_with_a_pydantic_object_sends_only_its_set_fields():
    m = _declare()

    class ArticleChanges(BaseModel):
        title: str | None = None
        summary: str | None = None

    article = _unsaved(m)

    sent = article.patch(ArticleChanges(title="New"))

    assert sent == {"title"}
    assert (article.title, article.summary) == ("New", "s")


def test_a_two_field_model_validator_sees_the_whole_row():
    m = _declare()
    article = _unsaved(m)
    before = _state(article)

    with pytest.raises(ValidationError, match="low must not exceed high"):
        article.patch({"low": 11})
    assert _state(article) == before

    assert article.patch({"low": 9}) == {"low"}
    assert article.low == 9
    assert "low" in article.model_fields_set


def test_an_empty_patch_changes_nothing():
    m = _declare()
    article = _unsaved(m)
    before = _state(article)

    assert article.patch({}) == frozenset()
    assert _state(article) == before


def test_a_field_validator_refusal_leaves_the_instance_unchanged():
    m = _declare()
    article = _unsaved(m)
    before = _state(article)

    with pytest.raises(ValidationError):
        article.patch({"summary": "kept?", "title": ""})

    assert _state(article) == before


@pytest.mark.parametrize(
    ("name", "message"),
    [
        (
            "author",
            "patch() cannot write Article.author, a relation. Send its "
            "foreign-key column, author_id, instead.",
        ),
        (
            "id",
            "patch() cannot write Article.id, the primary key: patch never "
            "changes a row's key. Drop 'id' from the sent fields.",
        ),
        (
            "spread",
            "patch() cannot write Article.spread: it is a generated column the "
            "database computes from high, low. Send those columns instead.",
        ),
        (
            "subtitle",
            "patch() cannot write Article.subtitle: the model has no such "
            "column. Drop 'subtitle' from the sent fields.",
        ),
    ],
)
def test_patch_refuses_what_an_update_may_not_change(name, message):
    m = _declare()
    article = _unsaved(m)
    before = _state(article)

    with pytest.raises(TypeError) as refused:
        article.patch({"title": "New", name: 1})

    assert str(refused.value) == message
    assert _state(article) == before


def test_a_reverse_relation_is_refused_naming_the_column_to_set():
    m = _declare()
    author = m.Author(id=1, name="Ada")

    with pytest.raises(TypeError) as refused:
        author.patch({"articles": []})

    assert str(refused.value) == (
        "patch() cannot write Author.articles, a relation: patch sends "
        "columns only. Drop 'articles' from the sent fields."
    )
