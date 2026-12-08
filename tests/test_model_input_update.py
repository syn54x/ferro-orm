"""An update DTO's model input: a `ModelUpdate[M]` class whose instance is an accepted update body.

```python
row = await Article.get(1)
body = ArticleUpdate(summary=None)
await row.save(only=body.update_instance(row))
# UPDATE "article" SET "summary" = ? WHERE "id" = ?
```

`update_instance(row)` is `row.patch(body.as_builtins())`, so `patch` is the
oracle every test compares with.
"""

import datetime as dt
import json
import re
import types
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError, model_validator

import ferro
from ferro import (
    Dto,
    Field,
    Model,
    ModelInput,
    ModelUpdate,
    Update,
    create_dto,
    fn,
)
from ferro.model_input import refused_by_model_input

COUNTED: list[str] = []
"""Each run of `Article`'s model validator."""


class Article(Model):
    __ferro_table__ = "update_article"
    __ferro_dtos__ = {
        "ArticleUpdate": Update(
            lambda article: (article.title, article.summary, article.published_at)
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str
    summary: str | None = None
    published_at: dt.datetime | None = None
    views: int = 0

    @model_validator(mode="after")
    def _count(self):
        COUNTED.append(self.title)
        return self


def _update_dto(
    made: Dto | type[ModelInput[Any]] | type[ModelUpdate[Any]],
) -> type[ModelUpdate[Any]]:
    """An entry of `Model.dtos()`, narrowed to the update form as a caller narrows it."""
    assert isinstance(made, type) and not issubclass(made, ModelInput)
    return made


ArticleUpdate = _update_dto(Article.dtos()["ArticleUpdate"])


class ArticleRetitle(ModelUpdate[Article]):
    title: str


class Player(Model):
    __ferro_table__ = "update_player"

    id: int | None = Field(default=None, primary_key=True)
    name: str = ""


def _row() -> Article:
    """A saved-looking `Article`: what a fetch gives, without a database."""
    return Article.model_validate(
        {"id": 1, "title": "Notes", "summary": "s", "views": 7}
    )


def _state(row: Model) -> tuple[dict[str, Any], set[str]]:
    return dict(row.__dict__), set(row.model_fields_set)


def _set_columns(sql: str) -> list[str]:
    set_clause = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
    return re.findall(r'"(\w+)" = ', set_clause)


# A body applied to a fetched row writes only what was sent.


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("way", ["construction", "validate_json"])
async def test_an_update_body_saves_only_the_columns_it_sent(
    db_url, statement_records, way
):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        saved = await Article.create(title="Notes", summary="old", views=7)
    body = (
        ArticleUpdate(summary="s")
        if way == "construction"
        else TypeAdapter(ArticleUpdate).validate_json(b'{"summary": "s"}')
    )
    async with ferro.engines.session():
        twin = await Article.get(saved.id)
        patched = twin.patch(body.as_builtins())
    async with ferro.engines.session():
        row = await Article.get(saved.id)
        statement_records.clear()

        sent = body.update_instance(row)
        assert (sent, _state(row)) == (patched, _state(twin))
        await row.save(only=sent)

        assert sent == frozenset({"summary"})
        (update,) = [r.sql for r in statement_records if r.sql.startswith("UPDATE")]
        assert _set_columns(update) == ["summary"]
    async with ferro.engines.session():
        fresh = await Article.get(saved.id)
    assert (fresh.summary, fresh.title, fresh.views) == ("s", "Notes", 7)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_a_null_for_a_nullable_column_clears_it_and_saves_null(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        saved = await Article.create(title="Notes", summary="old")
    async with ferro.engines.session():
        row = await Article.get(saved.id)
        await row.save(only=ArticleUpdate(summary=None).update_instance(row))
    async with ferro.engines.session():
        fresh = await Article.get(saved.id)
        raw = await ferro.raw.fetch_one(
            f"SELECT summary FROM update_article WHERE id = {saved.id}"
        )
    assert fresh.summary is None
    assert raw == {"summary": None}


# Every form of an update DTO is a ModelUpdate, never a ModelInput.


def test_each_update_dto_is_a_model_update_and_not_a_model_input():
    renamed = create_dto(
        "ArticleRename",
        Article,
        Update(lambda article: (article.summary, article.title)),
    )
    expected = {
        ArticleUpdate: ("ArticleUpdate", ("title", "summary", "published_at")),
        renamed: ("ArticleRename", ("title", "summary")),
        ArticleRetitle: ("ArticleRetitle", ("title",)),
    }

    for made, (name, columns) in expected.items():
        assert issubclass(made, ModelUpdate)
        assert not issubclass(made, ModelInput)
        assert (made.dto_kind, made.dto_name, made.dto_model, made.dto_columns) == (
            "update",
            name,
            Article,
            columns,
        )


@pytest.mark.parametrize("way", ["construction", "validate_python", "validate_json"])
def test_every_way_of_making_an_update_body_gives_an_instance_of_the_class(way):
    sent = {"title": "t"}
    if way == "construction":
        body = ArticleRetitle(**sent)
    elif way == "validate_python":
        body = TypeAdapter(ArticleRetitle).validate_python(sent)
    else:
        body = TypeAdapter(ArticleRetitle).validate_json(json.dumps(sent).encode())

    assert type(body) is ArticleRetitle
    assert dict(body) == sent


# A declared update is checked as a declared write is, with an Update's rules.


class Sheet(Model):
    __ferro_table__ = "update_sheet"

    id: int | None = Field(default=None, primary_key=True)
    title: str = ""
    body: str = ""
    views: int = Field(default=0, frozen=True)
    word_count: int = Field(generated=lambda sheet: fn.length(sheet.body))


class SheetRetitle(ModelUpdate[Sheet]):
    title: str


def _refusal_of(source: str) -> str:
    namespace = {
        "ModelUpdate": ModelUpdate,
        "ModelInput": ModelInput,
        "Sheet": Sheet,
        "SheetRetitle": SheetRetitle,
    }
    with pytest.raises(TypeError) as refused:
        exec(source, namespace)
    return str(refused.value)


def test_a_field_declared_unlike_the_model_is_refused_with_the_line_to_write():
    assert _refusal_of("class SheetEdit(ModelUpdate[Sheet]):\n    title: int\n") == (
        "SheetEdit.title is declared int, but Sheet types it str. Write `title: str`."
    )


@pytest.mark.parametrize(
    ("line", "lister"),
    [
        ("id: int | None", "lambda sheet: (sheet.id,)"),
        ("views: int", "lambda sheet: (sheet.views,)"),
        ("word_count: int", "lambda sheet: (sheet.word_count,)"),
    ],
    ids=["key", "frozen", "generated"],
)
def test_a_column_an_update_never_changes_is_refused_as_create_dto_refuses_it(
    line, lister
):
    with pytest.raises(TypeError) as made:
        create_dto("SheetEdit", Sheet, Update(eval(lister)))

    expected = str(made.value).replace(
        "create_dto('SheetEdit', Sheet, ...)", "SheetEdit"
    )
    assert (
        _refusal_of(f"class SheetEdit(ModelUpdate[Sheet]):\n    {line}\n") == expected
    )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            "class X(ModelUpdate):\n    title: str\n",
            "X subclasses ModelUpdate without a model: declare it as "
            "class X(ModelUpdate[<Model>]), with the Model whose columns it lists "
            "in place of <Model>.",
        ),
        (
            "class X(ModelUpdate[Sheet], ModelInput[Sheet]):\n    title: str\n",
            "X has a second base, ModelInput: declare it as class "
            "X(ModelUpdate[Sheet]), and write a class of your own for what is not "
            "a column.",
        ),
        (
            "class Y(SheetRetitle):\n    body: str\n",
            "Y subclasses SheetRetitle, a declared model input: declare it as "
            "class Y(ModelUpdate[Sheet]) and list each column it takes.",
        ),
    ],
    ids=["no-model", "second-base", "subclass"],
)
def test_a_declared_update_names_one_model_as_its_only_base(source, message):
    assert _refusal_of(source) == message


# The key check runs before the model does.


@pytest.mark.parametrize("way", ["construction", "validate_json"])
def test_an_unlisted_or_unknown_key_is_refused_before_the_model_runs(way):
    COUNTED.clear()
    sent = {"title": "t", "is_admin": True}

    with pytest.raises(ValidationError) as refused:
        if way == "construction":
            ArticleUpdate(**sent)
        else:
            TypeAdapter(ArticleUpdate).validate_json(json.dumps(sent).encode())

    assert [(e["type"], e["loc"]) for e in refused.value.errors()] == [
        ("extra_forbidden", ("is_admin",))
    ]
    assert COUNTED == []


# update_instance is patch, run once on what was sent.


@pytest.mark.parametrize("way", ["construction", "validate_json"])
def test_update_instance_leaves_the_row_as_patch_leaves_it(way):
    sent = {"summary": None, "published_at": "2026-03-01T15:00:00Z"}
    body = (
        ArticleUpdate(**sent)
        if way == "construction"
        else TypeAdapter(ArticleUpdate).validate_json(json.dumps(sent).encode())
    )
    through_body, through_patch = _row(), _row()

    returned = body.update_instance(through_body)

    assert returned == through_patch.patch(body.as_builtins())
    assert returned == frozenset({"summary", "published_at"})
    assert _state(through_body) == _state(through_patch)
    assert through_body.published_at == dt.datetime(2026, 3, 1, 15, tzinfo=dt.UTC)


def test_an_empty_body_changes_nothing_and_validates_nothing():
    row = _row()
    before = _state(row)
    COUNTED.clear()

    assert ArticleUpdate().update_instance(row) == frozenset()
    assert COUNTED == []
    assert _state(row) == before


UPDATE_NOTE = (
    "ArticleUpdate refused this body. To answer it as the framework's validation "
    "response, call ferro.rest.fastapi.install(app) on FastAPI, or add "
    "FerroPlugin() from ferro.rest.litestar to your Litestar app."
)


def test_a_null_for_a_non_nullable_column_is_refused_as_patch_refuses_it():
    row, twin = _row(), _row()
    before = _state(row)

    update = ArticleUpdate(title=None)
    with pytest.raises(ValidationError) as through_body:
        update.update_instance(row)
    with pytest.raises(ValidationError) as through_patch:
        twin.patch({"title": None})

    assert through_body.value.errors() == through_patch.value.errors()
    assert [e["loc"] for e in through_body.value.errors()] == [("title",)]
    assert through_body.value.__notes__ == [UPDATE_NOTE]
    assert refused_by_model_input(through_body.value) is update
    assert not hasattr(through_patch.value, "__notes__")
    assert refused_by_model_input(through_patch.value) is None
    assert _state(row) == before


class Event(Model):
    __ferro_table__ = "update_event"

    id: int | None = Field(default=None, primary_key=True)
    starts: int = 0
    ends: int = 0
    at: dt.datetime = Field(default=dt.datetime(2026, 1, 1, tzinfo=dt.UTC), strict=True)

    @model_validator(mode="after")
    def _ordered(self):
        RULE_RUNS.append(1)
        if self.ends < self.starts:
            raise ValueError("ends before starts")
        return self


RULE_RUNS: list[int] = []


class EventUpdate(ModelUpdate[Event]):
    starts: int
    ends: int
    at: dt.datetime


def test_a_strict_column_sent_as_json_text_is_refused_as_patch_refuses_it():
    row = Event.model_validate({"id": 1})
    before = _state(row)
    body = TypeAdapter(EventUpdate).validate_json(b'{"at": "2026-03-01T15:00:00Z"}')

    with pytest.raises(ValidationError) as through_body:
        body.update_instance(row)
    with pytest.raises(ValidationError) as through_patch:
        Event.model_validate({"id": 1}).patch({"at": "2026-03-01T15:00:00Z"})

    assert through_body.value.errors() == through_patch.value.errors()
    assert [e["type"] for e in through_body.value.errors()] == ["datetime_type"]
    assert _state(row) == before


def test_a_refused_cross_field_rule_runs_once_and_reports_what_was_sent():
    row = Event.model_validate({"id": 1, "starts": 5, "ends": 9})
    before = _state(row)
    RULE_RUNS.clear()

    with pytest.raises(ValidationError) as refused:
        EventUpdate(ends=1).update_instance(row)

    assert RULE_RUNS == [1]
    [error] = refused.value.errors()
    assert error["input"] == {"ends": 1}
    assert _state(row) == before


class Entry(Model):
    __ferro_table__ = "update_entry"

    id: int | None = Field(default=None, primary_key=True)
    title: str = ""
    t: str = Field(default="", alias="tt")
    owner_id: int = Field(default=0, alias="ownerId")


class EntryEdit(ModelUpdate[Entry]):
    title: str
    t: str
    owner_id: int


@pytest.mark.parametrize("way", ["construction", "validate_json"])
def test_an_aliased_key_is_applied_under_its_field_name(way):
    row = Entry.model_validate({"id": 1, "tt": "a"})
    body = (
        EntryEdit(**{"tt": "x"})
        if way == "construction"
        else TypeAdapter(EntryEdit).validate_json(b'{"tt": "x"}')
    )

    assert body.update_instance(row) == frozenset({"t"})
    assert row.t == "x"


# Each misuse names its fix.


def test_reading_a_listed_field_as_an_attribute_names_update_instance():
    with pytest.raises(AttributeError) as plain:
        ArticleRetitle(title="x").title  # noqa: B018
    with pytest.raises(AttributeError) as alias_only:
        EntryEdit(**{"ownerId": 3}).owner_id  # noqa: B018

    assert str(plain.value) == (
        'ArticleRetitle.title is not validated yet. Read body["title"] for the '
        "value sent, or apply it with body.update_instance(row) and read "
        "row.title for the validated one."
    )
    assert str(alias_only.value) == (
        "EntryEdit.owner_id is not validated yet. Read "
        'body.as_builtins()["owner_id"] for the value sent, or apply it with '
        "body.update_instance(row) and read row.owner_id for the validated one."
    )


def test_a_row_of_another_model_is_refused_before_anything_is_validated():
    COUNTED.clear()

    with pytest.raises(TypeError) as refused:
        ArticleUpdate(title="t").update_instance(Player(id=1))

    assert str(refused.value) == (
        "ArticleUpdate updates an Article row, and got Player. Pass a row fetched "
        "from Article."
    )
    assert COUNTED == []


def test_a_row_of_a_subclass_of_the_model_is_accepted():
    sub = types.new_class(
        "Feature",
        (Article,),
        {},
        lambda namespace: namespace.update({"__module__": __name__}),
    )
    row = sub.model_validate({"id": 1, "title": "Notes"})

    assert ArticleUpdate(title="New").update_instance(row) == frozenset({"title"})
    assert row.title == "New"


def test_create_instance_on_an_update_body_is_refused_naming_the_fix():
    with pytest.raises(TypeError) as refused:
        ArticleUpdate(title="t").create_instance()

    assert str(refused.value) == (
        "ArticleUpdate is an update DTO: apply its body to a fetched row with "
        "body.update_instance(row) and save the columns it returns; to build a "
        "new row, declare a Write DTO and call its create_instance(**server_values)."
    )


# The JSON schema of an update: nothing required, no default, null where the column takes it.


class Note(Model):
    __ferro_table__ = "update_note"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    summary: str | None = None
    views: int = 0
    x: str | None = Field(default=None, nullable=False)
    y: str = Field(default="", nullable=True)


def test_the_update_json_schema_requires_nothing_and_admits_null_where_the_column_does():
    edit = create_dto(
        "NoteEdit",
        Note,
        Update(lambda note: (note.title, note.summary, note.views, note.x, note.y)),
    )
    schema = TypeAdapter(edit).json_schema()
    whole = Note.model_json_schema()["properties"]

    def without_default(entry: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in entry.items() if k != "default"}

    assert schema["title"] == "NoteEdit"
    assert schema["additionalProperties"] is False
    assert "required" not in schema
    assert "default" not in json.dumps(schema)
    assert schema["properties"]["title"] == whole["title"]
    assert schema["properties"]["views"] == without_default(whole["views"])
    assert schema["properties"]["summary"] == without_default(whole["summary"])
    assert {"type": "null"} in schema["properties"]["summary"]["anyOf"]
    assert schema["properties"]["x"] == {"type": "string", "title": "X"}
    assert schema["properties"]["y"] == without_default(whole["y"])
    assert "null" not in json.dumps(schema["properties"]["y"])


def test_the_model_update_base_is_exported():
    assert "ModelUpdate" in ferro.__all__
    assert ferro.ModelUpdate is ModelUpdate
