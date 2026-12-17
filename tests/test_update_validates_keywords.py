"""A query's `update()` validates each value by its field, as the constructor would (#1085).

Each keyword, and each literal a recipe returns, is validated as an
assignment to its field before any statement is built, and the value bound
is what `save()` writes for the validated value. The model's
`@model_validator`s do not run: an update has no row to run them on.
"""

import logging
from datetime import datetime
from typing import Any

import pydantic
import pytest
from pydantic_core import PydanticSerializationError
from pydantic import (
    Base64Str,
    ValidationError,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)

import ferro
from ferro import Field, Model, connect, engines, now
from ferro.raw import fetch_all

pytestmark = [pytest.mark.backend_matrix, pytest.mark.asyncio]


class UvPost(Model):
    id: int | None = Field(default=None, primary_key=True)
    views: int = 0
    title: str = Field(default="abc", min_length=3)
    body: Base64Str = "aGk="
    name: str = "x"
    updated_at: datetime | None = None

    @field_validator("name")
    @classmethod
    def lower(cls, value: str) -> str:
        return value.lower()


class UvRange(Model):
    id: int | None = Field(default=None, primary_key=True)
    lo: int = 0
    hi: int = 0

    @field_validator("hi")
    @classmethod
    def record(cls, value: int, info: ValidationInfo) -> int:
        UV_SEEN.append(dict(info.data))
        return value


UV_SEEN: list[dict[str, Any]] = []


class UvGuarded(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = "a"

    @model_validator(mode="after")
    def refuse(self) -> "UvGuarded":
        raise ValueError("the model validator ran")


class UvFrozen(Model):
    id: int | None = Field(default=None, primary_key=True)
    code: str = Field(default="a", frozen=True)


class UvShout(Model):
    id: int | None = Field(default=None, primary_key=True)
    name: str = "x"

    @ferro.field_validator("name", skip_on_load=True)
    @classmethod
    def upper(cls, value: str) -> str:
        return value.upper()


class UvCrate(Model):
    id: int | None = Field(default=None, primary_key=True)
    label: str = "box"
    unit: str = "kg"

    @field_serializer("label")
    def show(self, label: str) -> str:
        return f"{label} ({self.unit})"


class UvSigned(Model):
    id: int | None = Field(default=None, primary_key=True)
    a: str = "x"
    b: str = "y"

    @model_serializer(mode="wrap")
    def sign(self, handler: Any) -> dict[str, Any]:
        dumped = handler(self)
        dumped["b"] = dumped["b"] + self.a
        return dumped


class UvLabel(Model):
    id: int | None = Field(default=None, primary_key=True)
    label: str = "box"
    unit: str = "kg"

    @ferro.field_serializer("label", skip_on_save=True)
    def show(self, label: str) -> str:
        return f"{label} ({self.unit})"


class UvTypo(Model):
    id: int | None = Field(default=None, primary_key=True)
    label: str = "box"

    @field_serializer("label")
    def show(self, label: str) -> str:
        return f"{label} {self.unitt}"  # ty: ignore[unresolved-attribute]


class UvNote(Model):
    id: int | None = Field(default=None, primary_key=True)
    note: str | None = pydantic.Field(default=None, exclude=True)


def _locs(refused: pytest.ExceptionInfo[ValidationError]) -> list[tuple[Any, ...]]:
    return [error["loc"] for error in refused.value.errors()]


@pytest.mark.parametrize(
    ("keywords", "kind"),
    [
        ({"title": "x"}, "string_too_short"),
        ({"views": "many"}, "int_parsing"),
        ({"body": "hi"}, "base64_decode"),
    ],
    ids=["title", "views", "body"],
)
async def test_update_refuses_a_value_its_field_refuses(db_url, keywords, kind):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvPost(id=1, body="aGk=").save()
        with pytest.raises(ValidationError) as refused:
            await UvPost.where(lambda uv_post: uv_post.id == 1).update(**keywords)
        assert _locs(refused) == [(next(iter(keywords)),)]
        assert refused.value.errors()[0]["type"] == kind
        assert refused.value.errors()[0]["input"] == next(iter(keywords.values()))
        rows = await fetch_all('SELECT views, title, body FROM "uvpost"')
        assert [dict(row) for row in rows] == [
            {"views": 0, "title": "abc", "body": "aGk="}
        ]


async def test_update_binds_what_save_writes_for_the_validated_value(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvPost(id=1).save()
        await UvPost.where(lambda uv_post: uv_post.id == 1).update(
            views="5", body="aGk=", name="ABC"
        )
        rows = await fetch_all('SELECT views, body, name FROM "uvpost"')
        assert [dict(row) for row in rows] == [
            {"views": 5, "body": "aGk=", "name": "abc"}
        ]
        assert (await UvPost.get(1)).body == "hi"


async def test_every_refused_keyword_is_in_one_error_and_no_statement_is_sent(
    db_url, caplog
):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvPost(id=1).save()
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="ferro.sql"):
            with pytest.raises(ValidationError) as refused:
                await UvPost.where(lambda uv_post: uv_post.id == 1).update(
                    title="x", views="many"
                )
        assert _locs(refused) == [("views",), ("title",)]
        assert [r for r in caplog.records if r.name == "ferro.sql"] == []


async def test_a_field_validator_sees_only_the_earlier_keywords(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvRange(id=1).save()
        UV_SEEN.clear()
        await UvRange.where(lambda uv_range: uv_range.id == 1).update(hi=2, lo=1)
        await UvRange.where(lambda uv_range: uv_range.id == 1).update(hi=2)
        assert UV_SEEN == [{"lo": 1}, {}]


async def test_a_model_validator_does_not_run(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvGuarded.model_construct(id=1, title="a").save()
        await UvGuarded.where(lambda uv_guarded: uv_guarded.id == 1).update(title="b")
        rows = await fetch_all('SELECT title FROM "uvguarded"')
        assert [dict(row) for row in rows] == [{"title": "b"}]


async def test_a_frozen_field_is_refused_and_the_primary_key_stays_writable(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvFrozen(id=1).save()
        with pytest.raises(ValidationError) as refused:
            await UvFrozen.where(lambda uv_frozen: uv_frozen.id == 1).update(code="b")
        assert [(e["loc"], e["type"]) for e in refused.value.errors()] == [
            (("code",), "frozen_field")
        ]
        await UvFrozen.where(lambda uv_frozen: uv_frozen.id == 1).update(id=2)
        rows = await fetch_all('SELECT id, code FROM "uvfrozen"')
        assert [dict(row) for row in rows] == [{"id": 2, "code": "a"}]


async def test_a_validator_skipped_on_load_runs_on_update(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvShout(id=1).save()
        await UvShout.where(lambda uv_shout: uv_shout.id == 1).update(name="a")
        rows = await fetch_all('SELECT name FROM "uvshout"')
        assert [dict(row) for row in rows] == [{"name": "A"}]


async def test_a_recipe_validates_its_literals_and_leaves_the_database_values(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvPost(id=1, views=1, name="copied").save()
        with pytest.raises(ValidationError) as refused:
            await UvPost.where(lambda uv_post: uv_post.id == 1).update(
                lambda uv_post: {"title": "x"}
            )
        assert _locs(refused) == [("title",)]
        await UvPost.where(lambda uv_post: uv_post.id == 1).update(
            lambda uv_post: {"views": uv_post.views + 1}
        )
        await UvPost.where(lambda uv_post: uv_post.id == 1).update(
            lambda uv_post: {"title": uv_post.name}
        )
        await UvPost.where(lambda uv_post: uv_post.id == 1).update(
            lambda uv_post: {"updated_at": now}
        )
        stored = await UvPost.get(1)
        assert (stored.views, stored.title) == (2, "copied")
        assert stored.updated_at is not None


@pytest.mark.parametrize(
    ("model", "keywords", "names"),
    [
        (UvCrate, {"label": "tin"}, "UvCrate.label, reads UvCrate.unit"),
        (UvSigned, {"b": "q"}, "UvSigned.b, reads UvSigned.a"),
    ],
    ids=["field_serializer", "model_serializer"],
)
async def test_a_serializer_that_reads_an_unsent_field_is_refused(
    db_url, caplog, model, keywords, names
):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await model(id=1).save()
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="ferro.sql"):
            with pytest.raises(ferro.DataError) as refused:
                await model.where(lambda row: row.id == 1).update(**keywords)
        assert [r for r in caplog.records if r.name == "ferro.sql"] == []
    message = str(refused.value)
    assert names in message
    assert "skip_on_save=True" in message and "patch()" in message


async def test_a_serializer_skipped_on_save_lets_the_update_store_the_value(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvLabel(id=1).save()
        await UvLabel.where(lambda uv_label: uv_label.id == 1).update(label="tin")
        rows = await fetch_all('SELECT label, unit FROM "uvlabel"')
        assert [dict(row) for row in rows] == [{"label": "tin", "unit": "kg"}]


async def test_a_serializers_own_error_is_raised_as_it_is(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        with pytest.raises(PydanticSerializationError, match="unitt"):
            await UvTypo.where(lambda uv_typo: uv_typo.id == 1).update(label="tin")


async def test_an_excluded_field_is_refused_since_save_stores_nothing_for_it(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvNote(id=1, note="kept").save()
        with pytest.raises(ferro.DataError) as refused:
            await UvNote.where(lambda uv_note: uv_note.id == 1).update(note="z")
        rows = await fetch_all('SELECT note FROM "uvnote"')
        # save() binds nothing for an exclude=True column, so the row holds NULL.
        assert [dict(row) for row in rows] == [{"note": None}]
    message = str(refused.value)
    assert "UvNote.note is declared exclude=True" in message
    assert "take exclude=True off" in message
