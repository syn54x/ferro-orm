"""`instance.patch(sent)`: a partial update, each sent field validated once and the model's rules once.

```python
article = await Article.get(1)
sent = article.patch({"summary": None, "low": 5})
await article.save(only=sent)
# UPDATE "article" SET "summary" = $1, "low" = $2 WHERE "id" = $3
```

Each sent field is validated as an assignment, then the model's
`@model_validator`s run on the row the sent fields make with the stored
ones, so a model validator comparing two fields sees both. An unsent column
is never validated. A refusal leaves the instance as it was.
"""

import re
from enum import StrEnum
from types import SimpleNamespace
from typing import Annotated, Any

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


def test_a_row_breaking_a_tightened_rule_is_patchable_when_the_patch_leaves_that_column():
    post = _post_saved_before_a_rule_tightened()

    assert post.patch({"views": 1}) == {"views"}

    assert (post.title, post.views) == ("Longer than five", 1)


def test_a_row_breaking_a_tightened_rule_is_repaired_in_the_same_patch():
    post = _post_saved_before_a_rule_tightened()

    assert post.patch({"views": 1, "title": "Short"}) == {"views", "title"}
    assert (post.title, post.views) == ("Short", 1)


def test_a_sent_column_is_held_to_the_tightened_rule():
    post = _post_saved_before_a_rule_tightened()

    with pytest.raises(ValidationError) as refused:
        post.patch({"title": "Still too long", "views": 1})

    assert [error["loc"] for error in refused.value.errors()] == [("title",)]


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
            "patch() cannot write Article.id: it is the primary key, which patch "
            "never changes. Drop 'id' from the sent fields.",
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


def _trip(rule: str) -> type[Model]:
    """A trip whose `ends` must follow `starts`, checked by a field or a model validator."""
    from pydantic import ValidationInfo, field_validator

    if rule == "field":

        class Trip(Model):
            id: int | None = Field(default=None, primary_key=True)
            starts: int = 0
            ends: int = 0

            @field_validator("ends")
            @classmethod
            def ends_after_starts(cls, ends: int, info: ValidationInfo) -> int:
                if ends <= info.data["starts"]:
                    raise ValueError("ends must be after starts")
                return ends

        return Trip

    class Trip(Model):
        id: int | None = Field(default=None, primary_key=True)
        starts: int = 0
        ends: int = 0

        @model_validator(mode="after")
        def ends_after_starts(self):
            if self.ends <= self.starts:
                raise ValueError("ends must be after starts")
            return self

    return Trip


def test_a_cross_field_rule_on_an_unsent_column_runs_only_as_a_model_validator():
    by_field, by_model = _trip("field")(id=1, starts=3, ends=10), None

    assert by_field.patch({"starts": 50}) == {"starts"}
    assert (by_field.starts, by_field.ends) == (50, 10)

    clear_registry()
    REGISTRY.reset_for_test()
    by_model = _trip("model")(id=1, starts=3, ends=10)
    with pytest.raises(ValidationError, match="ends must be after starts"):
        by_model.patch({"starts": 50})
    assert by_model.starts == 3


def test_a_wrap_model_validator_gets_the_row_as_a_dict_and_a_before_ones_unsent_edit_is_kept():
    from pydantic import model_validator as rule

    seen = {}

    class Trip(Model):
        id: int | None = Field(default=None, primary_key=True)
        starts: int = 0
        ends: int = 0
        name: str = ""

        @rule(mode="before")
        @classmethod
        def first(cls, data):
            seen["before"] = dict(data)
            return {**data, "name": "edited"}

        # Declared last, so it runs first, around the rest.
        @rule(mode="wrap")
        @classmethod
        def around(cls, data, handler):
            seen["wrap"] = dict(data)
            return handler(data)

    trip = Trip.model_construct(id=1, starts=3, ends=10, name="n")  # as a fetched row
    seen.clear()

    assert trip.patch({"starts": "5"}) == {"starts", "name"}

    # Pydantic's own assignment hands a wrap validator the old instance; a
    # patch hands it the row as a dict, as the constructor does.
    assert isinstance(seen["wrap"], dict) and seen["wrap"]["starts"] == "5"
    # Stored values for unsent columns, the raw value for the sent one.
    assert seen["before"] == {"id": 1, "starts": "5", "ends": 10, "name": "n"}
    # The before validator's new name is part of what the patch changed.
    assert (trip.starts, trip.name) == (5, "edited")


class Grade(StrEnum):
    __ferro_retired_labels__ = frozenset({"retired"})
    OPEN = "open"
    RETIRED = "retired"


def test_two_refused_fields_keep_each_custom_errors_type_message_and_context():
    from pydantic import field_validator
    from pydantic_core import PydanticCustomError

    class Seat(Model):
        id: int | None = Field(default=None, primary_key=True)
        grade: Grade = Grade.OPEN
        row: int = 1

        @field_validator("row")
        @classmethod
        def row_exists(cls, row: int) -> int:
            if row > 30:
                raise PydanticCustomError(
                    "no_such_row", "row {row} is past the last row", {"row": row}
                )
            return row

    seat = Seat(id=1)
    alone = {}
    for sent in ({"grade": "retired"}, {"row": 31}):
        with pytest.raises(ValidationError) as refused:
            seat.patch(sent)
        (alone[next(iter(sent))],) = refused.value.errors(include_url=False)

    with pytest.raises(ValidationError) as refused:
        seat.patch({"grade": "retired", "row": 31})

    errors = refused.value.errors(include_url=False)
    assert errors == [alone["grade"], alone["row"]]
    assert errors[1]["type"] == "no_such_row"
    assert errors[1]["msg"] == "row 31 is past the last row"
    assert errors[1]["ctx"] == {"row": 31}
    assert (seat.grade, seat.row) == (Grade.OPEN, 1)


def test_a_model_validator_sees_a_generated_column_the_patch_makes_stale_as_none():
    seen = []

    class Box(Model):
        id: int | None = Field(default=None, primary_key=True)
        low: int = 0
        high: int = 10
        title: str = ""
        spread: int | None = Field(
            default=None, generated=lambda box: fn.abs(box.high - box.low)
        )

        @model_validator(mode="after")
        def _sees(self):
            seen.append(self.spread)
            return self

    box = Box.model_construct(id=1, low=0, high=10, title="", spread=10)
    seen.clear()

    box.patch({"title": "t"})
    box.patch({"low": 4})

    assert seen == [10, None]
    assert box.__dict__["spread"] is None


def test_validation_alias_strict_mode_and_extra_fields_hold_in_a_patch():
    class Loose(Model):
        model_config = ConfigDict(extra="allow")

        id: int | None = Field(default=None, primary_key=True)
        code: int = Field(default=0, validation_alias="Code")

    class Strict(Model):
        model_config = ConfigDict(strict=True)

        id: int | None = Field(default=None, primary_key=True)
        count: int = 0

    loose = Loose(id=1, Code=1, colour="red")
    assert loose.patch({"code": "7"}) == {"code"}
    assert (loose.code, loose.model_extra) == (7, {"colour": "red"})

    strict = Strict(id=1)
    with pytest.raises(ValidationError, match="valid integer"):
        strict.patch({"count": "7"})
    assert strict.patch({"count": 7}) == {"count"} and strict.count == 7


def test_a_core_schema_patch_cannot_read_is_refused_naming_the_node_it_found():
    from pydantic_core import core_schema

    class Wrapped(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""

        @classmethod
        def __get_pydantic_core_schema__(cls, source, handler):
            return core_schema.chain_schema([handler(source)])

    wrapped = Wrapped(id=1, title="old")

    with pytest.raises(TypeError) as refused:
        wrapped.patch({"title": "new"})

    assert "patch() cannot read Wrapped's pydantic schema" in str(refused.value)
    assert "found 'chain'" in str(refused.value)
    assert wrapped.title == "old"


def test_an_after_model_validator_sees_the_stored_extras_in_a_patch():
    seen = []

    class Loose(Model):
        model_config = ConfigDict(extra="allow")

        id: int | None = Field(default=None, primary_key=True)
        title: str = ""

        @model_validator(mode="after")
        def _extras(self):
            seen.append(dict(self.model_extra))
            return self

    loose = Loose(id=1, title="t", colour="red")
    seen.clear()

    assert loose.patch({"title": "u"}) == {"title"}
    assert seen == [{"colour": "red"}]
    assert loose.model_extra == {"colour": "red"}


def test_a_patched_model_class_is_collected_once_nothing_holds_it():
    import gc
    import weakref

    def declare_and_patch():
        class Brief(Model):
            id: int | None = Field(default=None, primary_key=True)
            title: str = ""

        Brief(id=1).patch({"title": "t"})
        return weakref.ref(Brief)

    held = declare_and_patch()
    clear_registry()
    REGISTRY.reset_for_test()
    gc.collect()

    assert held() is None


# -- the ticket's Item: what a patch takes, and what a refusal reports ------------


def _item(rule: str = "after", counted: list | None = None) -> type[Model]:
    """An item whose `ends` must not be before `starts`, checked by `rule`."""
    from pydantic import ValidationInfo, field_validator
    from pydantic_core import PydanticCustomError

    class Owner(Model):
        id: int | None = Field(default=None, primary_key=True)

    class Item(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = Field(min_length=3)
        summary: str | None = None
        starts: int = 0
        ends: int = 10
        is_admin: bool = False
        owner_id: int | None = Field(default=None, foreign_key=Owner)

        if rule == "after":

            @model_validator(mode="after")
            def ordered(self):
                if counted is not None:
                    counted.append("rule")
                if self.ends < self.starts:
                    raise ValueError("ends must not be before starts")
                return self

        elif rule == "before":

            @model_validator(mode="before")
            @classmethod
            def ordered(cls, data):
                if data.get("ends", 10) < data.get("starts", 0):
                    raise ValueError("ends must not be before starts")
                return data

        elif rule == "wrap":

            @model_validator(mode="wrap")
            @classmethod
            def ordered(cls, data, handler):
                if data.get("ends", 10) < data.get("starts", 0):
                    raise ValueError("ends must not be before starts")
                return handler(data)

        elif rule == "custom":

            @model_validator(mode="after")
            def ordered(self):
                if self.ends < self.starts:
                    raise PydanticCustomError(
                        "order", "ends {ends} is before starts", {"ends": self.ends}
                    )
                return self

        elif rule == "field":

            @field_validator("ends")
            @classmethod
            def ordered(cls, ends: int, info: ValidationInfo) -> int:
                if ends < info.data["starts"]:
                    raise ValueError("ends must not be before starts")
                return ends

    return Item


def _stored_item(Item: type[Model]) -> Model:
    """Item 1 as a fetched row holds it: title "hello", starts 1, an admin's."""
    return Item.model_construct(
        id=1, title="hello", summary="s", starts=1, ends=10, is_admin=True, owner_id=7
    )


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_patch_sends_only_the_sent_columns_and_a_none_clears_a_nullable_one(
    db_url, statement_records
):
    Item = _item()
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Item.create(title="hello", summary="s", starts=1, is_admin=True)
        row = await Item.get(1)
        statement_records.clear()

        sent = row.patch({"ends": 20, "summary": None})
        await row.save(only=sent)

        assert sent == frozenset({"ends", "summary"})
        (update,) = [r.sql for r in statement_records if r.sql.startswith("UPDATE")]
        assert _set_columns(update) == ["summary", "ends"]
    async with engines.session():
        fresh = await Item.get(1)
        assert (fresh.ends, fresh.summary, fresh.title) == (20, None, "hello")
        stored_null = Item.where(lambda item: item.summary == None)  # noqa: E711
        assert await stored_null.count() == 1


def test_a_none_for_a_non_nullable_column_is_refused_at_that_field():
    row = _stored_item(_item())
    before = _state(row)

    with pytest.raises(ValidationError) as refused:
        row.patch({"title": None})

    assert [error["loc"] for error in refused.value.errors()] == [("title",)]
    assert _state(row) == before


def test_a_row_saved_before_min_length_is_patchable_when_the_patch_leaves_it_alone():
    Item = _item()
    row = Item.model_construct(id=1, title="hi", starts=1, ends=10)

    assert row.patch({"ends": 20}) == {"ends"}
    assert (row.title, row.ends) == ("hi", 20)

    with pytest.raises(ValidationError) as refused:
        row.patch({"title": "no"})
    assert [error["loc"] for error in refused.value.errors()] == [("title",)]
    assert row.title == "hi"


def test_an_empty_patch_runs_no_validator():
    counted: list = []
    row = _stored_item(_item(counted=counted))
    before = _state(row)

    assert row.patch({}) == frozenset()

    assert counted == []
    assert _state(row) == before


@pytest.mark.parametrize(
    ("rule", "kind", "loc", "sent_input"),
    [
        ("after", "value_error", (), {"ends": -1}),
        ("before", "value_error", (), {"ends": -1}),
        ("wrap", "value_error", (), {"ends": -1}),
        ("custom", "order", (), {"ends": -1}),
        ("field", "value_error", ("ends",), -1),
    ],
)
def test_a_refused_rule_reports_only_what_was_sent(rule, kind, loc, sent_input):
    row = _stored_item(_item(rule))
    before = _state(row)

    with pytest.raises(ValidationError) as refused:
        row.patch({"ends": -1})

    (error,) = refused.value.errors(include_url=False)
    assert (error["type"], error["loc"], error["input"]) == (kind, loc, sent_input)
    if rule == "custom":
        assert error["msg"] == "ends -1 is before starts"
        assert error["ctx"] == {"ends": -1}
    else:
        assert error["msg"] == "Value error, ends must not be before starts"
    dumped = refused.value.json(include_url=False)
    for unsent in ("title", "hello", "is_admin", "owner_id", "summary"):
        assert unsent not in dumped, unsent
    assert _state(row) == before


def test_two_refused_sent_fields_each_keep_their_own_input():
    from pydantic import field_validator
    from pydantic_core import PydanticCustomError

    class Seat(Model):
        id: int | None = Field(default=None, primary_key=True)
        label: str = Field(default="a", max_length=3)
        row: int = 1
        secret: str = "kept"

        @field_validator("row")
        @classmethod
        def row_exists(cls, row: int) -> int:
            if row > 30:
                raise PydanticCustomError(
                    "no_such_row", "row {row} is past the last row", {"row": row}
                )
            return row

    seat = Seat(id=1)
    before = _state(seat)

    with pytest.raises(ValidationError) as refused:
        seat.patch({"label": "far too long", "row": 31})

    label, row = refused.value.errors(include_url=False)
    assert (label["loc"], label["type"], label["input"]) == (
        ("label",),
        "string_too_long",
        "far too long",
    )
    assert label["ctx"] == {"max_length": 3}
    assert (row["loc"], row["type"], row["input"]) == (("row",), "no_such_row", 31)
    assert (row["msg"], row["ctx"]) == ("row 31 is past the last row", {"row": 31})
    assert "kept" not in refused.value.json()
    assert _state(seat) == before


class ItemUpdate(BaseModel):
    ends: int | None = None


@pytest.mark.parametrize(
    ("sent", "message"),
    [
        (
            ItemUpdate(ends=2),
            "patch() takes a mapping of field names to new values, and got "
            "ItemUpdate, a Pydantic object, which Ferro does not read back as "
            "input. Pass the fields to change as a dict, such as the JSON object "
            "the client sent.",
        ),
        (
            [("ends", 2)],
            "patch() takes a mapping of field names to new values, and got list. "
            "Pass the fields to change as a dict, such as the JSON object the "
            "client sent.",
        ),
    ],
    ids=["pydantic-object", "list"],
)
def test_patch_refuses_what_is_not_a_mapping_naming_the_fix(sent, message):
    row = _stored_item(_item())
    before = _state(row)

    with pytest.raises(TypeError) as refused:
        row.patch(sent)

    assert str(refused.value) == message
    assert _state(row) == before


def test_a_retired_column_is_refused_naming_the_fix():
    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        legacy: str | None = Field(default=None, retired=True)

    article = Article(id=1, title="Old")
    before = _state(article)

    with pytest.raises(TypeError) as refused:
        article.patch({"title": "New", "legacy": "x"})

    assert str(refused.value) == (
        "patch() cannot write Article.legacy: it is retired in this release. "
        "Drop 'legacy' from the sent fields."
    )
    assert _state(article) == before


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_an_unloaded_instance_refuses_a_patch(db_url):
    m = await _seed(db_url)
    async with engines.session():
        article = await m.Article.get(1)

        with pytest.raises(ferro.InstanceNotLoaded):
            article.author.patch({"name": "Grace"})


def test_a_relation_named_patch_is_told_to_rename_the_relation():
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)

    with pytest.raises(TypeError) as refusal:

        class Player(Model):
            id: int | None = Field(default=None, primary_key=True)
            team_id: int = Field(foreign_key=Team)

            patch: Relation[Team] = Forward("team_id")

    assert str(refusal.value) == (
        "Player.patch: patch is the method that applies a partial update and "
        "cannot be a field. Rename the relation."
    )


def test_a_field_named_patch_is_refused_naming_the_rename():
    with pytest.raises(TypeError) as refusal:

        class Release(Model):
            id: int | None = Field(default=None, primary_key=True)
            patch: int = 0

    assert str(refusal.value) == (
        "Release.patch: patch is the method that applies a partial update and "
        "cannot be a field. "
        'Rename the field and declare renamed_from="patch" on it, so your next '
        "migration renames the column and keeps its data."
    )


@pytest.mark.usefixtures("clean_registry")
def test_a_recorded_snapshot_with_a_column_named_patch_still_builds(recwarn):
    from ferro.migrations import historical
    from tests.test_historical_models import col, model, snapshot
    from tests.test_historical_models import pk as key_column

    recorded = snapshot(model("ledger", key_column(), col("patch", "integer")))

    models = historical.build(recorded, recorded, rev="0002_patch")

    assert sorted(models.Ledger.model_fields) == ["id", "patch"]
    assert models.Ledger(id=1, patch=7).patch == 7
    assert not [w for w in recwarn if "patch" in str(w.message)]


# -- a model validator that changes a column the patch did not send ------------


def _page(mode: str) -> type[Model]:
    """A page whose slug a `mode` model validator derives from its title."""

    class Page(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str
        slug: str = Field(default="", max_length=12)
        views: int = 0

        if mode == "after":

            @model_validator(mode="after")
            def derive_slug(self):
                self.slug = self.title.lower().replace(" ", "-")
                return self

        else:

            @model_validator(mode="before")
            @classmethod
            def derive_slug(cls, data):
                return {**data, "slug": data["title"].lower().replace(" ", "-")}

    return Page


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("mode", ["after", "before"])
async def test_a_column_a_model_validator_changes_is_returned_and_saved(
    db_url, statement_records, mode
):
    Page = _page(mode)
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Page.create(title="Old Title")
    async with engines.session():
        page = await Page.get(1)
        statement_records.clear()

        sent = page.patch({"title": "New Title"})
        await page.save(only=sent)

        assert sent == {"title", "slug"}
        assert "slug" in page.model_fields_set
        (update,) = [r.sql for r in statement_records if r.sql.startswith("UPDATE")]
        assert _set_columns(update) == ["title", "slug"]
    async with engines.session():
        assert (await Page.get(1)).slug == "new-title"


@pytest.mark.parametrize("mode", ["after", "before"])
def test_a_column_a_model_validator_sets_to_its_stored_value_is_not_changed(mode):
    Page = _page(mode)
    page = Page.model_construct(id=1, title="Old Title", slug="old-title", views=0)

    assert page.patch({"views": 3}) == {"views"}
    assert page.model_fields_set == {"id", "title", "slug", "views"}


def test_a_column_a_model_validator_changes_in_place_is_returned_and_the_stored_value_kept():
    class Note(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        tags: list[str] = Field(default_factory=list)

        @model_validator(mode="after")
        def tag_edit(self):
            if self.title != "draft" and "edited" not in self.tags:
                self.tags.append("edited")
            return self

    stored_tags: list[str] = []
    note = Note.model_construct(id=1, title="draft", tags=stored_tags)

    assert note.patch({"title": "final"}) == {"title", "tags"}
    assert note.tags == ["edited"]
    assert stored_tags == []


def test_a_new_value_a_before_model_validator_gives_an_unsent_column_is_validated():
    Page = _page("before")
    page = Page.model_construct(id=1, title="Old Title", slug="old-title", views=0)
    before = _state(page)

    with pytest.raises(ValidationError) as refused:
        page.patch({"title": "A Much Longer Title"})

    (error,) = refused.value.errors(include_url=False)
    assert (error["loc"], error["type"]) == (("slug",), "string_too_long")
    assert error["input"] == {"title": "A Much Longer Title"}
    assert _state(page) == before


def _meddler(target: str, mode: str, *, twice: bool = False) -> type[Model]:
    """A ledger whose `mode` model validator gives `target` a new value."""
    new = {"id": 99, "code": "b", "spread": 99}[target]

    class Ledger(Model):
        id: int | None = Field(default=None, primary_key=True)
        code: str = Field(default="a", frozen=True)
        low: int = 0
        high: int = 10
        note: str = ""
        spread: int | None = Field(
            default=None, generated=lambda ledger: fn.abs(ledger.high - ledger.low)
        )

        if mode == "after":

            @model_validator(mode="after")
            def meddle(self):
                self.__dict__[target] = new
                return self

        else:

            @model_validator(mode="before")
            @classmethod
            def meddle(cls, data):
                return {**data, target: new}

        if twice:

            @model_validator(mode="after")
            def tidy(self):
                return self

    return Ledger


@pytest.mark.parametrize(
    ("target", "mode", "twice", "message"),
    [
        (
            "id",
            "after",
            False,
            "patch() cannot keep Ledger.id, which the model validator "
            "Ledger.meddle changed: it is the primary key, which patch never "
            "changes. Change Ledger.meddle to leave id as it is.",
        ),
        (
            "id",
            "before",
            False,
            "patch() cannot keep Ledger.id, which the model validator "
            "Ledger.meddle changed: it is the primary key, which patch never "
            "changes. Change Ledger.meddle to leave id as it is.",
        ),
        (
            "spread",
            "after",
            False,
            "patch() cannot keep Ledger.spread, which the model validator "
            "Ledger.meddle changed: it is a generated column the database "
            "computes from high, low. Change Ledger.meddle to leave spread as it "
            "is.",
        ),
        (
            "code",
            "before",
            False,
            "patch() cannot keep Ledger.code, which the model validator "
            "Ledger.meddle changed: it is a frozen field, which keeps the value "
            "the instance was built with. Change Ledger.meddle to leave code as "
            "it is.",
        ),
        (
            "code",
            "after",
            True,
            "patch() cannot keep Ledger.code, which one of the model validators "
            "Ledger.meddle, Ledger.tidy changed: it is a frozen field, which "
            "keeps the value the instance was built with. Change that validator "
            "to leave code as it is.",
        ),
    ],
    ids=["key-after", "key-before", "generated", "frozen-before", "frozen-of-two"],
)
def test_a_model_validator_changing_a_column_patch_never_writes_is_refused(
    target, mode, twice, message
):
    Ledger = _meddler(target, mode, twice=twice)
    ledger = Ledger.model_construct(id=1, code="a", low=0, high=10, note="", spread=10)
    before = _state(ledger)

    with pytest.raises(TypeError) as refused:
        ledger.patch({"note": "n"})

    assert str(refused.value) == message
    assert _state(ledger) == before


def test_a_model_no_validator_can_reach_an_unsent_column_through_is_never_copied(
    monkeypatch,
):
    from pydantic import field_validator

    import ferro._patch

    class Doc(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        items: list[dict] = Field(default_factory=list)

        # Without `info`, it sees only the title's new value.
        @field_validator("title")
        @classmethod
        def strip(cls, title: str) -> str:
            return title.strip()

    def refuse(value, memo=None):
        raise AssertionError("patch copied the stored row")

    monkeypatch.setattr(ferro._patch.copy, "deepcopy", refuse)
    items = [{"n": n} for n in range(1000)]
    doc = Doc.model_construct(id=1, title="t", items=items)

    assert doc.patch({"title": " u "}) == {"title"}
    assert doc.title == "u" and doc.items is items


def test_a_field_validator_changing_an_unsent_column_through_info_data_is_kept():
    from pydantic import ValidationInfo, field_validator

    class Post(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        slug: str = ""
        tags: list[str] = Field(default_factory=list)

        @field_validator("title")
        @classmethod
        def tag(cls, title: str, info: ValidationInfo) -> str:
            info.data["tags"].append("edited")
            # An assignment to `info.data` reaches no row: Pydantic drops it.
            info.data["slug"] = "dropped"
            return title

    stored_tags: list[str] = []
    post = Post.model_construct(id=1, title="a", slug="a", tags=stored_tags)

    assert post.patch({"title": "b"}) == {"title", "tags"}
    assert (post.tags, post.slug) == (["edited"], "a")
    assert stored_tags == []


def test_a_column_model_post_init_changes_is_kept():
    class Post(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        slug: str = ""

        def model_post_init(self, context: Any) -> None:
            self.__dict__["slug"] = self.title.lower()

    post = Post.model_construct(id=1, title="Old", slug="old")

    assert post.patch({"title": "New"}) == {"title", "slug"}
    assert post.slug == "new"


def test_a_refused_change_by_model_post_init_names_it_a_post_init_hook():
    class PostInitKey(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""

        def model_post_init(self, context: Any) -> None:
            if self.title == "New":
                self.__dict__["id"] = 99

    row = PostInitKey.model_construct(id=1, title="Old")

    with pytest.raises(TypeError) as refused:
        row.patch({"title": "New"})

    assert str(refused.value) == (
        "patch() cannot keep PostInitKey.id, which the post-init hook "
        "PostInitKey.model_post_init changed: it is the primary key, which patch "
        "never changes. Change PostInitKey.model_post_init to leave id as it is."
    )
    assert (row.id, row.title) == (1, "Old")


# A column patch() never validated can only have been changed by something
# that reaches every column, so the column's own validator is never named.
def test_a_refused_carried_column_never_names_its_own_validator():
    from pydantic import field_validator

    class DerivedCode(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        code: str = Field(default="", frozen=True)

        @model_validator(mode="before")
        @classmethod
        def _derive(cls, data: Any) -> Any:
            return {**data, "code": str(data.get("title", ""))}

        @field_validator("code")
        @classmethod
        def _upper(cls, value: str) -> str:
            return value.upper()

    row = DerivedCode.model_construct(id=1, title="old", code="OLD")

    with pytest.raises(TypeError) as refused:
        row.patch({"title": "new"})

    assert str(refused.value) == (
        "patch() cannot keep DerivedCode.code, which the model validator "
        "DerivedCode._derive changed: it is a frozen field, which keeps the value "
        "the instance was built with. Change DerivedCode._derive to leave code as "
        "it is."
    )


# patch() validates only the sent fields, so an info validator on the carried
# column itself or on another unsent field never ran.
@pytest.mark.parametrize("where", ["carried", "unsent"])
def test_a_refused_carried_column_never_names_a_validator_that_did_not_run(where):
    from pydantic import ValidationInfo, field_validator

    class DerivedElsewhere(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        note: str = ""
        code: str = Field(default="", frozen=True)

        @model_validator(mode="before")
        @classmethod
        def _derive(cls, data: Any) -> Any:
            return {**data, "code": str(data.get("title", ""))}

        @field_validator("code" if where == "carried" else "note")
        @classmethod
        def _peek(cls, value: str, info: ValidationInfo) -> str:
            return value

    row = DerivedElsewhere.model_construct(id=1, title="old", note="n", code="old")

    with pytest.raises(TypeError) as refused:
        row.patch({"title": "new"})

    assert str(refused.value) == (
        "patch() cannot keep DerivedElsewhere.code, which the model validator "
        "DerivedElsewhere._derive changed: it is a frozen field, which keeps the "
        "value the instance was built with. Change DerivedElsewhere._derive to "
        "leave code as it is."
    )


def test_a_refused_carried_column_names_a_sent_fields_info_validator():
    from pydantic import ValidationInfo, field_validator

    class DerivedBySent(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        code: str = Field(default="", frozen=True)

        @model_validator(mode="before")
        @classmethod
        def _derive(cls, data: Any) -> Any:
            return {**data, "code": str(data.get("title", ""))}

        @field_validator("title")
        @classmethod
        def _peek(cls, value: str, info: ValidationInfo) -> str:
            return value

    row = DerivedBySent.model_construct(id=1, title="old", code="old")

    with pytest.raises(TypeError) as refused:
        row.patch({"title": "new"})

    assert str(refused.value) == (
        "patch() cannot keep DerivedBySent.code, which one of: the model validator "
        "DerivedBySent._derive, the validator DerivedBySent._peek changed: it is a "
        "frozen field, which keeps the value the instance was built with. Change "
        "that validator to leave code as it is."
    )


def test_a_refused_carried_column_names_a_hook_beside_a_validator():
    from pydantic import field_validator

    class HookedKey(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""

        @model_validator(mode="after")
        def _check(self) -> "HookedKey":
            return self

        @field_validator("id")
        @classmethod
        def _keep(cls, value: int | None) -> int | None:
            return value

        def model_post_init(self, context: Any) -> None:
            if self.title == "New":
                self.__dict__["id"] = 99

    row = HookedKey.model_construct(id=1, title="Old")

    with pytest.raises(TypeError) as refused:
        row.patch({"title": "New"})

    assert str(refused.value) == (
        "patch() cannot keep HookedKey.id, which one of: the model validator "
        "HookedKey._check, the post-init hook HookedKey.model_post_init changed: "
        "it is the primary key, which patch never changes. Change that validator "
        "or hook to leave id as it is."
    )


def test_a_column_a_types_own_info_validator_changes_is_kept():
    from pydantic_core import core_schema

    class Tagged(str):
        @classmethod
        def __get_pydantic_core_schema__(cls, source, handler):
            def tag(value, info):
                info.data["tags"].append("edited")
                return value

            return core_schema.with_info_after_validator_function(
                tag, core_schema.str_schema()
            )

    class Post(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: Tagged = Tagged("")
        tags: list[str] = Field(default_factory=list)

    stored_tags: list[str] = []
    post = Post.model_construct(id=1, title="a", tags=stored_tags)

    assert post.patch({"title": "b"}) == {"title", "tags"}
    assert (post.tags, stored_tags) == (["edited"], [])


def test_a_column_an_info_validator_in_a_shared_definition_changes_is_kept():
    from pydantic import AfterValidator
    from typing_extensions import TypeAliasType

    def tag(value: str, info: Any) -> str:
        info.data["tags"].append("edited")
        return value

    # Two fields share the alias, so Pydantic keeps its validator in a definition.
    Tagged = TypeAliasType("Tagged", Annotated[str, AfterValidator(tag)])

    class SharedTagPost(Model):
        id: int | None = Field(default=None, primary_key=True)
        tags: list[str] = Field(default_factory=list)
        title: Tagged = ""
        subtitle: Tagged = ""

    stored_tags: list[str] = []
    post = SharedTagPost.model_construct(
        id=1, title="a", subtitle="s", tags=stored_tags
    )

    assert post.patch({"title": "b"}) == {"title", "tags"}
    assert (post.tags, stored_tags) == (["edited"], [])


def test_a_before_model_validator_changing_an_unsent_column_in_place_is_validated():
    class Post(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        tags: list[str] = Field(default_factory=list)

        @model_validator(mode="before")
        @classmethod
        def tag(cls, data):
            data["tags"].append(5)
            return data

    post = Post.model_construct(id=1, title="a", tags=["x"])
    before = _state(post)

    with pytest.raises(ValidationError) as refused:
        post.patch({"title": "b"})

    (error,) = refused.value.errors(include_url=False)
    assert (error["loc"], error["type"]) == (("tags", 1), "string_type")
    assert _state(post) == before
    assert post.tags == ["x"]


@pytest.mark.parametrize(
    ("kind", "fix"),
    [
        ("update", "body.update_instance(row)"),
        ("write", "body.create_instance() to build a new row"),
    ],
)
def test_patch_refuses_a_model_input_body_naming_its_own_call(kind, fix):
    from pydantic import TypeAdapter

    from ferro import ModelInput, ModelUpdate

    Item = _item()
    row = _stored_item(Item)
    before = _state(row)
    base = ModelUpdate if kind == "update" else ModelInput

    class ItemBody(base[Item]):
        ends: int

    body = TypeAdapter(ItemBody).validate_python({"ends": 2})

    with pytest.raises(TypeError) as refused:
        row.patch(body)

    assert str(refused.value) == (
        "patch() takes a mapping of field names to new values, and got "
        f"ItemBody, a body keyed as the client sent it. Apply it with {fix}."
    )
    assert _state(row) == before
