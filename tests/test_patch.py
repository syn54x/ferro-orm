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

import pytest
from typing import Annotated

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


def test_patch_with_a_pydantic_object_stores_its_round_trip_dump():
    """A body turns back into input as `Model(**body.model_dump())` does, so its own serializer runs."""
    from typing import Annotated

    from pydantic import PlainSerializer

    m = _declare()

    class ArticleChanges(BaseModel):
        low: Annotated[int, PlainSerializer(lambda low: low + 1)] = 0

    article = _unsaved(m)

    article.patch(ArticleChanges(low=3))

    assert article.low == 4


def test_a_one_way_serializer_on_the_models_column_does_not_reach_what_patch_stores():
    from typing import Annotated

    from pydantic import PlainSerializer

    from ferro.dto import config, update_column

    class Invoice(Model):
        id: int | None = Field(default=None, primary_key=True)
        cents: Annotated[
            int, PlainSerializer(lambda cents: f"{cents / 100:.2f} USD")
        ] = 0

    class InvoiceUpdate(BaseModel):
        model_config = config(Invoice, extra="forbid")

        cents: int | None = update_column(Invoice, "cents")

    invoice = Invoice(id=1, cents=100)

    assert invoice.patch(InvoiceUpdate(cents=250)) == {"cents"}
    assert invoice.cents == 250
    assert invoice.model_dump()["cents"] == "2.50 USD"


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


@pytest.mark.parametrize(
    ("field", "what"),
    [
        ("patch", "the method that applies a partial update"),
        ("dtos", "the method that returns the model's DTOs"),
        ("from_dto", "the method that builds a row from a write DTO"),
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


def test_a_wrap_model_validator_gets_the_row_as_a_dict_and_a_before_one_drops_its_unsent_edits():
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

    assert trip.patch({"starts": "5"}) == {"starts"}

    # Pydantic's own assignment hands a wrap validator the old instance; a
    # patch hands it the row as a dict, as the constructor does.
    assert isinstance(seen["wrap"], dict) and seen["wrap"]["starts"] == "5"
    # Stored values for unsent columns, the raw value for the sent one.
    assert seen["before"] == {"id": 1, "starts": "5", "ends": 10, "name": "n"}
    assert (trip.starts, trip.name) == (5, "n")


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


def _user() -> type[Model]:
    class User(Model):
        id: int | None = Field(default=None, primary_key=True)
        full_name: str = ""
        nickname: str = ""

    return User


def test_a_body_that_dumps_by_alias_is_read_by_field_name():
    from pydantic.alias_generators import to_camel

    from ferro.dto import config, update_column

    User = _user()

    class Camel(BaseModel):
        model_config = ConfigDict(
            alias_generator=to_camel, serialize_by_alias=True, validate_by_name=True
        )

        full_name: str | None = None

    class UserUpdate(BaseModel):
        model_config = config(
            User,
            extra="forbid",
            alias_generator=to_camel,
            serialize_by_alias=True,
            validate_by_name=True,
        )

        full_name: str | None = update_column(User, "full_name")

    for body in (Camel(full_name="Ada"), UserUpdate(fullName="Ada")):
        user = User(id=1)
        assert user.patch(body) == {"full_name"}
        assert user.full_name == "Ada"


@pytest.mark.parametrize("setting", ["exclude", "exclude_if"])
def test_a_set_field_the_body_leaves_out_of_its_dump_is_refused_naming_the_fix(
    setting,
):
    User = _user()
    option = {"exclude": True} if setting == "exclude" else {"exclude_if": bool}

    class Changes(BaseModel):
        full_name: str | None = Field(default=None, **option)
        nickname: str | None = None

    user = User(id=1)
    before = _state(user)

    with pytest.raises(TypeError) as refused:
        user.patch(Changes(full_name="Ada", nickname="A"))

    assert str(refused.value) == (
        "patch() cannot read Changes.full_name: it was set on the body, and the "
        "body leaves it out of its dump. Stop excluding full_name on Changes, or "
        "pass the values as a mapping, as patch({'full_name': ...})."
    )
    assert _state(user) == before


def test_a_body_with_a_model_serializer_is_refused_naming_the_mapping():
    from pydantic import model_serializer

    User = _user()

    class Shaped(BaseModel):
        full_name: str | None = None

        @model_serializer
        def as_one(self):
            return {"name": self.full_name}

    user = User(id=1)

    with pytest.raises(TypeError) as refused:
        user.patch(Shaped(full_name="Ada"))

    assert str(refused.value) == (
        "patch() cannot read Shaped: a @model_serializer shapes its dump as a "
        "whole, so patch cannot read its fields one by one. Pass the values as a "
        "mapping, as patch({'full_name': ...})."
    )
    assert user.full_name == ""


def test_a_generated_update_dto_is_read_by_field_name():
    from ferro.dto import config, update_column

    User = _user()

    class UserUpdate(BaseModel):
        model_config = config(User, extra="forbid")

        full_name: str | None = update_column(User, "full_name")
        nickname: str | None = update_column(User, "nickname")

    user = User(id=1)

    assert user.patch(UserUpdate(full_name="Ada", nickname="A")) == {
        "full_name",
        "nickname",
    }
    assert (user.full_name, user.nickname) == ("Ada", "A")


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


def _lamps() -> SimpleNamespace:
    """A lamp with a write, read and update DTO, a shop with a write DTO, as sync writes them."""
    from pydantic import Field as PydanticField

    from ferro import Read, Update, Write
    from ferro.dto import column, config, read_column, update_column

    class Split(BaseModel):
        max_width: int = PydanticField(
            validation_alias="inWidth", serialization_alias="outWidth"
        )

    class Lamp(Model):
        __ferro_dtos__ = {
            "LampWrite": Write(lambda lamp: (lamp.title, lamp.shade)),
            "LampRead": Read(lambda lamp: (lamp.id, lamp.title)),
            "LampUpdate": Update(lambda lamp: (lamp.title,)),
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        shade: Split | None = None

    class Shop(Model):
        __ferro_dtos__ = {"ShopWrite": Write(lambda shop: (shop.name,))}

        id: int | None = Field(default=None, primary_key=True)
        name: str = ""

    class LampWrite(BaseModel):
        model_config = config(Lamp, extra="forbid")
        __ferro_dto__ = (Lamp, "LampWrite")

        title: str = column(Lamp, "title")
        shade: Split | None = column(Lamp, "shade")

    class LampRead(BaseModel):
        model_config = config(Lamp, kind="read")
        __ferro_dto__ = (Lamp, "LampRead")

        id: Annotated[int, read_column(Lamp, "id")]
        title: Annotated[str, read_column(Lamp, "title")]

    class LampUpdate(BaseModel):
        model_config = config(Lamp, extra="forbid")
        __ferro_dto__ = (Lamp, "LampUpdate")

        title: str | None = update_column(Lamp, "title")

    class ShopWrite(BaseModel):
        model_config = config(Shop, extra="forbid")
        __ferro_dto__ = (Shop, "ShopWrite")

        name: str = column(Shop, "name")

    return SimpleNamespace(**locals())


def test_from_dto_builds_an_unsaved_row_the_model_validates():
    m = _lamps()

    lamp = m.Lamp.from_dto(m.LampWrite(title="Desk"))

    assert type(lamp) is m.Lamp
    assert (lamp.id, lamp.title, lamp.shade) == (None, "Desk", None)
    assert lamp.model_fields_set == {"title"}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            lambda m: m.ShopWrite(name="Corner"),
            "Lamp.from_dto() takes one of Lamp's write DTOs, and ShopWrite is a "
            "DTO of Shop. Pass LampWrite, or build that row with "
            "Shop.from_dto(body).",
        ),
        (
            lambda m: m.LampRead(id=1, title="Desk"),
            "Lamp.from_dto() takes one of Lamp's write DTOs, and LampRead is a "
            "read DTO, which carries a saved row out. Pass LampWrite.",
        ),
        (
            lambda m: m.LampUpdate(title="Desk"),
            "Lamp.from_dto() takes one of Lamp's write DTOs, and LampUpdate is "
            "an update DTO, which changes a saved row. Apply it with "
            "lamp.patch(body) and save the row with save(only=...).",
        ),
        (
            lambda m: SimpleNamespace(title="Desk"),
            "Lamp.from_dto() takes one of Lamp's write DTOs, a class `ferro dto "
            "sync` writes, and SimpleNamespace is not one. Pass LampWrite, or "
            "build the row with Lamp(...).",
        ),
        (
            lambda m: type(
                "LampGoneWrite",
                (m.LampWrite,),
                {"__ferro_dto__": (m.Lamp, "LampGoneWrite")},
            )(title="Desk"),
            "Lamp.from_dto() takes one of Lamp's write DTOs, and LampGoneWrite "
            "was written for Lamp's DTO 'LampGoneWrite', which Lamp no longer "
            "declares. Run `ferro dto sync` and pass LampWrite.",
        ),
    ],
    ids=["another-models-dto", "read-dto", "update-dto", "not-a-dto", "gone"],
)
def test_from_dto_refuses_what_is_not_this_models_write_dto_naming_what_to_pass(
    body, message
):
    m = _lamps()

    with pytest.raises(TypeError) as refused:
        m.Lamp.from_dto(body(m))

    assert str(refused.value) == message


def test_from_dto_names_how_to_declare_a_write_dto_when_the_model_has_none():
    m = _lamps()
    m.Lamp.__ferro_dtos__ = {"LampRead": m.Lamp.__ferro_dtos__["LampRead"]}

    with pytest.raises(TypeError) as refused:
        m.Lamp.from_dto(m.LampRead(id=1, title="Desk"))

    assert str(refused.value) == (
        "Lamp.from_dto() takes one of Lamp's write DTOs, and LampRead is a read "
        "DTO, which carries a saved row out. Pass a write DTO, after declaring "
        "one in Lamp.__ferro_dtos__ and running `ferro dto sync`."
    )


def test_from_dto_accepts_a_write_dto_without_resolving_the_models_declarations():
    from ferro import Read
    from ferro.dto import DtoRefusal

    m = _lamps()
    # A declaration the resolver refuses (no such column), beside a valid one.
    m.Lamp.__ferro_dtos__ = {
        **m.Lamp.__ferro_dtos__,
        "LampBroken": Read(lambda lamp: (lamp.missing,)),
    }
    with pytest.raises(DtoRefusal):
        m.Lamp.dtos()

    lamp = m.Lamp.from_dto(m.LampWrite(title="Desk"))

    assert lamp.title == "Desk"


def test_from_dto_refuses_a_body_it_cannot_read_back_as_patch_does():
    m = _lamps()
    body = m.LampWrite(title="Desk", shade=m.Split(inWidth=3))

    with pytest.raises(TypeError) as created:
        m.Lamp.from_dto(body)
    with pytest.raises(TypeError) as patched:
        m.Lamp(id=1).patch(body)

    reason = (
        "LampWrite.shade: it holds a Split, whose max_width is sent as "
        "'outWidth' and read as 'inWidth', so no dump of it reads back."
    )
    assert str(created.value) == (
        f"Lamp.from_dto() cannot read {reason} Build the row from the values "
        "instead, as Lamp(shade=...)."
    )
    assert str(patched.value) == (
        f"patch() cannot read {reason} Pass the values as a mapping, as "
        "patch({'shade': ...})."
    )
