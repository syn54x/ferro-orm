"""A router's session options: `require_session=True` and `using=`.

```python
app.include_router(FastAPIRouter(articles, prefix="/articles", require_session=True))
app.include_router(FastAPIRouter(articles, prefix="/articles", using="reports"))
```

A route joins the request's session, opens its own on `using=`'s connection
when there is none, and is refused when `require_session=True` finds none or
when `using=` names another connection than the request's session.
"""

import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar
from litestar.middleware import ASGIMiddleware
from litestar.testing import TestClient as LitestarClient

from ferro import Field, Model, Read, connect, engines, transaction
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter

pytestmark = [
    pytest.mark.backend_matrix,
    pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality"),
]

FRAMEWORKS = ["fastapi", "litestar"]
RECIPE = "https://ferro-orm.x54.sh/guide/row-level-security/#web-framework-middleware"


class Article(Model):
    __ferro_table__ = "session_router_article"
    __ferro_dtos__ = {"ArticleCard": Read(lambda article: (article.id, article.title))}

    id: int | None = Field(default=None, primary_key=True)
    title: str


articles = Resource(Article, read=Article.dtos()["ArticleCard"])

FIRST = {"id": 1, "title": "Article 1"}
SECOND = {"id": 2, "title": "Article 2"}


@pytest_asyncio.fixture(autouse=True)
async def _two_articles(db_url):
    await connect(db_url, auto_migrate=True)
    await connect(db_url, name="reports")
    async with engines.session():
        await Article.bulk_create(
            [Article(title="Article 1"), Article(title="Article 2")]
        )


class _RolledBack(Exception):
    """Ends a request's transaction without committing it."""


@asynccontextmanager
async def _request_session(
    on: str | None, *, open_transaction: bool, unsaved: bool
) -> AsyncIterator[None]:
    """The app's per-request session on `on`, with a transaction it never commits."""
    async with engines.session(on):
        if not open_transaction:
            yield
            return
        try:
            async with transaction():
                if unsaved:
                    await Article.create(id=3, title="Article 3")
                yield
                raise _RolledBack
        except _RolledBack:
            pass


def _fastapi(session: dict[str, Any] | None, router: dict[str, Any]) -> FastAPI:
    dependencies = []
    if session is not None:

        async def request_session() -> AsyncIterator[None]:
            async with _request_session(**session):
                yield

        dependencies = [Depends(request_session)]
    app = FastAPI(dependencies=dependencies)
    app.include_router(FastAPIRouter(articles, prefix="/articles", **router))
    install(app)
    return app


def _litestar(
    session: dict[str, Any] | None, router: dict[str, Any], raised: list[BaseException]
) -> Litestar:
    middleware = []
    if session is not None:

        class RequestSession(ASGIMiddleware):
            async def handle(self, scope, receive, send, next_app) -> None:
                async with _request_session(**session):
                    await next_app(scope, receive, send)

        middleware = [RequestSession()]

    async def record(exception: BaseException, scope: Any) -> None:
        raised.append(exception)

    return Litestar(
        [LitestarRouter(articles, path="/articles", **router)],
        plugins=[FerroPlugin()],
        middleware=middleware,
        after_exception=[record],
    )


@contextmanager
def _client(
    framework: str,
    session: dict[str, Any] | None = None,
    raised: list[BaseException] | None = None,
    **router: Any,
) -> Iterator[Any]:
    if framework == "fastapi":
        with FastAPIClient(_fastapi(session, router)) as client:
            yield client
    else:
        app = _litestar(session, router, [] if raised is None else raised)
        with LitestarClient(app=app) as client:
            yield client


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


def _fetches(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [record for record in records if record.operation == "fetch"]


def _refused(
    framework: str,
    error: type[Exception],
    path: str,
    session: dict[str, Any] | None = None,
    **router: Any,
) -> BaseException:
    """The error a request is refused with: raised out of FastAPI, a 500 from Litestar.

    Litestar logs a 500 only in debug mode, so Ferro logs the refusal itself.
    """
    if framework == "fastapi":
        with _client(framework, session, **router) as client:
            with pytest.raises(error) as refused:
                client.get(path)
        return refused.value
    raised: list[BaseException] = []
    with _logged() as logged, _client(framework, session, raised, **router) as client:
        response = client.get(path)
    assert response.status_code == 500
    assert response.headers["content-type"].split(";")[0] != "application/problem+json"
    assert response.json() == {"status_code": 500, "detail": "Internal Server Error"}
    assert [type(exception) for exception in raised] == [error]
    assert [(r.levelno, r.getMessage()) for r in logged] == [
        (logging.ERROR, str(raised[0]))
    ]
    return raised[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize("path", ["/articles", "/articles/1"], ids=["list", "get"])
async def test_require_session_refuses_a_request_with_no_session_naming_the_recipe(
    framework, path, statement_records
):
    statement_records.clear()
    refused = _refused(framework, RuntimeError, path, require_session=True)
    assert "require_session=True" in str(refused)
    assert "engines.session()" in str(refused)
    assert str(refused).endswith(RECIPE)
    assert _fetches(statement_records) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_require_session_names_the_routers_connection_in_its_fix(framework):
    refused = _refused(
        framework, RuntimeError, "/articles", require_session=True, using="reports"
    )
    assert "engines.session('reports')" in str(refused)
    assert "engines.session()" not in str(refused)
    assert str(refused).endswith(RECIPE)


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_require_session_serves_a_request_the_app_opened_a_session_for(
    framework,
):
    session = {"on": None, "open_transaction": False, "unsaved": False}
    with _client(framework, session, require_session=True) as client:
        listed = client.get("/articles")
        one = client.get("/articles/1")
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"items": [FIRST, SECOND], "next_cursor": None}
    assert one.status_code == 200, one.text
    assert one.json() == FIRST


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize(
    ("using", "connection"), [("reports", "reports"), (None, "default")]
)
async def test_a_router_with_no_request_session_opens_its_own_on_using(
    framework, using, connection, statement_records
):
    statement_records.clear()
    with _client(framework, using=using) as client:
        listed = client.get("/articles")
        one = client.get("/articles/1")
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"] == [FIRST, SECOND]
    assert one.status_code == 200, one.text
    assert one.json() == FIRST
    fetches = _fetches(statement_records)
    assert fetches
    assert {record.connection for record in fetches} == {connection}


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_using_joins_a_request_session_on_its_connection_and_its_transaction(
    framework, statement_records
):
    session = {"on": "reports", "open_transaction": True, "unsaved": True}
    statement_records.clear()
    with _client(framework, session, using="reports") as client:
        one = client.get("/articles/3")
    assert one.status_code == 200, one.text
    assert one.json() == {"id": 3, "title": "Article 3"}
    fetches = _fetches(statement_records)
    assert fetches
    assert {record.connection for record in fetches} == {"reports"}


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize("open_transaction", [False, True])
async def test_using_refuses_a_request_session_on_another_connection(
    framework, open_transaction, statement_records
):
    session = {"on": None, "open_transaction": open_transaction, "unsaved": False}
    statement_records.clear()
    refused = _refused(framework, ValueError, "/articles", session, using="reports")
    assert "'reports'" in str(refused)
    assert "'default'" in str(refused)
    assert _fetches(statement_records) == []
