"""A list reads its own query parameters under a prefix, and every other bare name is the app's.

```text
GET /articles?filter[author_id]=1&filter[is_draft]=false&sort=-title&page[limit]=20&page[after]=eyJ...&region=east
```

A list route reads `filter[<column>]` for each column `filters=` lists, a
bare `sort`, `page[limit]` and `page[after]`. A bracketed name it does not
read, and the bare names a developer would write by habit (a filter column,
`limit`, `after`), answer the unknown-query-parameter 422. Every other bare
name reaches whatever reads it, and Ferro never looks at it.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import fastapi
import pytest
from fastapi import Depends, FastAPI, Query
from fastapi.security import APIKeyQuery
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar, Request, Response, Router
from litestar import get as litestar_get
from litestar.di import NamedDependency, Provide
from litestar.exceptions import (
    ClientException,
    ImproperlyConfiguredException,
    ValidationException,
)
from litestar.params import QueryParameter
from litestar.testing import TestClient as LitestarClient
from pydantic import BaseModel

import ferro
from ferro import Field, ManyToMany, Model, Read, Relation, Reverse, Update, engines
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter

pytestmark = [pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality")]

FRAMEWORKS = ["fastapi", "litestar"]
LEVELS = ["app", "include", "router"]
UNKNOWN = "https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/"
READS = "filter[author_id], filter[is_draft], sort, page[limit] and page[after]"


class QnAuthor(Model):
    __ferro_table__ = "qn_author"
    __ferro_dtos__ = {
        "AuthorCard": Read(lambda qn_author: (qn_author.id, qn_author.name))
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str

    articles: Relation[list["QnArticle"]] = Reverse("author_id")


class QnArticle(Model):
    __ferro_table__ = "qn_article"
    __ferro_dtos__ = {
        "ArticleCard": Read(
            lambda qn_article: (
                qn_article.id,
                qn_article.title,
                qn_article.author_id,
                qn_article.is_draft,
            )
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str
    author_id: int = Field(foreign_key=QnAuthor)
    is_draft: bool

    tags: Relation[list["QnTag"]] = Reverse("articles")


class QnTag(Model):
    __ferro_table__ = "qn_tag"
    __ferro_dtos__ = {
        "TagCard": Read(lambda qn_tag: (qn_tag.id, qn_tag.label)),
        "TagEdit": Update(lambda qn_tag: (qn_tag.label,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    label: str

    articles: Relation[list[QnArticle]] = ManyToMany(through="qn_tag_articles")


class QnShelf(Model):
    """A model whose column is named `sort`, the name of the list's sort."""

    __ferro_table__ = "qn_shelf"
    __ferro_dtos__ = {"ShelfCard": Read(lambda qn_shelf: (qn_shelf.id, qn_shelf.sort))}

    id: int | None = Field(default=None, primary_key=True)
    sort: str


articles = Resource(
    QnArticle,
    read=QnArticle.dtos()["ArticleCard"],
    filters=lambda qn_article: (qn_article.author_id, qn_article.is_draft),
    sorts=lambda qn_article: (qn_article.title,),
)
authors = Resource(QnAuthor, read=QnAuthor.dtos()["AuthorCard"])
tags = Resource(QnTag, read=QnTag.dtos()["TagCard"], update=QnTag.dtos()["TagEdit"])
shelves = Resource(
    QnShelf,
    read=QnShelf.dtos()["ShelfCard"],
    filters=lambda qn_shelf: (qn_shelf.sort,),
)

LISTS = {
    "router list": "/articles",
    "sub-route list": "/authors/1/articles",
    "membership list": "/tags/1/articles",
}


async def _seed(db_url: str) -> None:
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await QnAuthor.bulk_create([QnAuthor(name="Ada"), QnAuthor(name="Bea")])
        await QnArticle.bulk_create(
            [
                QnArticle(title="Alpha", author_id=1, is_draft=False),
                QnArticle(title="Bravo", author_id=1, is_draft=True),
                QnArticle(title="Charlie", author_id=1, is_draft=False),
                QnArticle(title="Delta", author_id=2, is_draft=False),
                QnArticle(title="Echo", author_id=1, is_draft=False),
            ]
        )
        await QnTag.bulk_create([QnTag(label="maths")])
        tag = await QnTag.get(1)
        for pk in (1, 2, 3, 4, 5):
            await tag.articles.add(await QnArticle.get(pk))
        await QnShelf.bulk_create([QnShelf(sort="a"), QnShelf(sort="b")])


def _titles(response: Any) -> list[str]:
    return [item["title"] for item in response.json()["items"]]


# -- the app's own reads ----------------------------------------------------------------

SEEN: dict[str, Any] = {}


class Paging(BaseModel):
    hint: str | None = None


def fastapi_reads(
    request: fastapi.Request,
    region: str | None = None,
    secret: Annotated[str | None, Query(include_in_schema=False)] = None,
    api_key: str | None = Depends(APIKeyQuery(name="api_key", auto_error=False)),
    sort: str | None = None,
) -> None:
    """A plain parameter, a hidden one, a raw read, a scheme and Ferro's `sort`."""
    SEEN.update(
        region=region,
        secret=secret,
        raw=request.query_params.get("raw"),
        api_key=api_key,
        sort=sort,
    )


def fastapi_reads_paging(paging: Annotated[Paging, Query()] = Paging()) -> None:
    """A query model field."""
    SEEN["hint"] = paging.hint


def _fastapi(level: str, dependency: Any = fastapi_reads) -> FastAPI:
    """The articles, authors and tags routers, under one dependency given at `level`."""
    given = [Depends(dependency)]
    if dependency is fastapi_reads:
        # FastAPI 0.128 fills a query model only in a dependency of its own.
        given.append(Depends(fastapi_reads_paging))
    mine = given if level == "router" else None
    articles_router = FastAPIRouter(articles, prefix="/articles", dependencies=mine)
    authors_router = FastAPIRouter(
        authors,
        prefix="/authors",
        dependencies=mine,
        children={"articles": articles_router},
    )
    tags_router = FastAPIRouter(
        tags, prefix="/tags", dependencies=mine, children={"articles": articles_router}
    )
    app = FastAPI(dependencies=given if level == "app" else None)
    for router in (articles_router, authors_router, tags_router):
        app.include_router(router, dependencies=given if level == "include" else None)
    install(app)
    return app


async def litestar_reads(
    request: Request[Any, Any, Any],
    region: Annotated[str | None, QueryParameter()] = None,
    secret: Annotated[str | None, QueryParameter(include_in_schema=False)] = None,
    sort: Annotated[str | None, QueryParameter()] = None,
) -> bool:
    """A plain parameter, a hidden one, a raw read and Ferro's `sort`."""
    SEEN.update(
        region=region, secret=secret, raw=request.query_params.get("raw"), sort=sort
    )
    return True


async def litestar_context(reads: NamedDependency[bool]) -> dict[str, Any]:
    return {}


def raw_guard(connection: Any, _: Any) -> None:
    """A guard that reads the query string itself."""
    SEEN["guarded"] = connection.query_params.get("raw")


def _litestar(level: str, dependency: Any = litestar_reads) -> Litestar:
    """The articles, authors and tags routers, whose context takes one dependency given at `level`."""
    given = {"reads": Provide(dependency)}
    mine = given if level == "router" else None
    options: dict[str, Any] = {"context": litestar_context, "guards": [raw_guard]}
    articles_router = LitestarRouter(
        articles, path="/articles", dependencies=mine, **options
    )
    authors_router = LitestarRouter(
        authors,
        path="/authors",
        dependencies=mine,
        children={"articles": articles_router},
        **options,
    )
    tags_router = LitestarRouter(
        tags,
        path="/tags",
        dependencies=mine,
        children={"articles": articles_router},
        **options,
    )
    included = Router(
        path="/",
        route_handlers=[articles_router, authors_router, tags_router],
        dependencies=given if level == "include" else None,
    )
    return Litestar(
        [included],
        dependencies=given if level == "app" else None,
        plugins=[FerroPlugin()],
    )


@contextmanager
def _client(framework: str, level: str = "router", **app: Any) -> Iterator[Any]:
    if framework == "fastapi":
        with FastAPIClient(_fastapi(level, **app)) as client:
            yield client
    else:
        with LitestarClient(app=_litestar(level, **app)) as client:
            yield client


# -- the wish URL -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_the_wish_url_answers_a_typed_page_and_its_next(db_url, framework):
    await _seed(db_url)
    wish = (
        "/articles?filter[author_id]=1&filter[is_draft]=false&sort=-title"
        "&page[limit]=2&region=east"
    )
    with _client(framework) as client:
        first = client.get(wish)
        second = client.get(f"{wish}&page[after]={first.json()['next_cursor']}")
    assert first.status_code == 200, first.text
    assert _titles(first) == ["Echo", "Charlie"]
    assert first.json()["items"][0] == {
        "id": 5,
        "title": "Echo",
        "author_id": 1,
        "is_draft": False,
    }
    assert second.status_code == 200, second.text
    assert _titles(second) == ["Alpha"]
    assert second.json()["next_cursor"] is None


# -- every other bare name is the app's -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("listed", list(LISTS))
@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_every_dependency_reading_a_bare_name_receives_it_at_every_level(
    db_url, framework, level, listed
):
    await _seed(db_url)
    SEEN.clear()
    sent = {
        "region": "east",
        "hint": "h",
        "secret": "s",
        "raw": "r",
        "api_key": "k",
        "sort": "-title",
    }
    with _client(framework, level) as client:
        response = client.get(LISTS[listed], params=sent)
    assert response.status_code == 200, response.text
    assert _titles(response)[0] == "Echo"
    if framework == "fastapi":
        assert SEEN == sent
    else:
        # Litestar has no query models or query-located security schemes.
        assert SEEN == {
            "region": "east",
            "secret": "s",
            "raw": "r",
            "sort": "-title",
            "guarded": "r",
        }


def fastapi_reads_author_id(author_id: str | None = None) -> None:
    """A dependency that reads the bare name of a filter column."""
    SEEN["author_id"] = author_id


async def litestar_reads_author_id(
    author_id: Annotated[str | None, QueryParameter()] = None,
) -> bool:
    SEEN["author_id"] = author_id
    return True


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_dependency_reading_a_filter_columns_bare_name_starts_and_reads_it(
    db_url, framework, level
):
    """No startup check: the bare name reaches the dependency, and `filter[...]` filters."""
    await _seed(db_url)
    dependency = (
        fastapi_reads_author_id if framework == "fastapi" else litestar_reads_author_id
    )
    SEEN.clear()
    with _client(framework, level, dependency=dependency) as client:
        one = client.get("/articles/1", params={"author_id": "7"})
        on_item = dict(SEEN)
        filtered = client.get("/articles", params={"filter[author_id]": "2"})
        SEEN.clear()
        bare = client.get("/articles", params={"author_id": "7"})
    assert one.status_code == 200, one.text
    assert on_item["author_id"] == "7"
    assert filtered.status_code == 200, filtered.text
    assert _titles(filtered) == ["Delta"]
    # The dependency ran, and the list claims the filter column's bare name.
    assert SEEN["author_id"] == "7"
    assert bare.status_code == 422, bare.text
    assert "Send it as filter[author_id]" in bare.json()["detail"]


# -- the names a list refuses -----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize(
    "name",
    ["filtr[author_id]", "page[size]", "filter[nope]", "filter[title]", "ids[]"],
)
@pytest.mark.parametrize("listed", list(LISTS))
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_bracketed_name_the_list_does_not_read_is_refused_before_any_statement(
    db_url, framework, listed, name, statement_records
):
    await _seed(db_url)
    with _client(framework) as client:
        statement_records.clear()
        response = client.get(LISTS[listed], params={name: "1", "region": "east"})
    assert response.status_code == 422, response.text
    assert response.json() == {
        "type": UNKNOWN,
        "title": "Unknown query parameter",
        "status": 422,
        "detail": (
            f"The query parameter {name} is not one this list reads; it reads "
            f"{READS}. A list claims every query parameter whose name holds a "
            f"bracket: if the app reads {name} itself, rename it without brackets."
        ),
    }
    assert [record.sql for record in statement_records] == []


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize(
    ("name", "spelling"),
    [
        ("author_id", "filter[author_id]"),
        ("limit", "page[limit]"),
        ("after", "page[after]"),
    ],
)
@pytest.mark.parametrize("listed", list(LISTS))
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_bare_name_written_by_habit_is_refused_naming_its_spelling(
    db_url, framework, listed, name, spelling, statement_records
):
    await _seed(db_url)
    with _client(framework) as client:
        cursor = client.get("/articles", params={"page[limit]": 1}).json()[
            "next_cursor"
        ]
        value = {"author_id": "2", "limit": "1", "after": cursor}[name]
        statement_records.clear()
        response = client.get(LISTS[listed], params={name: value})
    assert response.status_code == 422, response.text
    assert response.json() == {
        "type": UNKNOWN,
        "title": "Unknown query parameter",
        "status": 422,
        "detail": (
            f"The query parameter {name} is not one this list reads; it reads "
            f"{READS}. Send it as {spelling}; if the app reads {name} itself, "
            f"rename it, since a list claims its filter columns, limit and after "
            f"as bare names."
        ),
    }
    assert [record.sql for record in statement_records] == []


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize(
    "name", ["page[limit]", "filter[author_id]", "filter[is_draft]"]
)
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_bad_value_is_the_frameworks_own_answer_naming_what_the_client_sent(
    db_url, framework, name
):
    await _seed(db_url)
    value = {
        "page[limit]": "500",
        "filter[author_id]": "abc",
        "filter[is_draft]": "maybe",
    }
    with _client(framework) as client:
        response = client.get("/articles", params={name: value[name]})
    if framework == "fastapi":
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["query", name]
    else:
        assert response.status_code == 400, response.text
        assert response.headers["content-type"] == "application/json"
        body = response.json()
        assert body["status_code"] == 400
        assert body["detail"].startswith("Validation failed for GET ")
        assert [entry["key"] for entry in body["extra"]] == [name]
        assert body["extra"][0]["source"] == "query"


def own_400(request: Request[Any, Any, Any], error: Any) -> Response[Any]:
    """The app's own answer to a 400, shaped its own way."""
    keys = [entry.get("key") for entry in error.extra or []]
    return Response(
        {"own": keys}, status_code=400, media_type="application/vnd.own+json"
    )


@litestar_get("/plain", sync_to_thread=False)
def plain(limit: Annotated[int, QueryParameter(le=100)] = 1) -> None:
    """A route Ferro does not build, whose 400 Ferro leaves alone."""


def refuse_on_header(connection: Any, _: Any) -> None:
    """A guard that answers a 400 of its own, not a validation error."""
    if connection.headers.get("x-refuse"):
        raise ClientException(detail="refused")


def _litestar_with_own_400(where: str) -> Litestar:
    """The articles router in an app that answers a 400 itself, at `where`."""
    routers: list[Any] = [
        LitestarRouter(articles, path="/articles", guards=[refuse_on_header]),
        plain,
    ]
    if where == "router ValidationException":
        routers = [
            Router(
                "/",
                route_handlers=routers,
                exception_handlers={ValidationException: own_400},
            )
        ]
    handlers = {
        "app 400": {400: own_400},
        "app ValidationException": {ValidationException: own_400},
    }.get(where, {})
    return Litestar(routers, plugins=[FerroPlugin()], exception_handlers=handlers)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize(
    "where", ["app 400", "router ValidationException", "app ValidationException"]
)
async def test_an_apps_own_400_handler_shapes_the_answer_keyed_by_the_name_sent(
    db_url, where
):
    await _seed(db_url)
    with LitestarClient(app=_litestar_with_own_400(where)) as client:
        answers = {
            name: client.get("/articles", params={name: value})
            for name, value in (("page[limit]", "500"), ("filter[author_id]", "abc"))
        }
        untouched = client.get("/plain", params={"limit": "500"})
        guarded = client.get("/articles", headers={"x-refuse": "1"})
    for name, response in answers.items():
        assert response.status_code == 400, response.text
        assert response.headers["content-type"] == "application/vnd.own+json"
        assert response.json() == {"own": [name]}
    assert untouched.status_code == 400, untouched.text
    assert untouched.json() == {"own": ["limit"]}
    # Any other 400 reaches the handler the app's layers pick, or Litestar's own.
    assert guarded.status_code == 400, guarded.text
    if where == "app 400":
        assert guarded.json() == {"own": []}
    else:
        assert guarded.json() == {"status_code": 400, "detail": "refused"}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_a_made_up_cursor_answers_the_invalid_cursor_problem_naming_page_after(
    db_url,
):
    await _seed(db_url)
    with _client("fastapi") as client:
        response = client.get("/articles", params={"page[after]": "not-a-cursor"})
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == (
        "The page[after] cursor is not one this list gave out."
    )


# -- a dependency reading one of Ferro's names as another type --------------------------


def fastapi_reads_sort_as_int(sort: int | None = None) -> None:
    """A dependency that reads Ferro's `sort` as another type."""


async def litestar_reads_sort_as_int(
    sort: Annotated[int | None, QueryParameter()] = None,
) -> bool:
    return True


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_a_fastapi_dependency_reading_sort_as_another_type_refuses_each_request(
    db_url,
):
    await _seed(db_url)
    with _client("fastapi", dependency=fastapi_reads_sort_as_int) as client:
        response = client.get("/articles", params={"sort": "-title"})
    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert (error["loc"], error["type"]) == (["query", "sort"], "int_parsing")


def test_a_litestar_dependency_reading_sort_as_another_type_stops_the_app():
    with pytest.raises(BaseException) as info:
        with LitestarClient(
            app=_litestar("router", dependency=litestar_reads_sort_as_int)
        ):
            pass
    error = info.value
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    assert isinstance(error, ImproperlyConfiguredException), repr(error)
    assert "multiple parameters named 'sort' with different types" in str(error)


# -- a filter column named like one of the list's bare names ----------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_filter_column_named_sort_filters_under_its_bracket_and_sort_sorts(
    db_url, framework
):
    await _seed(db_url)
    if framework == "fastapi":
        app: Any = FastAPI()
        app.include_router(FastAPIRouter(shelves, prefix="/shelves"))
        install(app)
        client: Any = FastAPIClient(app)
    else:
        client = LitestarClient(
            app=Litestar(
                [LitestarRouter(shelves, path="/shelves")], plugins=[FerroPlugin()]
            )
        )
    with client:
        filtered = client.get("/shelves", params={"filter[sort]": "a"})
        sorted_ = client.get("/shelves", params={"sort": "-id"})
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["items"] == [{"id": 1, "sort": "a"}]
    assert sorted_.status_code == 200, sorted_.text
    assert [item["id"] for item in sorted_.json()["items"]] == [2, 1]


# -- the OpenAPI document ---------------------------------------------------------------


def fastapi_reads_sort(sort: str | None = None) -> None:
    """A dependency that reads Ferro's own `sort`, as the same type."""


async def litestar_reads_sort(
    sort: Annotated[str | None, QueryParameter()] = None,
) -> bool:
    return True


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_the_document_lists_one_query_parameter_per_name(framework):
    if framework == "fastapi":
        app: Any = _fastapi("app", dependency=fastapi_reads_sort)
        client: Any = FastAPIClient(app)
        path = "/openapi.json"
    else:
        client = LitestarClient(app=_litestar("app", dependency=litestar_reads_sort))
        path = "/schema/openapi.json"
    with client:
        document = client.get(path).json()
    queried = [
        parameter
        for parameter in document["paths"]["/articles"]["get"]["parameters"]
        if parameter["in"] == "query"
    ]
    names = [parameter["name"] for parameter in queried]
    assert sorted(names) == sorted(
        ["filter[author_id]", "filter[is_draft]", "sort", "page[limit]", "page[after]"]
    )
    limit = next(p for p in queried if p["name"] == "page[limit]")
    schema = limit["schema"]
    assert (schema["minimum"], schema["maximum"], schema["default"]) == (1, 100, 50)
