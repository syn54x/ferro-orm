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
from enum import StrEnum
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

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


def _post_saved_before_a_rule_tightened() -> Model:
    class Post(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = Field(max_length=5)
        views: int = 0

        @model_validator(mode="after")
        def _views_need_a_title(self):
            if self.views and not self.title:
                raise ValueError("a post with views has a title")
            return self

    return Post.model_construct(id=1, title="Longer than five", views=0)


def test_an_unsent_column_breaking_a_tightened_rule_keeps_its_stored_value():
    post = _post_saved_before_a_rule_tightened()

    assert post.patch({"views": 1}) == {"views"}
    assert (post.title, post.views) == ("Longer than five", 1)


def test_a_sent_column_is_held_to_the_tightened_rule():
    post = _post_saved_before_a_rule_tightened()

    with pytest.raises(ValidationError) as refused:
        post.patch({"title": "Still too long", "views": 1})

    assert [error["loc"] for error in refused.value.errors()] == [("title",)]


def test_a_model_validator_reads_the_unsent_column():
    post = _post_saved_before_a_rule_tightened()
    post.__dict__["title"] = ""

    with pytest.raises(ValidationError, match="a post with views has a title"):
        post.patch({"views": 1})


@pytest.mark.parametrize(
    ("field", "what"),
    [
        ("patch", "the method that applies a partial update"),
        ("dtos", "the method that returns the model's DTOs"),
        ("from_dto", "the method that builds an instance from a write DTO"),
    ],
)
def test_a_field_named_as_a_model_method_is_refused_naming_the_rename(field, what):
    with pytest.raises(TypeError) as refusal:
        type(
            "Release",
            (Model,),
            {
                "__module__": __name__,
                "__annotations__": {"id": int | None, field: int},
                "id": Field(default=None, primary_key=True),
                field: 0,
            },
        )

    assert str(refusal.value) == (
        f"Release.{field}: {field} is {what} and cannot be a field. Rename the field."
    )


def _validator_functions(node) -> list:
    if isinstance(node, list):
        return [found for item in node for found in _validator_functions(item)]
    if not isinstance(node, dict):
        return []
    function = node.get("function")
    found = [function["function"]] if isinstance(function, dict) else []
    return found + [
        item for key, value in node.items() for item in _validator_functions(value)
    ]


def test_the_pydantic_core_schema_shape_patch_reads_holds():
    """Fails by name when a pydantic release moves the schema shape `_patch` relies on."""
    from pydantic import field_validator

    from ferro._patch import own_fields

    class Branch(BaseModel):
        twigs: list["Branch"] = []

    class Tree(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = Field(default="", max_length=5)
        branch: Branch | None = None

        @field_validator("title")
        @classmethod
        def _trimmed(cls, title: str) -> str:
            return title.strip()

        @model_validator(mode="after")
        def _whole(self):
            return self

    model, fields = own_fields(Tree.__pydantic_core_schema__, Tree)

    assert model["cls"] is Tree
    assert model["config"]["title"] == "Tree"
    assert list(fields) == list(Tree.model_fields)
    assert fields["title"]["schema"]["type"] == "default"
    validator = Tree.__pydantic_decorators__.field_validators["_trimmed"].func
    assert any(found is validator for found in _validator_functions(fields["title"]))
    with pytest.raises(ValidationError) as refused:
        Tree(id=1).patch({"title": "far too long"})
    assert refused.value.title == "Tree"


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


def test_patch_refuses_a_frozen_field_and_leaves_the_instance_unchanged():
    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        slug: str = Field(frozen=True)
        title: str = ""

    article = Article(id=1, slug="old", title="Old")
    before = _state(article)

    with pytest.raises(TypeError) as refused:
        article.patch({"title": "New", "slug": "new"})

    assert str(refused.value) == (
        "patch() cannot write Article.slug: it is a frozen field, which keeps "
        "the value the instance was built with. Drop 'slug' from the sent fields."
    )
    assert _state(article) == before


def test_patch_refuses_any_column_of_a_frozen_model_and_leaves_it_unchanged():
    class Article(Model):
        model_config = ConfigDict(frozen=True)

        id: int | None = Field(default=None, primary_key=True)
        title: str = ""

    article = Article(id=1, title="Old")
    before = _state(article)

    with pytest.raises(TypeError) as refused:
        article.patch({"title": "New"})

    assert str(refused.value) == (
        "patch() cannot write Article.title: Article is a frozen model, whose "
        "instances never change. Drop frozen=True from Article's model_config "
        "to patch its rows."
    )
    assert _state(article) == before
    assert article.patch({}) == frozenset()


def test_a_frozen_field_on_a_frozen_model_is_refused_as_a_frozen_field():
    class Article(Model):
        model_config = ConfigDict(frozen=True)

        id: int | None = Field(default=None, primary_key=True)
        slug: str = Field(frozen=True)

    article = Article(id=1, slug="old")

    with pytest.raises(TypeError, match="Article.slug: it is a frozen field,"):
        article.patch({"slug": "new"})


def test_a_reverse_relation_is_refused_naming_the_fix():
    m = _declare()
    author = m.Author(id=1, name="Ada")

    with pytest.raises(TypeError) as refused:
        author.patch({"articles": []})

    assert str(refused.value) == (
        "patch() cannot write Author.articles, a relation: patch sends "
        "columns only. Drop 'articles' from the sent fields."
    )


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_patching_an_input_clears_the_generated_column_until_the_save(db_url):
    m = await _seed(db_url)
    async with engines.session():
        article = await m.Article.get(1)
        assert article.spread == 10

        sent = article.patch({"low": 4})
        assert article.__dict__["spread"] is None

        await article.save(only=sent)
        assert article.spread == 6


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_patching_the_key_column_drops_the_cached_relation(db_url):
    m = await _seed(db_url)
    async with engines.session():
        grace = await m.Author.create(name="Grace")
        article = await (
            m.Article.where(lambda article: article.id == 1)
            .include(lambda article: article.author)
            .first()
        )
        assert article.author.name == "Ada"

        article.patch({"author_id": grace.id})

        assert article.author.id == grace.id
        assert article.author.name == "Grace"


class TicketStatus(StrEnum):
    __ferro_retired_labels__ = frozenset({"canceled"})
    OPEN = "open"
    CANCELED = "canceled"


async def _seed_canceled_ticket(db_url: str) -> type[Model]:
    """Ticket 1 holds the retired label "canceled", written before it retired."""

    class Ticket(Model):
        id: int | None = Field(default=None, primary_key=True)
        status: TicketStatus = TicketStatus.OPEN
        note: str = ""

    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Ticket.model_construct(
            id=1, status=TicketStatus.CANCELED, note="a"
        ).save()
    return Ticket


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_an_unsent_column_keeps_its_stored_retired_label(db_url):
    Ticket = await _seed_canceled_ticket(db_url)
    async with engines.session():
        ticket = await Ticket.get(1)

        await ticket.save(only=ticket.patch({"note": "b"}))
    async with engines.session():
        again = await Ticket.get(1)
        assert (again.status, again.note) == (TicketStatus.CANCELED, "b")


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("label", [TicketStatus.CANCELED, "canceled"])
async def test_a_sent_retired_label_is_refused(db_url, label):
    Ticket = await _seed_canceled_ticket(db_url)
    async with engines.session():
        ticket = await Ticket.get(1)
        before = _state(ticket)

        with pytest.raises(ValidationError) as refused:
            ticket.patch({"status": label, "note": "b"})

        assert [error["type"] for error in refused.value.errors()] == [
            "retired_enum_label"
        ]
        assert _state(ticket) == before


def test_a_model_with_a_retired_label_validates_under_any_context():
    class Ticket(Model):
        id: int | None = Field(default=None, primary_key=True)
        status: TicketStatus = TicketStatus.OPEN

    request_state = SimpleNamespace(user="ada")

    ticket = Ticket.model_validate({"id": 1, "status": "open"}, context=request_state)

    assert ticket.status is TicketStatus.OPEN
    with pytest.raises(ValidationError, match="retired"):
        Ticket.model_validate({"id": 2, "status": "canceled"}, context=[1])
