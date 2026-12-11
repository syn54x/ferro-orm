"""A resource serves one model's pages and rows, with no web framework in it.

```python
articles = Resource(Article, read=ArticleCard)
first = await articles.page({}, limit=2)
rest = await articles.page({}, limit=2, after=first.next_cursor)
```

A page is ordered by the primary key and carries a page cursor: the sort it
was made under and its last row's position, which reads back typed through
the read DTO's own fields.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

import pytest

import ferro
from pydantic import SecretStr, ValidationError

from ferro import Field, Model, ModelReader, ModelUpdate, Read, Update
from ferro.rest import Page, Problem, Resource
from ferro.rest._page import decode_page_cursor, encode_page_cursor

pytestmark = pytest.mark.backend_matrix


class Author(Model):
    __ferro_table__ = "resource_author"
    __ferro_dtos__ = {"AuthorCard": Read(lambda author: (author.id, author.name))}

    id: int | None = Field(default=None, primary_key=True)
    name: str


class Article(Model):
    __ferro_table__ = "resource_article"
    __ferro_dtos__ = {
        "ArticleRead": Read(lambda article: (article.id, article.title)),
        "ArticleTitle": Read(lambda article: (article.title,)),
        "ArticleUpdate": Update(lambda article: (article.title,)),
        "ArticleRetenant": Update(lambda article: (article.title, article.tenant_id)),
        "ArticleReauthor": Update(lambda article: (article.title, article.author_id)),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str
    published_at: datetime
    tenant_id: int | None = None
    author_id: int | None = Field(default=None, foreign_key=Author)


class ArticleCard(ModelReader[Article]):
    id: int
    title: str
    published_at: datetime


INVALID_CURSOR = {
    "type": "https://ferro-orm.x54.sh/reference/problems/invalid-cursor/",
    "title": "Invalid cursor",
    "status": 422,
    "detail": "The after= cursor is not one this list gave out.",
}


async def _three_articles(db_url: str) -> None:
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        for day, title in enumerate(["First", "Second", "Third"], start=1):
            await Article.create(
                title=title, published_at=datetime(2026, 3, day, tzinfo=UTC)
            )


@pytest.mark.asyncio
async def test_a_resource_pages_by_key_and_its_cursor_reads_back_typed(db_url):
    await _three_articles(db_url)
    articles = Resource(Article, read=ArticleCard)
    async with ferro.engines.session():
        first = await articles.page({}, limit=2)
        rest = await articles.page({}, limit=2, after=first.next_cursor)

    assert isinstance(first, Page)
    assert [row.id for row in first.items] == [1, 2]
    assert all(type(row) is ArticleCard for row in first.items)
    assert isinstance(first.next_cursor, str)
    assert [row.id for row in rest.items] == [3]
    assert rest.next_cursor is None

    assert first.next_cursor is not None
    for token, sort in (
        (first.next_cursor, ("-title", "id")),
        ("not a cursor", ("id",)),
    ):
        with pytest.raises(Problem) as refused:
            decode_page_cursor(token, sort=sort, reader=ArticleCard)
        assert refused.value.status == 422
        assert refused.value.body() == INVALID_CURSOR

    sort = ("published_at", "id")
    position = (datetime(2026, 3, 1, 15, 0, tzinfo=UTC), 2)
    token = encode_page_cursor(sort, position)
    read_back = decode_page_cursor(token, sort=sort, reader=ArticleCard)
    assert read_back == position
    assert type(read_back[0]) is datetime


@pytest.mark.asyncio
async def test_a_page_of_every_row_has_no_next_cursor(db_url):
    await _three_articles(db_url)
    async with ferro.engines.session():
        page = await Resource(Article, read=ArticleCard).page({})
    assert [row.id for row in page.items] == [1, 2, 3]
    assert page.next_cursor is None


@pytest.mark.asyncio
async def test_get_answers_the_row_or_raises_the_not_found_problem(db_url):
    await _three_articles(db_url)
    articles = Resource(Article, read=ArticleCard)
    async with ferro.engines.session():
        row = await articles.get({}, 2)
        with pytest.raises(Problem) as missing:
            await articles.get({}, 99)
    assert (type(row), row.id, row.title) == (ArticleCard, 2, "Second")
    assert missing.value.status == 404
    assert missing.value.body() == {
        "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
        "title": "Not found",
        "status": 404,
        "detail": "No Article has the id 99.",
    }


def test_a_read_dto_of_another_model_is_refused_naming_the_models_read_dtos():
    author_card = Author.dtos()["AuthorCard"]
    with pytest.raises(TypeError) as refused:
        Resource(Article, read=author_card)
    message = str(refused.value)
    assert "AuthorCard is a read DTO of Author, not of Article" in message
    assert "ArticleRead" in message and "ArticleTitle" in message


def test_a_read_dto_without_the_primary_key_is_refused_naming_the_column():
    with pytest.raises(TypeError) as refused:
        Resource(Article, read=Article.dtos()["ArticleTitle"])
    assert "add article.id to its Read lambda" in str(refused.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 101])
async def test_a_limit_outside_1_to_100_is_refused_naming_the_range(limit):
    with pytest.raises(ValueError, match="from 1 to 100"):
        await Resource(Article, read=ArticleCard).page({}, limit=limit)


def test_a_problem_body_lists_field_only_when_set():
    plain = Problem("https://example.com/p", "Title", 400, "Detail.")
    with_field = Problem(
        "https://example.com/p", "Title", 400, "Detail.", field="title"
    )
    assert "field" not in plain.body()
    assert with_field.body()["field"] == "title"
    assert ferro.rest.problem_for(ValueError("other")) is None


class Measure(Model):
    __ferro_table__ = "resource_measure"
    __ferro_dtos__ = {
        "MeasureCard": Read(
            lambda measure: (
                measure.id,
                measure.quantity,
                measure.label,
                measure.price,
                measure.token,
                measure.day,
                measure.at,
                measure.seen_at,
            )
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    quantity: int
    label: str
    price: Decimal
    token: UUID
    day: date
    at: datetime
    seen_at: datetime | None = None


MEASURE_COLUMNS = ["quantity", "label", "price", "token", "day", "at", "seen_at"]
measures = Resource(
    Measure,
    read=Measure.dtos()["MeasureCard"],
    sorts=lambda measure: (
        measure.quantity,
        measure.label,
        measure.price,
        measure.token,
        measure.day,
        measure.at,
        measure.seen_at,
    ),
)


# The ids each sort answers, worked by hand from the rows below; `NULL` sorts last.
EXPECTED = {
    "quantity": [4, 2, 1, 3],
    "label": [2, 1, 4, 3],
    "price": [4, 2, 1, 3],
    "token": [2, 3, 1, 4],
    "day": [4, 2, 1, 3],
    "at": [4, 2, 1, 3],
    "seen_at": [4, 2, 1, 3],
    "-seen_at": [2, 4, 1, 3],
}


def _at(month: int, day: int, hour: int, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("descending", [False, True], ids=["asc", "desc"])
@pytest.mark.parametrize("column", MEASURE_COLUMNS)
async def test_a_cursor_resumes_a_sort_by_any_column_type(db_url, column, descending):
    await ferro.connect(db_url, auto_migrate=True)
    # Text order differs from value order: 9 before 10, 9.50 before 10.25.
    rows = [
        (10, "b", "10.25", 3, date(2026, 3, 10), _at(3, 10, 9), None),
        (9, "a", "9.50", 1, date(2026, 3, 9), _at(3, 9, 10), _at(3, 2, 0)),
        (100, "d", "100.00", 2, date(2026, 11, 1), _at(11, 1, 8), None),
        (-1, "c", "-0.5", 4, date(2025, 12, 31), _at(12, 31, 23, 2025), _at(3, 1, 0)),
    ]
    sort = f"-{column}" if descending else column
    async with ferro.engines.session():
        for quantity, label, price, token, day, at, seen_at in rows:
            await Measure.create(
                quantity=quantity,
                label=label,
                price=Decimal(price),
                token=UUID(int=token),
                day=day,
                at=at,
                seen_at=seen_at,
            )
        whole = await measures.page({}, sort=sort, limit=100)
        walked: list[int] = []
        after = None
        while True:
            page = await measures.page({}, sort=sort, limit=1, after=after)
            walked += [row.id for row in page.items]
            after = page.next_cursor
            if after is None:
                break
    expected = EXPECTED.get(sort, EXPECTED[column][::-1])
    assert [row.id for row in whole.items] == expected
    assert walked == expected


def test_a_resource_refuses_a_sort_or_filter_it_cannot_serve_naming_the_fix():
    class Article(Model):
        __ferro_table__ = "resource_refused_article"
        __ferro_dtos__ = {
            "ArticleCard": Read(
                lambda article: (article.id, article.title, article.likes)
            )
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str
        body: str
        likes: int
        limit: int
        token: SecretStr

    card = Article.dtos()["ArticleCard"]
    refused = {}
    for name, options in {
        "unlisted sort": {"sorts": lambda article: (article.body,)},
        "secret filter": {"filters": lambda article: (article.token,)},
        "list parameter filter": {"filters": lambda article: (article.limit,)},
        "bare sort": {"sorts": lambda article: article.likes},
        "missing column": {"filters": lambda article: (article.liks,)},
    }.items():
        with pytest.raises(TypeError) as error:
            Resource(Article, read=card, **options)
        refused[name] = str(error.value)

    assert "list article.body in ArticleCard's Read lambda" in refused["unlisted sort"]
    assert "drop article.body from sorts=" in refused["unlisted sort"]
    assert "a secret column" in refused["secret filter"]
    assert "drop article.token from filters=" in refused["secret filter"]
    assert "drop article.limit from filters=" in refused["list parameter filter"]
    assert "return a tuple of columns" in refused["bare sort"]
    assert "article.liks, which is not a column of Article" in refused["missing column"]
    assert "list article.likes if you meant it" in refused["missing column"]
    allowed = Resource(
        Article,
        read=card,
        filters=lambda article: (article.body, article.likes),
        sorts=lambda article: (article.likes,),
    )
    assert allowed.filter_columns == ("body", "likes")
    assert allowed.sort_columns == ("likes",)
    plain = Resource(Article, read=card)
    assert (plain.filter_columns, plain.sort_columns) == ((), ())


@pytest.mark.asyncio
async def test_page_refuses_a_filter_or_sort_it_does_not_take_before_any_fetch(
    db_url, statement_records
):
    await _three_articles(db_url)
    articles = Resource(
        Article,
        read=ArticleCard,
        filters=lambda article: (article.title,),
        sorts=lambda article: (article.published_at,),
    )
    statement_records.clear()
    async with ferro.engines.session():
        with pytest.raises(Problem) as unknown:
            await articles.page({}, filters={"nope": 1})
        with pytest.raises(Problem) as unsorted:
            await articles.page({}, sort="nope")
    assert unknown.value.body() == {
        "type": "https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/",
        "title": "Unknown query parameter",
        "status": 422,
        "detail": (
            "The query parameter nope is not one this list reads; it reads title, "
            "sort, limit and after. If a check of this route reads it, declare it "
            "as a query parameter of a dependency: a list leaves the query "
            "parameters its dependencies declare to them."
        ),
    }
    assert unsorted.value.body() == {
        "type": "https://ferro-orm.x54.sh/reference/problems/invalid-sort/",
        "title": "Invalid sort",
        "status": 422,
        "detail": (
            "The sort= column nope is not one this list sorts by; it sorts by "
            "published_at and id."
        ),
    }
    assert [r for r in statement_records if r.operation == "fetch"] == []


# -- update ------------------------------------------------------------------------------


class AuthorEdit(ModelUpdate[Author]):
    name: str


class ArticleReauthorDeclared(ModelUpdate[Article]):
    title: str
    author_id: int | None


ARTICLE_UPDATE = Article.dtos()["ArticleUpdate"]


@pytest.mark.parametrize(
    ("options", "named", "fix"),
    [
        (
            {"update": AuthorEdit},
            ["AuthorEdit is an update DTO of Author"],
            "Fix it: pass an update DTO of Article, one it declares (ArticleUpdate, "
            "ArticleRetenant, ArticleReauthor) or a class declared on "
            "ModelUpdate[Article].",
        ),
        (
            {"update": Article.dtos()["ArticleRetenant"], "scope": {"tenant_id": "t"}},
            ["ArticleRetenant lists tenant_id", "'t'"],
            "Fix it: leave tenant_id out of ArticleRetenant, or out of "
            "server_values= or scope=, whichever fills it.",
        ),
        (
            {
                "update": Article.dtos()["ArticleReauthor"],
                "server_values": {"author_id": "user_id"},
            },
            ["ArticleReauthor lists author_id", "'user_id'"],
            "Fix it: leave author_id out of ArticleReauthor, or out of "
            "server_values= or scope=, whichever fills it.",
        ),
        (
            {
                "update": ArticleReauthorDeclared,
                "server_values": {"author_id": "user_id"},
            },
            ["ArticleReauthorDeclared lists author_id", "'user_id'"],
            "Fix it: leave author_id out of ArticleReauthorDeclared, or out of "
            "server_values= or scope=, whichever fills it.",
        ),
        (
            {"routes": ("page", "get", "update")},
            ["'update'", "no update DTO"],
            "Fix it: pass update=, a class declared on ModelUpdate[Article], or drop "
            "'update' from routes=.",
        ),
    ],
    ids=[
        "another-models-update",
        "scope-column",
        "server-value-made",
        "server-value-declared",
        "route-without-update",
    ],
)
def test_a_resource_refuses_an_update_it_cannot_serve_naming_the_fix(
    options, named, fix
):
    with pytest.raises(TypeError) as refused:
        Resource(Article, read=ArticleCard, **options)
    message = str(refused.value)
    for name in named:
        assert name in message, message
    assert message.endswith(fix), message


def test_an_update_dto_turns_on_update_and_delete():
    articles = Resource(Article, read=ArticleCard, update=ARTICLE_UPDATE)
    assert articles.update_dto is ARTICLE_UPDATE
    assert articles.routes == frozenset({"page", "get", "update", "delete"})
    assert Resource(Article, read=ArticleCard).update_dto is None


@pytest.mark.asyncio
async def test_update_refuses_a_key_its_dto_does_not_list_before_any_fetch(
    db_url, statement_records
):
    await _three_articles(db_url)
    articles = Resource(Article, read=ArticleCard, update=ARTICLE_UPDATE)
    statement_records.clear()
    async with ferro.engines.session():
        with pytest.raises(ValidationError) as refused:
            await articles.update({}, 1, {"author_id": 3})
    [error] = refused.value.errors()
    assert (error["type"], error["loc"]) == ("extra_forbidden", ("author_id",))
    assert [r for r in statement_records if r.operation == "fetch"] == []


@pytest.mark.asyncio
async def test_update_takes_an_instance_and_refuses_a_change_the_where_would_hide(
    db_url,
):
    await _three_articles(db_url)
    kept = Resource(
        Article,
        read=ArticleCard,
        update=ARTICLE_UPDATE,
        where=lambda article: article.title != "Hidden",
    )
    async with ferro.engines.session():
        card = await kept.update({}, 1, ARTICLE_UPDATE(title="Renamed"))
        with pytest.raises(Problem) as outside:
            await kept.update({}, 2, {"title": "Hidden"})
        with pytest.raises(TypeError, match="update="):
            await Resource(Article, read=ArticleCard).update({}, 1, {"title": "x"})
        rows = await Article.select().order_by("id").all()
    assert (type(card), card.id, card.title) == (ArticleCard, 1, "Renamed")
    assert outside.value.body() == {
        "type": "https://ferro-orm.x54.sh/reference/problems/invalid-value/",
        "title": "Invalid value",
        "status": 422,
        "detail": "The changed Article is outside the rows this resource serves.",
    }
    assert [row.title for row in rows] == ["Renamed", "Second", "Third"]
