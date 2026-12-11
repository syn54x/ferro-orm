"""One resource served by a FastAPI router and a Litestar router, answering alike.

```python
articles = Resource(Article, read=ArticleWithAuthor)
app.include_router(FastAPIRouter(articles, prefix="/articles"))  # then install(app)
app = Litestar([LitestarRouter(articles, path="/articles")], plugins=[FerroPlugin()])
```

Each request runs against both apps, and every status, content type and body
is compared between them as well as with what the request should answer.
"""

import asyncio
import datetime
import enum
import logging
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar
from litestar.connection import ASGIConnection
from litestar.exceptions import NotAuthorizedException
from litestar.handlers.base import BaseRouteHandler
from litestar.middleware import ASGIMiddleware
from litestar.testing import TestClient as LitestarClient
from pydantic import model_validator

import ferro
from ferro import (
    Field,
    Forward,
    Model,
    Read,
    Relation,
    Update,
    Write,
    engines,
    transaction,
)
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
import ferro.rest.litestar as litestar_piece
from ferro.rest.litestar import FerroPlugin, LitestarRouter
from tests._pg_lock_wait import named_url, until_a_backend_waits_on_a_lock
from tests import test_rest_writes as writes

# The writes' models, imported by name so the registry keeps them for this module.
from tests.test_rest_writes import Article as WrittenArticle  # noqa: F401
from tests.test_rest_writes import Author as WrittenAuthor  # noqa: F401

pytestmark = pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality")

FRAMEWORKS = ["fastapi", "litestar"]


class Author(Model):
    __ferro_table__ = "router_author"
    __ferro_dtos__ = {"AuthorCard": Read(lambda author: (author.id, author.name))}

    id: int | None = Field(default=None, primary_key=True)
    name: str


class Article(Model):
    __ferro_table__ = "router_article"
    __ferro_dtos__ = {
        "ArticleWithAuthor": Read(
            lambda article: (article.id, article.title), nested={"author": "AuthorCard"}
        ),
        "ArticleCreate": Write(lambda article: (article.title, article.author_id)),
        "ArticleUpdate": Update(lambda article: (article.title, article.slug)),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=120)
    slug: str | None = Field(default=None, unique=True)
    tenant_id: int | None = None
    author_id: int | None = Field(default=None, foreign_key=Author)

    author: Relation[Author | None] = Forward("author_id")


articles = Resource(Article, read=Article.dtos()["ArticleWithAuthor"])

ADA = {"id": 1, "name": "Ada Lovelace"}
GRACE = {"id": 2, "name": "Grace Hopper"}
NOT_FOUND = {
    "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
    "title": "Not found",
    "status": 404,
    "detail": "No Article has the id 99.",
}
INVALID_CURSOR = {
    "type": "https://ferro-orm.x54.sh/reference/problems/invalid-cursor/",
    "title": "Invalid cursor",
    "status": 422,
    "detail": "The after= cursor is not one this list gave out.",
}


def _article(pk: int, author: dict[str, Any] | None) -> dict[str, Any]:
    return {"id": pk, "title": f"Article {pk}", "author": author}


def no_robots_dependency(x_robot: str | None = Header(default=None)) -> None:
    if x_robot == "yes":
        raise HTTPException(403, "no robots")


def no_robots_guard(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if connection.headers.get("x-robot") == "yes":
        raise NotAuthorizedException("no robots")


def _fastapi(
    *,
    registered: bool = True,
    session: Any = None,
    resource: Resource[Any] = articles,
    **router: Any,
) -> FastAPI:
    app = FastAPI(dependencies=[Depends(session)] if session else [])
    app.include_router(FastAPIRouter(resource, prefix="/articles", **router))
    if registered:
        install(app)
    return app


def _litestar(
    *,
    registered: bool = True,
    middleware: Any = None,
    resource: Resource[Any] = articles,
    **router: Any,
) -> Litestar:
    return Litestar(
        [LitestarRouter(resource, path="/articles", **router)],
        plugins=[FerroPlugin()] if registered else [],
        middleware=[middleware] if middleware else [],
    )


@contextmanager
def _client(
    framework: str, *, raise_server_exceptions: bool = False, **app: Any
) -> Iterator[Any]:
    if framework == "fastapi":
        with FastAPIClient(
            _fastapi(**app), raise_server_exceptions=raise_server_exceptions
        ) as client:
            yield client
    else:
        with LitestarClient(app=_litestar(**app)) as client:
            yield client


async def _seed(db_url: str, count: int = 4) -> None:
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Author.create(name=ADA["name"])
        await Author.create(name=GRACE["name"])
        await Article.bulk_create(
            [
                Article(title=f"Article {pk}", author_id={1: 1, 2: 2}.get(pk))
                for pk in range(1, count + 1)
            ]
        )


def _answer(response: Any) -> tuple[int, str, Any]:
    return (
        response.status_code,
        response.headers["content-type"].split(";")[0],
        response.json(),
    )


def _fetches(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [record for record in records if record.operation == "fetch"]


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_one_request_table_answers_alike_on_both_frameworks(db_url):
    await _seed(db_url)
    answers: dict[str, list[tuple[int, str, Any]]] = {}
    for framework in FRAMEWORKS:
        with _client(framework) as client:
            every = client.get("/articles")
            first = client.get("/articles", params={"limit": 2})
            cursor = first.json()["next_cursor"]
            rest = client.get("/articles", params={"limit": 2, "after": cursor})
            one = client.get("/articles/1")
            missing = client.get("/articles/99")
            bad_cursor = client.get("/articles", params={"after": "not-a-cursor"})
        answers[framework] = [
            _answer(r) for r in (every, first, rest, one, missing, bad_cursor)
        ]

    assert answers["fastapi"] == answers["litestar"]
    every, first, rest, one, missing, bad_cursor = answers["fastapi"]
    json = "application/json"
    problem = "application/problem+json"
    assert every == (
        200,
        json,
        {
            "items": [
                _article(1, ADA),
                _article(2, GRACE),
                _article(3, None),
                _article(4, None),
            ],
            "next_cursor": None,
        },
    )
    assert first[:2] == (200, json)
    assert first[2]["items"] == [_article(1, ADA), _article(2, GRACE)]
    assert isinstance(first[2]["next_cursor"], str)
    assert rest == (
        200,
        json,
        {"items": [_article(3, None), _article(4, None)], "next_cursor": None},
    )
    assert one == (200, json, _article(1, ADA))
    assert missing == (404, problem, NOT_FOUND)
    assert bad_cursor == (422, problem, INVALID_CURSOR)


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_list_answers_50_rows_by_default(db_url, framework):
    await _seed(db_url, count=51)
    with _client(framework) as client:
        page = client.get("/articles").json()
    assert [item["id"] for item in page["items"]] == list(range(1, 51))
    assert isinstance(page["next_cursor"], str)


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize("limit", [101, 0])
async def test_a_limit_out_of_range_is_the_frameworks_own_answer_and_reads_nothing(
    db_url, framework, limit, statement_records
):
    await _seed(db_url)
    statement_records.clear()
    with _client(framework) as client:
        response = client.get("/articles", params={"limit": limit})
    if framework == "fastapi":
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["query", "limit"]
    else:
        assert response.status_code == 400
        assert response.json()["extra"][0]["key"] == "limit"
    assert _fetches(statement_records) == []


def _dangling_references(document: dict[str, Any]) -> list[str]:
    """Each `$ref` anywhere in the document that names no component schema."""
    schemas = document.get("components", {}).get("schemas", {})
    dangling: list[str] = []
    stack: list[Any] = [document]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            ref = node.get("$ref")
            if (
                isinstance(ref, str)
                and ref.removeprefix("#/components/schemas/") not in schemas
            ):
                dangling.append(ref)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return dangling


@pytest.mark.parametrize(
    "responses",
    [
        {},
        {"4XX": {"description": "Client error"}},
        {"default": {"description": "Any"}},
        {422: {"description": "Refused"}},
    ],
    ids=["none", "4XX", "default", "422"],
)
@pytest.mark.parametrize(
    "registered", [True, False], ids=["installed", "not-installed"]
)
def test_every_reference_in_a_fastapi_routers_document_resolves(responses, registered):
    app = _fastapi(registered=registered, responses=responses)
    document = app.openapi()
    assert _dangling_references(document) == []
    content = document["paths"]["/articles"]["get"]["responses"]["422"]["content"]
    assert set(content) == {"application/problem+json", "application/json"}
    assert content["application/json"]["schema"] == {
        "$ref": "#/components/schemas/HTTPValidationError"
    }
    with FastAPIClient(app, raise_server_exceptions=False) as client:
        refused = client.get("/articles", params={"limit": 101})
    assert (refused.status_code, refused.headers["content-type"]) == (
        422,
        "application/json",
    )
    assert set(refused.json()) == {"detail"}


@pytest.mark.parametrize(
    "registered", [True, False], ids=["installed", "not-installed"]
)
def test_a_fastapi_routers_validation_components_are_fastapis_own(registered):
    control = FastAPI()

    @control.get("/control")
    async def with_a_query(limit: int = 50) -> None:
        return None

    own = control.openapi()["components"]["schemas"]
    for responses in ({}, {"4XX": {"description": "Client error"}}):
        app = _fastapi(registered=registered, responses=responses)
        schemas = app.openapi()["components"]["schemas"]
        for name in ("HTTPValidationError", "ValidationError"):
            assert schemas[name] == own[name]
        # Neither a second copy under another name nor a renamed one of FastAPI's.
        assert sorted(n for n in schemas if "ValidationError" in n) == [
            "HTTPValidationError",
            "ValidationError",
        ]


def test_a_fastapi_router_passes_its_keywords_through_and_documents_its_problems():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        # Litestar warns this on its own first import under Python 3.14.
        warnings.filterwarnings("ignore", "Core Pydantic V1 functionality")
        app = _fastapi(tags=["articles"], dependencies=[Depends(no_robots_dependency)])
        document = app.openapi()
    paths = document["paths"]
    assert set(paths) == {"/articles", "/articles/{id}"}
    assert paths["/articles"]["get"]["tags"] == ["articles"]
    assert paths["/articles/{id}"]["get"]["tags"] == ["articles"]
    got = paths["/articles/{id}"]["get"]["responses"]["404"]["content"]
    assert list(got) == ["application/problem+json"]
    # The list's 422 is the invalid-cursor problem or FastAPI's own validation
    # body, documented as FastAPI documents it on a route that declares no 422.
    control = FastAPI()

    @control.get("/control")
    async def with_a_query(limit: int = 50) -> None:
        return None

    own = control.openapi()["paths"]["/control"]["get"]["responses"]["422"]
    content = paths["/articles"]["get"]["responses"]["422"]["content"]
    assert list(content) == ["application/problem+json", "application/json"]
    assert content["application/json"] == own["content"]["application/json"]
    assert own["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/HTTPValidationError"
    }
    assert "HTTPValidationError" in document["components"]["schemas"]


@pytest.mark.asyncio
async def test_a_fastapi_routers_dependency_refuses_a_request_before_it_reads(
    db_url, statement_records
):
    await _seed(db_url)
    statement_records.clear()
    app = _fastapi(dependencies=[Depends(no_robots_dependency)])
    with FastAPIClient(app) as client:
        refused = [
            client.get(path, headers={"x-robot": "yes"})
            for path in ("/articles", "/articles/1")
        ]
    assert [(r.status_code, r.json()) for r in refused] == [
        (403, {"detail": "no robots"})
    ] * 2
    assert _fetches(statement_records) == []


def test_a_litestar_router_passes_its_keywords_through_and_documents_its_problems():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        # Litestar warns this on its own first import under Python 3.14.
        warnings.filterwarnings("ignore", "Core Pydantic V1 functionality")
        router = LitestarRouter(articles, path="/articles", guards=[no_robots_guard])
        app = Litestar([router], plugins=[FerroPlugin()])
        document = app.openapi_schema.to_schema()
    assert router.path == "/articles"
    assert router.resource is articles
    paths = document["paths"]
    assert set(paths) == {"/articles", "/articles/{id}"}
    for path, status in (("/articles", "422"), ("/articles/{id}", "404")):
        content = paths[path]["get"]["responses"][status]["content"]
        assert list(content) == ["application/problem+json"]


@pytest.mark.asyncio
async def test_a_litestar_routers_guard_refuses_a_request_before_it_reads(
    db_url, statement_records
):
    await _seed(db_url)
    statement_records.clear()
    with _client("litestar", guards=[no_robots_guard]) as client:
        refused = [
            client.get(path, headers={"x-robot": "yes"})
            for path in ("/articles", "/articles/1")
        ]
    assert [r.status_code for r in refused] == [401, 401]
    assert _fetches(statement_records) == []


class _RolledBack(Exception):
    """Ends a request's transaction without committing it."""


@contextmanager
def _session_app(framework: str) -> Iterator[Any]:
    """An app whose own per-request session saves article 5 in a transaction it never commits."""

    async def unsaved() -> None:
        await Article.create(id=5, title="Article 5")

    if framework == "fastapi":

        async def session():
            async with engines.session():
                try:
                    async with transaction():
                        await unsaved()
                        yield
                        raise _RolledBack
                except _RolledBack:
                    pass

        with _client(framework, session=session) as client:
            yield client
    else:

        class Session(ASGIMiddleware):
            async def handle(self, scope, receive, send, next_app) -> None:
                async with engines.session():
                    try:
                        async with transaction():
                            await unsaved()
                            await next_app(scope, receive, send)
                            raise _RolledBack
                    except _RolledBack:
                        pass

        with _client(framework, middleware=Session()) as client:
            yield client


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_route_reads_in_the_apps_own_session(db_url, framework):
    await _seed(db_url)
    with _session_app(framework) as client:
        listed = client.get("/articles")
        one = client.get("/articles/5")
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]] == [1, 2, 3, 4, 5]
    assert one.status_code == 200, one.text
    assert one.json() == _article(5, None)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_route_without_a_session_opens_its_own_and_no_transaction(
    db_url, framework, statement_records
):
    await _seed(db_url)
    statement_records.clear()
    with _client(framework) as client:
        statuses = [
            client.get(path).status_code for path in ("/articles", "/articles/1")
        ]
    assert statuses == [200, 200]
    operations = [record.operation for record in statement_records]
    assert "fetch" in operations
    assert "transaction" not in operations


@contextmanager
def _logged() -> Iterator[list[logging.LogRecord]]:
    """The records `ferro.rest` logs at ERROR; Litestar resets the root handlers at startup."""
    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("ferro.rest")
    keep = Keep(logging.ERROR)
    logger.addHandler(keep)
    try:
        yield records
    finally:
        logger.removeHandler(keep)


@pytest.mark.asyncio
async def test_without_the_registration_a_missing_row_is_a_500_naming_it(db_url):
    await _seed(db_url)
    with FastAPIClient(_fastapi(registered=False)) as client:
        with pytest.raises(RuntimeError, match=r"ferro\.rest\.fastapi\.install\(app\)"):
            client.get("/articles/99")
    with _logged() as records, _client("litestar", registered=False) as client:
        response = client.get("/articles/99")
    assert response.status_code == 500
    [record] = records
    assert record.levelno == logging.ERROR
    assert "Litestar(..., plugins=[FerroPlugin()])" in record.getMessage()


def test_each_router_keeps_its_resource():
    assert FastAPIRouter(articles, prefix="/articles").resource is articles
    assert LitestarRouter(articles, path="/articles").resource is articles


class Color(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


@pytest.mark.backend_matrix
@pytest.mark.asyncio
async def test_a_litestar_router_serves_a_key_typed_as_a_subclass_of_a_path_type(
    db_url,
):
    class Paint(Model):
        __ferro_table__ = "router_paint"
        __ferro_dtos__ = {"PaintCard": Read(lambda paint: (paint.color, paint.name))}

        color: Color = Field(primary_key=True)
        name: str

    paints = Resource(Paint, read=Paint.dtos()["PaintCard"])
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Paint.create(color=Color.RED, name="Signal red")
    app = Litestar([LitestarRouter(paints, path="/paints")], plugins=[FerroPlugin()])
    with LitestarClient(app=app) as client:
        found = client.get("/paints/red")
        unknown = client.get("/paints/green")
    assert (found.status_code, found.json()) == (
        200,
        {"color": "red", "name": "Signal red"},
    )
    assert unknown.status_code == 400


@pytest.mark.parametrize(
    ("key_type", "path_type"),
    [
        (datetime.datetime, "datetime"),
        (datetime.date, "date"),
        (Color, "str"),
        (enum.IntEnum("Rank", {"FIRST": 1}), "int"),
        (bytes, None),
        (int | str, None),
    ],
    ids=["datetime-not-date", "date", "str-enum", "int-enum", "bytes", "union"],
)
def test_a_key_type_is_matched_to_the_first_path_type_it_is_or_subclasses(
    key_type, path_type
):
    assert litestar_piece._path_type(key_type) == path_type


def test_a_litestar_router_refuses_a_key_no_path_parameter_takes_naming_the_types():
    class Blob(Model):
        __ferro_table__ = "router_blob"
        __ferro_dtos__ = {"BlobCard": Read(lambda blob: (blob.key, blob.label))}

        key: bytes = Field(primary_key=True)
        label: str

    with pytest.raises(TypeError) as refused:
        LitestarRouter(Resource(Blob, read=Blob.dtos()["BlobCard"]), path="/blobs")
    assert str(refused.value) == (
        "LitestarRouter cannot serve Blob: its primary key Blob.key is typed bytes, "
        "which no Litestar path parameter takes. Type the key as one of these or a "
        "subclass of one: int, str, float, UUID, Decimal, datetime, date, time, "
        "timedelta."
    )


class RankedArticle(Model):
    __ferro_table__ = "router_ranked_article"
    __ferro_dtos__ = {
        "RankedCard": Read(
            lambda ranked_article: (
                ranked_article.id,
                ranked_article.title,
                ranked_article.likes,
                ranked_article.published_at,
            )
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str
    likes: int
    published_at: datetime.date
    status: str
    author_id: int


ranked = Resource(
    RankedArticle,
    read=RankedArticle.dtos()["RankedCard"],
    filters=lambda ranked_article: (ranked_article.status, ranked_article.author_id),
    sorts=lambda ranked_article: (ranked_article.likes, ranked_article.published_at),
)

# id: (likes, day of March, status, author_id)
RANKED = {
    1: (5, 3, "published", 1),
    2: (9, 1, "draft", 1),
    3: (5, 1, "published", 2),
    4: (9, 2, "published", 1),
    5: (2, 4, "published", 1),
    6: (5, 3, "draft", 2),
}


async def _seed_ranked(db_url: str) -> None:
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await RankedArticle.bulk_create(
            [
                RankedArticle(
                    id=pk,
                    title=f"Ranked {pk}",
                    likes=likes,
                    published_at=datetime.date(2026, 3, day),
                    status=status,
                    author_id=author_id,
                )
                for pk, (likes, day, status, author_id) in RANKED.items()
            ]
        )


@contextmanager
def _ranked_client(framework: str) -> Iterator[Any]:
    if framework == "fastapi":
        app = FastAPI()
        app.include_router(FastAPIRouter(ranked, prefix="/articles"))
        install(app)
        with FastAPIClient(app, raise_server_exceptions=False) as client:
            yield client
    else:
        app = Litestar(
            [LitestarRouter(ranked, path="/articles")], plugins=[FerroPlugin()]
        )
        with LitestarClient(app=app) as client:
            yield client


def _walk(client: Any, params: dict[str, Any]) -> list[int]:
    """Every id a list answers, following `next_cursor` until it is `null`."""
    ids: list[int] = []
    after = None
    while True:
        page = client.get(
            "/articles", params={**params, **({"after": after} if after else {})}
        )
        assert page.status_code == 200, page.text
        ids += [item["id"] for item in page.json()["items"]]
        after = page.json()["next_cursor"]
        if after is None:
            return ids


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_a_list_sorts_filters_and_pages_alike_on_both_frameworks(db_url):
    await _seed_ranked(db_url)
    answers: dict[str, list[Any]] = {}
    for framework in FRAMEWORKS:
        with _ranked_client(framework) as client:
            answers[framework] = [
                _answer(
                    client.get("/articles", params={"sort": "-likes,published_at"})
                ),
                _walk(client, {"sort": "-likes,published_at", "limit": 2}),
                _walk(client, {"status": "published", "author_id": 1, "limit": 1}),
                _answer(client.get("/articles", params={"sort": "-id"})),
            ]
    assert answers["fastapi"] == answers["litestar"]
    by_likes, walked, filtered, by_key_descending = answers["fastapi"]
    assert by_likes[:2] == (200, "application/json")
    assert [item["id"] for item in by_likes[2]["items"]] == [2, 4, 3, 1, 6, 5]
    assert by_likes[2]["next_cursor"] is None
    assert walked == [2, 4, 3, 1, 6, 5]
    assert filtered == [1, 4, 5]
    assert by_key_descending[:2] == (200, "application/json")
    assert [item["id"] for item in by_key_descending[2]["items"]] == [6, 5, 4, 3, 2, 1]


INVALID_SORT = {
    "type": "https://ferro-orm.x54.sh/reference/problems/invalid-sort/",
    "title": "Invalid sort",
    "status": 422,
    "detail": (
        "The sort= column nope is not one this list sorts by; it sorts by likes, "
        "published_at and id."
    ),
}
UNKNOWN_QUERY_PARAMETER = {
    "type": "https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/",
    "title": "Unknown query parameter",
    "status": 422,
    "detail": (
        "The query parameter stauts is not one this list reads; it reads status, "
        "author_id, sort, limit and after."
    ),
}
# Litestar's list adds the fix for a parameter a guard reads, which it cannot see.
LITESTAR_UNKNOWN_QUERY_PARAMETER = {
    **UNKNOWN_QUERY_PARAMETER,
    "detail": UNKNOWN_QUERY_PARAMETER["detail"]
    + (
        " If a guard of this route reads it, move that check into a dependency "
        "the router's context= function takes: a list leaves the query parameters "
        "its dependencies read to them, and cannot see a guard's."
    ),
}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_list_refuses_a_sort_parameter_or_cursor_it_does_not_take(
    db_url, framework, statement_records
):
    await _seed_ranked(db_url)
    problem = "application/problem+json"
    with _ranked_client(framework) as client:
        by_likes = client.get("/articles", params={"sort": "-likes", "limit": 1})
        by_key = client.get("/articles", params={"limit": 1})
        statement_records.clear()
        other_sort = [
            client.get("/articles", params={"sort": sort, "after": cursor})
            for sort, cursor in (
                ("likes", by_likes.json()["next_cursor"]),
                ("-likes", by_key.json()["next_cursor"]),
            )
        ]
        nope = client.get("/articles", params={"sort": "nope"})
        bad_sorts = [
            client.get("/articles", params={"sort": sort})
            for sort in ("likes,likes", "", "likes,")
        ]
        typo = client.get("/articles", params={"stauts": "published"})
        wrong_type = client.get("/articles", params={"author_id": "abc"})
        fetches = _fetches(statement_records)

    assert [_answer(r) for r in other_sort] == [(422, problem, INVALID_CURSOR)] * 2
    assert _answer(nope) == (422, problem, INVALID_SORT)
    assert [
        (r.status_code, r.headers["content-type"], r.json()["type"]) for r in bad_sorts
    ] == [(422, problem, INVALID_SORT["type"])] * 3
    unknown = (
        UNKNOWN_QUERY_PARAMETER
        if framework == "fastapi"
        else LITESTAR_UNKNOWN_QUERY_PARAMETER
    )
    assert _answer(typo) == (422, problem, unknown)
    if framework == "fastapi":
        assert wrong_type.status_code == 422
        assert wrong_type.json()["detail"][0]["loc"] == ["query", "author_id"]
    else:
        assert wrong_type.status_code == 400
        assert wrong_type.json()["extra"][0]["key"] == "author_id"
    assert fetches == []


@pytest.mark.asyncio
async def test_a_filter_on_a_column_litestar_reserves_the_name_of_reads_its_parameter(
    db_url,
):
    class Order(Model):
        __ferro_table__ = "router_order"
        __ferro_dtos__ = {"OrderCard": Read(lambda order: (order.id, order.state))}

        id: int | None = Field(default=None, primary_key=True)
        state: str
        request: str

    orders = Resource(
        Order,
        read=Order.dtos()["OrderCard"],
        filters=lambda order: (order.state, order.request),
    )
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Order.create(state="open", request="a")
        await Order.create(state="shipped", request="a")
        await Order.create(state="open", request="b")
    fastapi_app = FastAPI()
    fastapi_app.include_router(FastAPIRouter(orders, prefix="/orders"))
    install(fastapi_app)
    litestar_app = Litestar(
        [LitestarRouter(orders, path="/orders")], plugins=[FerroPlugin()]
    )
    params = {"state": "open", "request": "a"}
    with FastAPIClient(fastapi_app) as client:
        on_fastapi = client.get("/orders", params=params).json()
    with LitestarClient(app=litestar_app) as client:
        on_litestar = client.get("/orders", params=params).json()
    assert (
        on_fastapi
        == on_litestar
        == {
            "items": [{"id": 1, "state": "open"}],
            "next_cursor": None,
        }
    )


def test_each_apps_document_lists_the_lists_sort_and_filters_as_query_parameters():
    fastapi_app = FastAPI()
    fastapi_app.include_router(FastAPIRouter(ranked, prefix="/articles"))
    install(fastapi_app)
    litestar_app = Litestar(
        [LitestarRouter(ranked, path="/articles")], plugins=[FerroPlugin()]
    )
    documents = {
        "fastapi": fastapi_app.openapi(),
        "litestar": litestar_app.openapi_schema.to_schema(),
    }
    for framework, document in documents.items():
        parameters = {
            parameter["name"]: parameter
            for parameter in document["paths"]["/articles"]["get"]["parameters"]
        }
        assert {"sort", "status", "author_id"} <= set(parameters), framework
        for name in ("sort", "status", "author_id"):
            assert parameters[name]["in"] == "query", framework
            assert not parameters[name].get("required", False), framework
        schema = parameters["author_id"]["schema"]
        types = [schema.get("type")] + [
            option.get("type")
            for option in schema.get("anyOf", schema.get("oneOf", []))
        ]
        assert "integer" in types, (framework, schema)


# -- writes: create and delete answer alike on both frameworks ---------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_write_request_table_answers_alike_on_both_frameworks(
    db_url, framework
):
    """Each framework against the same expected table, so they answer alike."""
    await writes._seed(db_url)
    with writes._client(framework) as client:
        created = client.post(
            "/articles", json={"title": "Hello", "slug": "hello", "author_id": 1}
        )
        read_back = client.get("/articles/1")
        taken = client.post(
            "/articles", json={"title": "Again", "slug": "hello", "author_id": 1}
        )
        dangling = client.post(
            "/articles", json={"title": "Hi", "slug": "hi", "author_id": 99}
        )
        deleted = client.delete("/articles/1")
        gone = client.get("/articles/1")
        deleted_again = client.delete("/articles/1")
    card = {"id": 1, "title": "Hello", "slug": "hello", "tenant_id": 7, "owner_id": 3}
    problem = "application/problem+json"
    missing = {**NOT_FOUND, "detail": "No Article has the id 1."}
    assert _answer(created) == (201, "application/json", card)
    assert _answer(read_back) == (200, "application/json", card)
    assert _answer(taken) == (
        409,
        problem,
        writes._conflict("Another Article already has this slug.", "slug"),
    )
    assert _answer(dangling) == (
        409,
        problem,
        writes._conflict(
            "The author_id names an Author that does not exist.", "author_id"
        ),
    )
    assert (deleted.status_code, deleted.content) == (204, b"")
    assert _answer(gone) == (404, problem, missing)
    assert _answer(deleted_again) == (404, problem, missing)
    assert await writes._slugs() == []


# -- update: PATCH under a row lock, answered alike on both frameworks -------------------


class Slot(Model):
    """A model whose rule reads two columns, so two overlapping updates could break it."""

    __ferro_table__ = "router_slot"
    __ferro_dtos__ = {
        "SlotCard": Read(lambda slot: (slot.id, slot.starts, slot.ends)),
        "SlotEdit": Update(lambda slot: (slot.starts, slot.ends)),
    }

    id: int | None = Field(default=None, primary_key=True)
    starts: int
    ends: int

    @model_validator(mode="after")
    def ends_after_start(self) -> "Slot":
        if self.ends < self.starts:
            raise ValueError("ends must not be before starts")
        return self


slots = Resource(Slot, read=Slot.dtos()["SlotCard"], update=Slot.dtos()["SlotEdit"])
ARTICLE_UPDATE = Article.dtos()["ArticleUpdate"]
editable = Resource(
    Article,
    read=Article.dtos()["ArticleWithAuthor"],
    create=Article.dtos()["ArticleCreate"],
    update=ARTICLE_UPDATE,
)
REFUSED_STATUS = {"fastapi": 422, "litestar": 400}
PROBLEM = "application/problem+json"
RENAMED = {"id": 1, "title": "Notes on the engine", "author": ADA}


def _slot_app(framework: str) -> Any:
    if framework == "fastapi":
        app = FastAPI()
        app.include_router(FastAPIRouter(slots, prefix="/slots"))
        install(app)
        return app
    return Litestar([LitestarRouter(slots, path="/slots")], plugins=[FerroPlugin()])


async def _seed_editable(db_url: str) -> None:
    """Ada's article 1 and Grace's article 2, whose slug is `taken`."""
    await _seed(db_url, count=2)
    async with engines.session():
        await Article.where(lambda article: article.id == 2).update(slug="taken")


async def _stored(pk: int) -> dict[str, Any]:
    async with engines.session():
        article = await Article.get(pk)
    return {"title": article.title, "slug": article.slug}


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_an_overlapping_patch_waits_for_the_lock_and_is_answered_against_the_stored_row(
    db_url, framework
):
    """On Postgres, where the wait can be watched; SQLite's order is pinned by the update's statements."""
    url, name = named_url(db_url)
    await ferro.connect(url, auto_migrate=True)
    async with engines.session():
        await Slot.create(starts=1, ends=5)
    locked, go = asyncio.Event(), asyncio.Event()

    async def holder() -> None:
        async with engines.session():
            async with transaction(immediate=True):
                row = await Slot.where(lambda slot: slot.id == 1).for_update().first()
                assert row is not None
                locked.set()
                await go.wait()
                await row.save(only=row.patch({"starts": 4}))

    held = asyncio.create_task(holder())
    await locked.wait()
    transport = httpx.ASGITransport(app=_slot_app(framework))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sent = asyncio.create_task(client.patch("/slots/1", json={"ends": 2}))
        async with engines.session():
            await until_a_backend_waits_on_a_lock(name)
        go.set()
        await asyncio.wait_for(held, 10)
        response = await asyncio.wait_for(sent, 10)
    assert response.status_code == REFUSED_STATUS[framework], response.text
    async with engines.session():
        stored = await Slot.get(1)
    assert (stored.starts, stored.ends) == (4, 5)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_an_update_request_table_answers_alike_on_both_frameworks(
    db_url, framework
):
    """Each framework against the same expected table, so they answer alike."""
    await _seed_editable(db_url)
    with _client(framework, resource=editable) as client:
        renamed = client.patch("/articles/1", json={"title": "Notes on the engine"})
        unchanged = client.patch("/articles/1", json={})
        missing = client.patch("/articles/99", json={"title": "x"})
        too_long = client.patch("/articles/1", json={"title": "x" * 121})
        extra = client.patch("/articles/1", json={"author_id": 3})
        taken = client.patch("/articles/1", json={"slug": "taken"})
    json = "application/json"
    assert _answer(renamed) == (200, json, RENAMED)
    assert _answer(unchanged) == (200, json, RENAMED)
    assert _answer(missing) == (404, PROBLEM, NOT_FOUND)
    if framework == "fastapi":
        assert too_long.status_code == 422, too_long.text
        assert [e["loc"] for e in too_long.json()["detail"]] == [["body", "title"]]
        assert extra.status_code == 422, extra.text
        assert [(e["type"], e["loc"]) for e in extra.json()["detail"]] == [
            ("extra_forbidden", ["body", "author_id"])
        ]
    else:
        assert too_long.status_code == 400, too_long.text
        assert [e["key"] for e in too_long.json()["extra"]] == ["title"]
        assert extra.status_code == 400, extra.text
        assert "author_id" in str(extra.json()["extra"])
    assert _answer(taken) == (
        409,
        PROBLEM,
        writes._conflict("Another Article already has this slug.", "slug"),
    )
    assert await _stored(1) == {"title": "Notes on the engine", "slug": None}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_an_update_locks_its_fetch_sets_only_the_sent_column_and_reads_back(
    db_url, framework, statement_records
):
    await _seed_editable(db_url)
    with _client(framework, resource=editable) as client:
        statement_records.clear()
        client.patch("/articles/1", json={"title": "Notes on the engine"})
        renamed = [r.sql for r in statement_records if r.operation != "catalog"]
        fetches = [r.sql for r in _fetches(statement_records)]
        statement_records.clear()
        client.patch("/articles/1", json={})
        empty = [r.sql for r in statement_records]
    [locked, read_back] = fetches
    [update] = [sql for sql in renamed if sql.startswith("UPDATE")]
    if db_url.startswith("postgres"):
        assert locked.endswith(' FOR UPDATE OF "router_article"'), locked
    else:
        assert renamed.index("BEGIN IMMEDIATE") < renamed.index(locked)
    set_clause = update.partition(" SET ")[2].partition(" WHERE ")[0]
    assert update.startswith('UPDATE "router_article" SET ')
    assert set_clause in ('"title" = $1', '"title" = ?'), update
    assert renamed.index(locked) < renamed.index(update) < renamed.index(read_back)
    assert '"router_author"' in read_back and "FOR UPDATE" not in read_back
    assert [sql for sql in empty if sql.startswith("UPDATE")] == []


async def tenant_one() -> dict[str, Any]:
    return {"tenant_id": 1}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_patch_of_a_row_the_scope_hides_is_404_and_keeps_the_row(
    db_url, framework
):
    await _seed_editable(db_url)
    async with engines.session():
        await Article.where(lambda article: article.id == 1).update(tenant_id=2)
    scoped = Resource(
        Article,
        read=Article.dtos()["ArticleWithAuthor"],
        update=ARTICLE_UPDATE,
        scope={"tenant_id": "tenant_id"},
    )
    with _client(framework, resource=scoped, context=tenant_one) as client:
        refused = client.patch("/articles/1", json={"title": "Mine now"})
    assert _answer(refused) == (
        404,
        PROBLEM,
        {**NOT_FOUND, "detail": "No Article has the id 1."},
    )
    assert await _stored(1) == {"title": "Article 1", "slug": None}


@contextmanager
def _transaction_app(framework: str, *, immediate: bool) -> Iterator[Any]:
    """An app whose own per-request session opens a transaction around every route."""
    if framework == "fastapi":

        async def session():
            async with engines.session():
                async with transaction(immediate=immediate):
                    yield

        with _client(
            framework, resource=editable, session=session, raise_server_exceptions=True
        ) as client:
            yield client
    else:

        class Session(ASGIMiddleware):
            async def handle(self, scope, receive, send, next_app) -> None:
                async with engines.session():
                    async with transaction(immediate=immediate):
                        await next_app(scope, receive, send)

        with _client(framework, resource=editable, middleware=Session()) as client:
            yield client


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_patch_inside_the_apps_transaction_on_sqlite_needs_it_immediate(
    db_url, framework
):
    await _seed_editable(db_url)
    body = {"title": "Notes on the engine"}
    fix = "transaction(immediate=True)"
    if db_url.startswith("postgres"):
        with _transaction_app(framework, immediate=False) as client:
            answered = client.patch("/articles/1", json=body)
        assert _answer(answered) == (200, "application/json", RENAMED)
        return
    if framework == "fastapi":
        with _transaction_app(framework, immediate=False) as client:
            with pytest.raises(RuntimeError) as refused:
                client.patch("/articles/1", json=body)
        assert fix in str(refused.value)
    else:
        with (
            _logged() as records,
            _transaction_app(framework, immediate=False) as client,
        ):
            answered = client.patch("/articles/1", json=body)
        assert answered.status_code == 500
        [record] = records
        assert fix in record.getMessage()
    assert await _stored(1) == {"title": "Article 1", "slug": None}
    with _transaction_app(framework, immediate=True) as client:
        answered = client.patch("/articles/1", json=body)
    assert _answer(answered) == (200, "application/json", RENAMED)
    assert await _stored(1) == {"title": "Notes on the engine", "slug": None}


def _document(framework: str, client: Any) -> dict[str, Any]:
    return client.get(
        "/openapi.json" if framework == "fastapi" else "/schema/openapi.json"
    ).json()


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_patch_is_served_when_the_routes_hold_update_and_is_405_otherwise(
    db_url, framework
):
    await _seed_editable(db_url)
    read = Article.dtos()["ArticleWithAuthor"]
    resources = {
        "update alone": Resource(Article, read=read, update=ARTICLE_UPDATE),
        "no write DTO": Resource(Article, read=read),
        "update not routed": Resource(
            Article, read=read, update=ARTICLE_UPDATE, routes=("page", "get")
        ),
    }
    answered = {}
    for name, resource in resources.items():
        with _client(framework, resource=resource) as client:
            item = _document(framework, client)["paths"]["/articles/{id}"]
            answered[name] = (
                client.patch("/articles/1", json={"title": "x"}).status_code,
                client.post("/articles", json={"title": "x"}).status_code,
                client.delete("/articles/2").status_code,
                sorted(set(item) - {"parameters"}),
            )
    assert answered == {
        "update alone": (200, 405, 204, ["delete", "get", "patch"]),
        "no write DTO": (405, 405, 405, ["get"]),
        "update not routed": (405, 405, 405, ["get"]),
    }


def test_each_router_documents_its_patch_and_builds_without_a_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        # Litestar warns this on its own first import under Python 3.14.
        warnings.filterwarnings("ignore", "Core Pydantic V1 functionality")
        documents = {
            "fastapi": _fastapi(resource=editable).openapi(),
            "litestar": _litestar(resource=editable).openapi_schema.to_schema(),
        }
    for framework, document in documents.items():
        patched = document["paths"]["/articles/{id}"]["patch"]
        body = patched["requestBody"]["content"]["application/json"]["schema"]
        assert body == {"$ref": "#/components/schemas/ArticleUpdate"}, framework
        responses = patched["responses"]
        assert list(responses["404"]["content"]) == [PROBLEM], framework
        assert list(responses["409"]["content"]) == [PROBLEM], framework
        assert responses["200"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ArticleWithAuthor"
        }, framework
    assert (
        documents["fastapi"]["components"]["schemas"]["ArticleUpdate"]
        == documents["litestar"]["components"]["schemas"]["ArticleUpdate"]
    )
