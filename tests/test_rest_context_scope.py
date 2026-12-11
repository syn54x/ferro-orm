"""A resource's request context and scope, served by a FastAPI and a Litestar router.

```python
async def context(user: User = Depends(current_user)) -> dict:
    return {"author_id": user.id}

articles = Resource(
    Article,
    read=ArticleRead,
    scope={"author_id": "author_id"},
    where=lambda article: article.is_draft == False,
)
app.include_router(FastAPIRouter(articles, prefix="/articles", context=context))
```

Every row the resource reads has `author_id` equal to the context's value and
is published; a row outside either answers exactly as a missing row. On
SQLite, a resource over a model with row security and no scope, or whose read
DTO nests such a model, is refused at app start and on every call.
"""

import logging
import warnings
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any, ClassVar

import pytest
import pytest_asyncio
from fastapi import APIRouter, Depends, FastAPI, Header
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar, Request
from litestar import get as litestar_get
from litestar.di import NamedDependency, Provide
from litestar.params import Parameter
from litestar.testing import TestClient as LitestarClient

import ferro
from ferro import Field, Forward, Model, Read, Relation, RowPolicy, RowSecurity
from ferro import connect, engines
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter

pytestmark = [
    pytest.mark.backend_matrix,
    pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality"),
    pytest.mark.filterwarnings("ignore:ferro auto-migrate.*row-level security"),
]

FRAMEWORKS = ["fastapi", "litestar"]


class Article(Model):
    __ferro_table__ = "scope_article"
    __ferro_dtos__ = {"ArticleRead": Read(lambda article: (article.id, article.title))}

    id: int | None = Field(default=None, primary_key=True)
    title: str
    author_id: int
    is_draft: bool = False


ArticleRead = Article.dtos()["ArticleRead"]

articles = Resource(
    Article,
    read=ArticleRead,
    scope={"author_id": "author_id"},
    where=lambda article: article.is_draft == False,  # noqa: E712
)


def _not_found(pk: int) -> dict[str, Any]:
    return {
        "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
        "title": "Not found",
        "status": 404,
        "detail": f"No Article has the id {pk}.",
    }


@pytest_asyncio.fixture
async def four_articles(db_url):
    """Articles 1 and 2 (author 1, published), 3 (author 1, draft), 4 (author 2)."""
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await Article.bulk_create(
            [
                Article(title="Article 1", author_id=1),
                Article(title="Article 2", author_id=1),
                Article(title="Article 3", author_id=1, is_draft=True),
                Article(title="Article 4", author_id=2),
            ]
        )


# -- the app's own dependencies ------------------------------------------------------


async def fastapi_current_user(x_author: int = Header()) -> dict[str, int]:
    """The FastAPI app's own `current_user` dependency."""
    return {"id": x_author}


async def fastapi_context(
    user: dict[str, int] = Depends(fastapi_current_user),
) -> dict[str, Any]:
    return {"author_id": user["id"]}


async def litestar_current_user(request: Request) -> dict[str, int]:
    """The Litestar app's own `current_user` dependency, registered on the app."""
    return {"id": int(request.headers["x-author"])}


async def litestar_context(
    current_user: NamedDependency[dict[str, int]],
) -> dict[str, Any]:
    return {"author_id": current_user["id"]}


def _fastapi(resource: Resource[Any] = articles, **router: Any) -> FastAPI:
    app = FastAPI()
    router.setdefault("context", fastapi_context)
    app.include_router(FastAPIRouter(resource, prefix="/articles", **router))
    install(app)
    return app


def _litestar(resource: Resource[Any] = articles, **router: Any) -> Litestar:
    router.setdefault("context", litestar_context)
    return Litestar(
        [LitestarRouter(resource, path="/articles", **router)],
        plugins=[FerroPlugin()],
        dependencies={"current_user": Provide(litestar_current_user)},
    )


@contextmanager
def _client(framework: str, **router: Any) -> Iterator[Any]:
    if framework == "fastapi":
        with FastAPIClient(_fastapi(**router), raise_server_exceptions=False) as client:
            yield client
    else:
        with LitestarClient(app=_litestar(**router)) as client:
            yield client


def _answer(response: Any) -> tuple[int, str, Any]:
    return (
        response.status_code,
        response.headers["content-type"].split(";")[0],
        response.json(),
    )


def _fetches(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [record for record in records if record.operation == "fetch"]


# -- the generated routes under the scope and the where -----------------------------


@pytest.mark.asyncio
async def test_each_author_reads_only_their_own_published_articles_on_both_frameworks(
    four_articles,
):
    requests = [
        ("1", "/articles"),
        ("1", "/articles/2"),
        ("1", "/articles/3"),
        ("1", "/articles/4"),
        ("1", "/articles/99"),
        ("2", "/articles"),
    ]
    answers: dict[str, list[tuple[int, str, Any]]] = {}
    for framework in FRAMEWORKS:
        with _client(framework) as client:
            answers[framework] = [
                _answer(client.get(path, headers={"x-author": author}))
                for author, path in requests
            ]
    json, problem = "application/json", "application/problem+json"
    assert answers["fastapi"] == [
        (
            200,
            json,
            {
                "items": [
                    {"id": 1, "title": "Article 1"},
                    {"id": 2, "title": "Article 2"},
                ],
                "next_cursor": None,
            },
        ),
        (200, json, {"id": 2, "title": "Article 2"}),
        (404, problem, _not_found(3)),
        (404, problem, _not_found(4)),
        (404, problem, _not_found(99)),
        (200, json, {"items": [{"id": 4, "title": "Article 4"}], "next_cursor": None}),
    ]
    assert answers["litestar"] == answers["fastapi"]


@pytest.mark.asyncio
async def test_count_and_a_followed_page_cursor_stay_under_the_scope(four_articles):
    context = {"author_id": 1}
    async with engines.session():
        counted = await articles.count(context)
        first = await articles.page(context, limit=1)
        rest = await articles.page(context, limit=1, after=first.next_cursor)
    assert counted == 2
    assert [row.id for row in first.items] == [1]
    assert [row.id for row in rest.items] == [2]
    assert rest.next_cursor is None


@pytest.mark.asyncio
async def test_the_reachable_rows_are_one_query_every_terminal_chains_on(
    four_articles,
):
    async with engines.session():
        scoped = articles._reachable_rows({"author_id": 1})
        everything = unscoped._reachable_rows({})
        hidden = await scoped.where(lambda article: article.id == 4).exists()
        second = await scoped.where(lambda article: article.id == 2).first()
        answers = (await scoped.count(), hidden, second, await everything.count())
    assert answers == (2, False, Article(id=2, title="Article 2", author_id=1), 4)


@pytest.mark.asyncio
async def test_an_unscoped_resource_adds_no_condition_to_its_statements(
    four_articles, statement_records
):
    async with engines.session():
        statement_records.clear()
        await unscoped.page({})
        await unscoped.get({}, 1)
        await unscoped.count({})
        through_resource = [record.sql for record in statement_records]
        statement_records.clear()
        await ArticleRead._query().order_by("id").limit(51).all()
        await ArticleRead.get(1)
        await Article.select().count()
        direct = [record.sql for record in statement_records]
    assert len(direct) == 3, direct
    assert through_resource == direct


# -- a hand-written route --------------------------------------------------------------


def _hand_written_fastapi() -> FastAPI:
    app = FastAPI()

    @app.get("/mine")
    async def mine(ctx: dict = Depends(fastapi_context)) -> dict:
        async with engines.session():
            page = await articles.page(ctx)
            return {
                "ids": [row.id for row in page.items],
                "count": await articles.count(ctx),
            }

    @app.get("/mine/{pk}")
    async def one(pk: int, ctx: dict = Depends(fastapi_context)) -> dict:
        async with engines.session():
            return (await articles.get(ctx, pk)).model_dump()

    install(app)
    return app


def _hand_written_litestar() -> Litestar:
    @litestar_get("/mine", dependencies={"ctx": Provide(litestar_context)})
    async def mine(ctx: NamedDependency[dict[str, Any]]) -> dict[str, Any]:
        async with engines.session():
            page = await articles.page(ctx)
            return {
                "ids": [row.id for row in page.items],
                "count": await articles.count(ctx),
            }

    @litestar_get("/mine/{pk:int}", dependencies={"ctx": Provide(litestar_context)})
    async def one(
        pk: Annotated[int, Parameter()], ctx: NamedDependency[dict[str, Any]]
    ) -> dict[str, Any]:
        async with engines.session():
            return (await articles.get(ctx, pk)).model_dump()

    return Litestar(
        [mine, one],
        plugins=[FerroPlugin()],
        dependencies={"current_user": Provide(litestar_current_user)},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_hand_written_route_declaring_the_context_answers_as_the_routes_do(
    four_articles, framework
):
    if framework == "fastapi":
        client = FastAPIClient(_hand_written_fastapi())
    else:
        client = LitestarClient(app=_hand_written_litestar())
    with client:
        listed = client.get("/mine", headers={"x-author": "1"})
        hidden = client.get("/mine/4", headers={"x-author": "1"})
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"ids": [1, 2], "count": 2}
    assert _answer(hidden) == (404, "application/problem+json", _not_found(4))


# -- the context function is the framework's own dependency ---------------------------

unscoped = Resource(Article, read=ArticleRead)


class _Recording(Resource):
    """A resource that records the context each `page` receives."""

    def __init__(self, seen: list[dict[str, Any]]) -> None:
        super().__init__(Article, read=ArticleRead)
        self.seen = seen

    async def page(self, context, **kwargs):
        self.seen.append(dict(context))
        return await super().page(context, **kwargs)


async def _tenant_user(request: Request) -> dict[str, int]:
    return {"tenant_id": int(request.headers["x-tenant"])}


async def _async_context(
    current_user: NamedDependency[dict[str, int]], request: Request
) -> dict[str, Any]:
    return {"tenant_id": current_user["tenant_id"], "path": request.url.path}


def _sync_context(
    current_user: NamedDependency[dict[str, int]], request: Request
) -> dict[str, Any]:
    return {"tenant_id": current_user["tenant_id"], "path": request.url.path}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context", [_async_context, _sync_context], ids=["async", "sync"]
)
async def test_litestar_fills_the_context_functions_own_parameters(
    four_articles, context
):
    seen: list[dict[str, Any]] = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app = Litestar(
            [LitestarRouter(_Recording(seen), path="/articles", context=context)],
            plugins=[FerroPlugin()],
            dependencies={"current_user": Provide(_tenant_user)},
        )
        with LitestarClient(app=app) as client:
            listed = client.get("/articles", headers={"x-tenant": "3"})
            document = client.get("/schema/openapi.json")
    assert listed.status_code == 200, listed.text
    assert seen == [{"tenant_id": 3, "path": "/articles"}]
    assert [str(w.message) for w in caught if "ferro_context" in str(w.message)] == []
    parameters = document.json()["paths"]["/articles"]["get"].get("parameters", [])
    assert [p["name"] for p in parameters if "ferro" in p["name"]] == []


async def _tenant_from_header(
    user: dict[str, int] = Depends(fastapi_current_user), x_tenant: str = Header()
) -> dict[str, Any]:
    return {"author_id": user["id"], "tenant": x_tenant}


@pytest.mark.asyncio
async def test_fastapi_resolves_the_context_functions_own_depends_and_header(
    four_articles, statement_records
):
    seen: list[dict[str, Any]] = []
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        app = FastAPI()
        app.include_router(
            FastAPIRouter(
                _Recording(seen), prefix="/articles", context=_tenant_from_header
            )
        )
        install(app)
    with FastAPIClient(app) as client:
        listed = client.get("/articles", headers={"x-author": "1", "x-tenant": "t1"})
        document = client.get("/openapi.json").json()
        statement_records.clear()
        refused = client.get("/articles", headers={"x-author": "1"})
    assert listed.status_code == 200, listed.text
    assert seen == [{"author_id": 1, "tenant": "t1"}]
    for path in ("/articles", "/articles/{id}"):
        names = [p["name"] for p in document["paths"][path]["get"]["parameters"]]
        assert "x-tenant" in names, (path, names)
        assert [name for name in names if "ferro" in name] == [], (path, names)
    assert refused.status_code == 422
    assert refused.json()["detail"][0]["loc"] == ["header", "x-tenant"]
    assert _fetches(statement_records) == []


# -- refused when built ---------------------------------------------------------------


def test_a_scope_column_the_model_lacks_is_refused_naming_its_columns():
    with pytest.raises(TypeError) as refused:
        Resource(Article, read=ArticleRead, scope={"tenant_id": "tenant_id"})
    assert "tenant_id" in str(refused.value)
    assert "id, title, author_id and is_draft" in str(refused.value)


def test_a_where_that_is_not_a_lambda_is_refused_naming_the_lambda_form():
    with pytest.raises(TypeError) as refused:
        Resource(Article, read=ArticleRead, where="is_draft = 0")  # ty: ignore[invalid-argument-type]
    assert "where=lambda article: " in str(refused.value)


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_router_over_a_scoped_resource_without_context_is_refused(framework):
    with pytest.raises(TypeError) as refused:
        if framework == "fastapi":
            FastAPIRouter(articles, prefix="/articles")
        else:
            LitestarRouter(articles, path="/articles")
    assert "context=" in str(refused.value)
    assert "'author_id'" in str(refused.value)
    assert '{"author_id": ...}' in str(refused.value)


# -- refused when a method runs --------------------------------------------------------


@pytest.mark.sqlite_only
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "found"),
    [
        (lambda: articles.page({}), "has no value for"),
        (lambda: articles.page({"author_id": None}), "holds None for"),
        (lambda: articles.get({}, 1), "has no value for"),
    ],
    ids=["page-missing", "page-none", "get-missing"],
)
async def test_a_context_without_a_scope_key_is_refused_before_any_statement(
    four_articles, statement_records, call, found
):
    statement_records.clear()
    async with engines.session():
        with pytest.raises(ValueError) as refused:
            await call()
    assert f"{found} the key 'author_id'" in str(refused.value)
    assert "context=" in str(refused.value)
    assert _fetches(statement_records) == []


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_route_whose_context_lacks_a_scope_key_is_a_server_error(
    four_articles, statement_records, framework
):
    async def empty() -> dict[str, Any]:
        return {}

    logged: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logged.append(record)

    keep = Keep(logging.ERROR)
    logging.getLogger("ferro.rest").addHandler(keep)
    statement_records.clear()
    try:
        with _client(framework, context=empty) as client:
            response = client.get("/articles")
    finally:
        logging.getLogger("ferro.rest").removeHandler(keep)
    assert response.status_code == 500
    assert _fetches(statement_records) == []
    if framework == "litestar":
        # Litestar logs a 500 only in debug mode, so Ferro logs the refusal once.
        assert ["'author_id'" in record.getMessage() for record in logged] == [True]


# -- row security on SQLite -----------------------------------------------------------


class Ledger(Model):
    __ferro_table__ = "scope_ledger"
    __ferro_dtos__ = {"LedgerCard": Read(lambda ledger: (ledger.id, ledger.title))}
    __ferro_rls__: ClassVar = RowSecurity(
        RowPolicy(column="tenant_id", setting="app.tenant_id")
    )

    id: int | None = Field(default=None, primary_key=True)
    tenant_id: int
    title: str


class Entry(Model):
    __ferro_table__ = "scope_entry"
    __ferro_dtos__ = {
        "EntryWithLedger": Read(
            lambda entry: (entry.id, entry.memo), nested={"ledger": "LedgerCard"}
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    tenant_id: int
    memo: str
    ledger_id: int = Field(foreign_key=Ledger)

    ledger: Relation[Ledger] = Forward("ledger_id")


LedgerCard = Ledger.dtos()["LedgerCard"]
ledgers = Resource(Ledger, read=LedgerCard)
entries = Resource(
    Entry, read=Entry.dtos()["EntryWithLedger"], scope={"tenant_id": "tenant_id"}
)
scoped_ledgers = Resource(Ledger, read=LedgerCard, scope={"tenant_id": "tenant_id"})
TENANT = {"tenant_id": 1}


async def _ledgers_and_entries(db_url: str, tenants: tuple[int, ...]) -> None:
    await connect(db_url, auto_migrate=True)
    settings = {"app.tenant_id": "1"} if tenants == (1,) else None
    async with engines.session(settings=settings):
        for tenant in tenants:
            ledger = await Ledger.create(tenant_id=tenant, title=f"Ledger {tenant}")
            await Entry.create(
                tenant_id=tenant, memo=f"Entry {tenant}", ledger_id=ledger.id
            )


def _calls(resource: Resource[Any]) -> list[Any]:
    return [
        lambda: resource.page(TENANT),
        lambda: resource.get(TENANT, 1),
        lambda: resource.count(TENANT),
    ]


@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_on_sqlite_unscoped_or_nested_row_security_is_refused_on_every_call(
    db_url, statement_records
):
    await _ledgers_and_entries(db_url, (1, 2))
    statement_records.clear()
    async with engines.session():
        for call in _calls(ledgers):
            with pytest.raises(TypeError) as refused:
                await call()
            message = str(refused.value)
            for named in ("Ledger", "row security", "scope=", "Postgres"):
                assert named in message, (named, message)
        for call in _calls(entries):
            with pytest.raises(TypeError) as refused:
                await call()
            message = str(refused.value)
            for named in (
                "EntryWithLedger.ledger",
                "Ledger",
                "drop the nesting",
                "own router",
                "Postgres",
            ):
                assert named in message, (named, message)
        assert _fetches(statement_records) == []
        page = await scoped_ledgers.page(TENANT)
    assert [row.model_dump() for row in page.items] == [{"id": 1, "title": "Ledger 1"}]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_on_postgres_row_security_resources_are_served(db_url):
    await _ledgers_and_entries(db_url, (1,))
    answers = []
    async with engines.session(settings={"app.tenant_id": "1"}):
        for resource in (ledgers, entries, scoped_ledgers):
            page = await resource.page(TENANT)
            one = await resource.get(TENANT, 1)
            answers.append(
                (
                    [row.model_dump() for row in page.items],
                    one.model_dump(),
                    await resource.count(TENANT),
                )
            )
    ledger = {"id": 1, "title": "Ledger 1"}
    entry = {"id": 1, "memo": "Entry 1", "ledger": ledger}
    assert answers == [
        ([ledger], ledger, 1),
        ([entry], entry, 1),
        ([ledger], ledger, 1),
    ]


# -- refused when the app starts serving on SQLite ------------------------------------


def _startup_refusal(info: pytest.ExceptionInfo[BaseException]) -> str:
    """The TypeError the startup raised, unwrapped from a test client's exception group."""
    error = info.value
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    assert isinstance(error, TypeError), repr(error)
    return str(error)


async def _tenant_context() -> dict[str, Any]:
    return {"tenant_id": 1}


# Each served resource, the router keywords it needs, and what its refusal names.
SERVED = {
    "unscoped": (ledgers, {}, ("Ledger", "row security", "scope=")),
    "nested": (
        entries,
        {"context": _tenant_context},
        ("EntryWithLedger.ledger", "Ledger", "row security"),
    ),
}


@pytest.mark.sqlite_only
@pytest.mark.parametrize("served", list(SERVED))
def test_a_fastapi_app_that_connects_to_sqlite_refuses_to_start(db_url, served):
    resource, router, named = SERVED[served]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await ferro.connect(db_url, auto_migrate=True)
        yield

    parent = APIRouter(prefix="/api")
    parent.include_router(FastAPIRouter(resource, prefix="/ledgers", **router))
    app = FastAPI(lifespan=lifespan)
    app.include_router(parent)
    install(app)

    with pytest.raises(BaseException) as info:
        with FastAPIClient(app):
            pass
    message = _startup_refusal(info)
    for name in named:
        assert name in message, (name, message)


@pytest.mark.sqlite_only
@pytest.mark.parametrize("served", list(SERVED))
@pytest.mark.parametrize("style", ["on_startup", "lifespan"])
def test_a_litestar_app_that_connects_to_sqlite_refuses_to_start(db_url, style, served):
    resource, router, named = SERVED[served]

    async def connect_ferro() -> None:
        await ferro.connect(db_url, auto_migrate=True)

    @asynccontextmanager
    async def lifespan(app: Litestar):
        await connect_ferro()
        yield

    hooks: dict[str, Any] = (
        {"on_startup": [connect_ferro]}
        if style == "on_startup"
        else {"lifespan": [lifespan]}
    )
    app = Litestar(
        [LitestarRouter(resource, path="/ledgers", **router)],
        plugins=[FerroPlugin()],
        **hooks,
    )

    with pytest.raises(BaseException) as info:
        with LitestarClient(app=app):
            pass
    message = _startup_refusal(info)
    for name in named:
        assert name in message, (name, message)
