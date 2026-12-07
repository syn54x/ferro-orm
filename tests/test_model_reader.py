"""A read DTO is a model reader: it fetches only its columns, and the core fills its rows.

Each reader row is checked against the model as the oracle: the full row the
model fetches, dumped with `include=` the reader's columns.
"""

import datetime
import decimal
import enum
import uuid
import warnings
from typing import Annotated, Any

import pytest
from pydantic import (
    Base64Bytes,
    BaseModel,
    ConfigDict,
    PlainSerializer,
    SecretStr,
    ValidationError,
    field_validator,
)

import ferro
from ferro import (
    Field,
    FerroField,
    Model,
    ModelDoesNotExist,
    ModelInput,
    ModelReader,
    ModelUpdate,
    Read,
    Update,
    Write,
    create_dto,
    field_serializer,
    fn,
    model_serializer,
)
from ferro.registry import REGISTRY

pytestmark = pytest.mark.backend_matrix

VALIDATOR_RUNS: list[str] = []


class Role(enum.StrEnum):
    ADMIN = "admin"
    MEMBER = "member"


class Priority(enum.IntEnum):
    LOW = 1
    HIGH = 2


class Shade(BaseModel):
    width: int
    color: str


def _article() -> Any:
    class Article(Model):
        __ferro_dtos__ = {
            "ArticlePublicRead": Read(lambda article: (article.id, article.title)),
            "ArticleWrite": Write(lambda article: (article.title, article.body)),
            "ArticleUpdate": Update(lambda article: (article.title,)),
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str
        body: str
        is_draft: bool = False

        @field_validator("title")
        @classmethod
        def short_title(cls, title: str) -> str:
            if len(title) > 20:
                raise ValueError("a title is 20 characters or fewer")
            return title

    return Article


async def _three_articles(Article: Any) -> None:
    await Article(title="Hello", body="first").save()
    await Article(title="Draft", body="second", is_draft=True).save()
    await Article(title="Again", body="third").save()


# -- the core fills a reader's rows -------------------------------------------------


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
        SpecimenRead = create_dto(
            "SpecimenRead",
            Specimen,
            Read(
                lambda specimen: tuple(getattr(specimen, c) for c in reversed(listed))
            ),
        )
        [full] = await Specimen.all()
        VALIDATOR_RUNS.clear()

        query = SpecimenRead.where(lambda specimen: specimen.secret_note != "")
        sql = (await query.all.sql()).sql
        [row] = await query.all()

    assert '"secret_note" AS' not in sql and "secret_note" in sql
    assert type(row) is SpecimenRead
    assert row.__pydantic_extra__ is None
    assert list(row.__dict__) == list(listed)
    assert row.__pydantic_fields_set__ == set(listed)
    assert type(row.role) is Role and type(row.shade) is Shade
    assert row.model_dump() == full.model_dump(include=set(listed))
    assert row.model_dump(mode="json") == full.model_dump(
        mode="json", include=set(listed)
    )
    assert row.model_dump(by_alias=True) == full.model_dump(
        by_alias=True, include=set(listed)
    )
    assert row.model_dump_json() == full.model_dump_json(include=set(listed))
    assert VALIDATOR_RUNS == []


@pytest.mark.asyncio
async def test_every_column_kind_dumps_as_the_model_dumps_it(db_url):
    class Kinds(Model):
        id: int | None = Field(default=None, primary_key=True)
        aware_at: datetime.datetime
        naive_at: Annotated[datetime.datetime, FerroField(db_type="timestamp")]
        day: datetime.date
        opens_at: datetime.time
        token: uuid.UUID
        amount: decimal.Decimal
        ratio: float
        flag: bool
        name: str
        note: str | None = None
        payload: dict
        labels: list[str]
        shade: Shade
        avatar: Base64Bytes
        role: Role
        priority: Priority
        name_length: int = Field(generated=lambda kinds: fn.length(kinds.name))
        shout: Annotated[str, PlainSerializer(lambda value: value.upper())]
        handle: str = Field(serialization_alias="userHandle")
        hidden: str | None = Field(default=None, exclude=True)

    class Blob(Model):
        model_config = ConfigDict(ser_json_bytes="base64")

        id: int | None = Field(default=None, primary_key=True)
        data: bytes

    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    async with ferro.engines.session():
        await Kinds(
            aware_at=datetime.datetime(
                2024, 3, 15, 13, 45, 30, 123456, tzinfo=datetime.UTC
            ),
            naive_at=datetime.datetime(2024, 3, 15, 13, 45, 30, 123456),
            day=datetime.date(2024, 3, 15),
            opens_at=datetime.time(9, 30, 15, 250000),
            token=uuid.UUID("0192aef3-4c92-7d21-a3ee-cdd8ab21b1c4"),
            amount=decimal.Decimal("123.45"),
            ratio=2.5,
            flag=True,
            name="kinds",
            payload={"theme": "dark", "levels": [1, 2], "nested": {"ok": True}},
            labels=["x", "y"],
            shade=Shade(width=3, color="amber"),
            avatar=b"aGkh",
            role=Role.MEMBER,
            priority=Priority.HIGH,
            shout="quiet",
            handle="ada",
        ).save()
        await Blob(data=b"\xff\x00ferro").save()
        [kinds] = await Kinds.all()
        [blob] = await Blob.all()

        cases = [
            (Kinds, kinds, column) for column in Kinds.model_fields if column != "id"
        ]
        cases.append((Blob, blob, "data"))
        for model, full, column in cases:
            reader = create_dto(
                f"{model.__name__}{column.title().replace('_', '')}Read",
                model,
                Read(lambda row, column=column: (getattr(row, column),)),
            )
            [row] = await reader.all()
            include = {column}
            assert row.model_dump() == full.model_dump(include=include), column
            assert row.model_dump(mode="json") == full.model_dump(
                mode="json", include=include
            ), column
            assert row.model_dump(by_alias=True) == full.model_dump(
                by_alias=True, include=include
            ), column
            assert row.model_dump_json() == full.model_dump_json(include=include), (
                column
            )

    assert kinds.note is None


# -- what a reader says about itself ------------------------------------------------


def test_a_read_dto_resolves_to_a_reader_named_as_the_dto():
    Article = _article()

    public = Article.dtos()["ArticlePublicRead"]
    summary = create_dto("ArticleSummary", Article, Read(lambda article: (article.id,)))

    for reader, name, columns in (
        (public, "ArticlePublicRead", ("id", "title")),
        (summary, "ArticleSummary", ("id",)),
    ):
        assert issubclass(reader, ModelReader)
        assert issubclass(reader, ModelReader[Article])
        assert reader.__name__ == name
        assert (
            reader.dto_name,
            reader.dto_kind,
            reader.dto_model,
            reader.dto_columns,
        ) == (name, "read", Article, columns)
    assert issubclass(Article.dtos()["ArticleWrite"], ModelInput)
    assert issubclass(Article.dtos()["ArticleUpdate"], ModelUpdate)


def test_a_readers_columns_follow_the_model_not_the_lambda():
    Article = _article()

    reader = create_dto(
        "ArticleTitled", Article, Read(lambda article: (article.title, article.id))
    )

    assert reader.dto_columns == ("id", "title")
    assert list(reader.model_fields) == ["id", "title"]


@pytest.mark.asyncio
async def test_a_column_may_share_a_property_name_and_reads_as_the_column(db_url):
    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str
        dto_columns: str
        dto_kind: str
        body: str

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        TagRead = create_dto(
            "TagRead",
            Tag,
            Read(lambda tag: (tag.dto_kind, tag.id, tag.dto_columns, tag.title)),
        )
    assert [str(warning.message) for warning in caught] == []

    assert TagRead.dto_columns == ("id", "title", "dto_columns", "dto_kind")
    assert TagRead.dto_kind == "read"
    schema, whole = TagRead.model_json_schema(), Tag.model_json_schema()
    for column in ("title", "dto_columns", "dto_kind"):
        assert schema["properties"][column] == whole["properties"][column]
        assert column in schema["required"]

    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    async with ferro.engines.session():
        tag = Tag(title="t", dto_columns="c-value", dto_kind="k-value", body="b")
        await tag.save()
        [row] = await TagRead.where(lambda tag: tag.body == "b").all()

    assert row.dto_columns == "c-value"
    assert row.dto_kind == "k-value"
    assert row.model_dump() == tag.model_dump(include=set(TagRead.dto_columns))
    assert row.model_dump_json() == tag.model_dump_json(
        include=set(TagRead.dto_columns)
    )


@pytest.mark.asyncio
async def test_neither_the_base_nor_a_row_answers_the_properties(db_url):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await _three_articles(Article)
        row = await ArticlePublicRead.get(1)

    for name in ("dto_name", "dto_kind", "dto_model", "dto_columns"):
        with pytest.raises(AttributeError):
            getattr(ModelReader, name)
    with pytest.raises(AttributeError):
        row.dto_name  # noqa: B018
    with pytest.raises(AttributeError):
        row.dto_model  # noqa: B018


# -- reading through a reader -------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reader_reads_through_every_entry_point(db_url, tmp_path):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    await ferro.connect(db_url, auto_migrate=True)
    await ferro.connect(
        f"sqlite:{tmp_path / 'archive.db'}?mode=rwc", name="archive", auto_migrate=True
    )
    async with ferro.engines.session():
        await _three_articles(Article)
        got = await ArticlePublicRead.get(1)
        missing = await ArticlePublicRead.get_or_none(99)
        every = await ArticlePublicRead.all()
        first = (
            await ArticlePublicRead.where(lambda article: article.is_draft == False)  # noqa: E712
            .order_by(lambda article: article.id, "desc")
            .first()
        )
        counted = await ArticlePublicRead.where(
            lambda article: article.is_draft == True  # noqa: E712
        ).count()
        exists = await ArticlePublicRead.where(lambda article: article.id > 2).exists()
        with pytest.raises(ModelDoesNotExist) as raised:
            await ArticlePublicRead.get(99)
    async with ferro.engines.session("archive"):
        await Article.using("archive").create(title="Kept", body="archived")
        archived = await ArticlePublicRead.using("archive").all()
        archived_one = await ArticlePublicRead.using("archive").get(1)
        archived_none = await ArticlePublicRead.using("archive").get_or_none(2)
        archived_where = (
            await ArticlePublicRead.using("archive")
            .where(lambda article: article.body == "archived")
            .all()
        )

    assert type(got) is ArticlePublicRead
    assert got.model_dump() == {"id": 1, "title": "Hello"}
    assert missing is None
    assert [row.model_dump() for row in every] == [
        {"id": 1, "title": "Hello"},
        {"id": 2, "title": "Draft"},
        {"id": 3, "title": "Again"},
    ]
    assert first is not None and first.model_dump() == {"id": 3, "title": "Again"}
    assert counted == 1
    assert exists is True
    assert (raised.value.model, raised.value.pk) == (Article, 99)
    assert [row.model_dump() for row in archived] == [{"id": 1, "title": "Kept"}]
    assert type(archived_one) is ArticlePublicRead
    assert archived_none is None
    assert [row.title for row in archived_where] == ["Kept"]


@pytest.mark.asyncio
async def test_a_reader_selects_only_its_columns_and_filters_on_any(db_url):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        rendered = await ArticlePublicRead.where(
            lambda article: article.is_draft == False  # noqa: E712
        ).all.sql()

    select_list, where = rendered.sql.split(" WHERE ", 1)
    assert select_list.count(" AS ") == 2
    assert '"id"' in select_list and '"title"' in select_list
    assert "is_draft" not in select_list and "body" not in select_list
    assert "is_draft" in where


@pytest.mark.asyncio
async def test_a_reader_pages_after_a_key(db_url):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await _three_articles(Article)
        by_key = ArticlePublicRead.where(lambda article: article.id > 0).order_by(
            lambda article: article.id
        )
        page = await by_key.after((1,)).all()

    assert [type(row) for row in page] == [ArticlePublicRead, ArticlePublicRead]
    assert [row.id for row in page] == [2, 3]


@pytest.mark.asyncio
async def test_a_reader_pages_from_its_own_rows(db_url):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await _three_articles(Article)
        by_title = (
            ArticlePublicRead.where(lambda article: article.id > 0)
            .order_by(lambda article: article.title)
            .order_by(lambda article: article.id)
        )
        first = await by_title.limit(1).all()
        rest = await by_title.after(first[-1]).all()
        earlier = await by_title.before(rest[-1]).all()

    assert by_title.position_of(first[-1]) == ("Again", 3)
    assert [row.title for row in first] == ["Again"]
    assert [type(row) for row in rest] == [ArticlePublicRead, ArticlePublicRead]
    assert [row.title for row in rest] == ["Draft", "Hello"]
    assert [row.title for row in earlier] == ["Again", "Draft"]


@pytest.mark.asyncio
async def test_paging_from_a_reader_row_without_an_order_key_names_the_fix(db_url):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    ArticleTitle = create_dto(
        "ArticleTitle", Article, Read(lambda article: (article.title,))
    )
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await _three_articles(Article)
        by_body = (
            ArticlePublicRead.where(lambda article: article.id > 0)
            .order_by(lambda article: article.body)
            .order_by(lambda article: article.id)
        )
        [row, *_] = await by_body.all()
        by_key = ArticleTitle.where(lambda article: article.id > 0).order_by(
            lambda article: article.id
        )
        [keyless, *_] = await by_key.all()

    for query, held, missing, row_name in (
        (by_body, row, "body", "article"),
        (by_key, keyless, "id", "article"),
    ):
        for call in (
            lambda: query.after(held),
            lambda: query.before(held),
            lambda: query.position_of(held),
        ):
            with pytest.raises(ValueError) as refused:
                call()
            message = str(refused.value)
            assert (
                f"{type(held).__name__} does not list {row_name}.{missing}" in message
            )
            assert (
                f"list {row_name}.{missing} in {type(held).__name__}'s Read lambda, "
                "or pass the position tuple"
            ) in message


@pytest.mark.asyncio
async def test_a_row_the_validator_now_refuses_still_reads(db_url):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    long_title = "a title far longer than twenty characters"
    await ferro.connect(db_url, auto_migrate=True)
    placeholders = "?, ?, ?, ?" if db_url.startswith("sqlite") else "$1, $2, $3, $4"
    async with ferro.engines.session():
        await ferro.execute(
            f'INSERT INTO "article" ("id", "title", "body", "is_draft") VALUES ({placeholders})',
            7,
            long_title,
            "old",
            False,
        )
        row = await ArticlePublicRead.get(7)

    assert row.title == long_title


@pytest.mark.asyncio
async def test_reader_rows_stay_out_of_the_identity_map(db_url):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    await ferro.connect(db_url, auto_migrate=True, identity_map=True)
    async with ferro.engines.session():
        await _three_articles(Article)
        article = await Article.get(1)
        first = await ArticlePublicRead.get(1)
        second = await ArticlePublicRead.get(1)

    assert first is not second
    assert first is not article and second is not article
    assert first.model_dump() == second.model_dump() == {"id": 1, "title": "Hello"}
    assert (article.title, article.body) == ("Hello", "first")


# -- a reader row cannot change -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_reader_row_is_frozen(db_url):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await _three_articles(Article)
        row = await ArticlePublicRead.get(1)

    with pytest.raises(ValidationError) as refused:
        row.title = "changed"

    assert refused.value.errors()[0]["type"] == "frozen_instance"
    assert row.title == "Hello"


@pytest.mark.asyncio
async def test_writing_a_reader_row_is_refused_naming_the_model_fetch(db_url):
    Article = _article()
    ArticlePublicRead = Article.dtos()["ArticlePublicRead"]
    ArticleTitle = create_dto(
        "ArticleTitle", Article, Read(lambda article: (article.title,))
    )
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await _three_articles(Article)
        row = await ArticlePublicRead.get(1)
        [keyless, *_] = await ArticleTitle.all()

        for method, call in (
            ("save", lambda: row.save()),
            ("delete", lambda: row.delete()),
            ("patch", lambda: row.patch({"title": "x"})),
        ):
            with pytest.raises(TypeError) as refused:
                await call()
            assert str(refused.value) == (
                f"ArticlePublicRead rows are read-only: fetch the row with "
                f"`await Article.get(1)` and call {method}() on it"
            )
        with pytest.raises(TypeError, match=r"`await Article\.get\(<key>\)`"):
            await keyless.save()
        assert (await Article.get(1)).title == "Hello"


def test_a_readers_key_is_never_none():
    Article = _article()

    reader = Article.dtos()["ArticlePublicRead"]
    key = reader.model_json_schema()["properties"]["id"]

    assert reader.model_fields["id"].annotation is int
    assert key["type"] == "integer"
    assert "anyOf" not in key
    assert "id" in reader.model_json_schema()["required"]


# -- what a reader may not list -----------------------------------------------------


def _secret() -> Any:
    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        token: SecretStr

    return Article


def _serialized(fields: str) -> Any:
    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        token: str

        @field_serializer(fields)
        def mask(self, token: str) -> str:
            return "****"

    return Article


def _model_serialized() -> Any:
    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        token: str

        @model_serializer
        def whole(self) -> dict[str, Any]:
            return {"token": "****"}

    return Article


_SECRET = "leave {row}.token out of the Read lambda"
_FIELD_SERIALIZER = (
    "move the rule into the column's type, `token: Annotated[str, "
    "PlainSerializer(...)]`, or leave {row}.token out of the Read lambda"
)
_MODEL_SERIALIZER = (
    "a model serializer reads the whole row; write that class yourself and "
    "fill it from the model's rows"
)


@pytest.mark.parametrize(
    ("make", "fix"),
    [
        (_secret, _SECRET),
        (lambda: _serialized("token"), _FIELD_SERIALIZER),
        (lambda: _serialized("*"), _FIELD_SERIALIZER),
        (_model_serialized, _MODEL_SERIALIZER),
    ],
    ids=["secret", "field-serializer", "field-serializer-star", "model-serializer"],
)
def test_a_read_only_column_is_refused_for_a_reader_and_resolves_for_a_body(make, fix):
    Article = make()

    with pytest.raises(TypeError) as made:
        create_dto("ArticleRead", Article, Read(lambda post: (post.token,)))
    message = str(made.value)
    assert message.startswith(
        "create_dto('ArticleRead', Article, ...) lists post.token"
    )
    assert fix.format(row="post") in message

    with pytest.raises(TypeError) as declared:

        class Declared(Article):
            __ferro_dtos__ = {"ArticleRead": Read(lambda article: (article.token,))}

    message = str(declared.value)
    assert message.startswith(
        "Declared.__ferro_dtos__['ArticleRead'] lists article.token"
    )
    assert fix.format(row="article") in message

    assert create_dto("ArticleWrite", Article, Write(lambda article: (article.token,)))
    assert create_dto("ArticleEdit", Article, Update(lambda article: (article.token,)))


# -- the registry and migrations never see a reader ---------------------------------


@pytest.mark.asyncio
async def test_readers_change_neither_the_registry_nor_a_migration(db_url):
    Article = _article()
    await ferro.connect(db_url, auto_migrate=True)
    before = dict(REGISTRY.models())

    create_dto("ArticleOne", Article, Read(lambda article: (article.id,)))
    create_dto(
        "ArticleTwo", Article, Read(lambda article: (article.title, article.body))
    )
    report = await ferro.migrate(destructive=True)

    assert dict(REGISTRY.models()) == before
    assert report.statements == ()
