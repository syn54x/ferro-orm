"""Create and delete through a resource, served by a FastAPI and a Litestar router.

```python
class ArticleDraft(ModelInput[Article]):
    title: str
    slug: str
    author_id: int | None

articles = Resource(
    Article,
    read=ArticleCard,
    create=ArticleDraft,
    scope={"tenant_id": "tenant_id"},
    server_values={"owner_id": "user_id"},
)
```

`POST /articles` fills `tenant_id` and `owner_id` from the request context and
answers 201 with the row read back; `DELETE /articles/{id}` answers 204. A
conflict is a 409 problem body naming the field, and a body the model refuses
stays the framework's own 422 or 400.
"""

import asyncio
import enum
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar
from litestar.middleware import ASGIMiddleware
from litestar.testing import TestClient as LitestarClient
from pydantic import BaseModel, SecretBytes, field_validator

import ferro
from ferro import (
    Check,
    DataError,
    Field,
    FerroError,
    Forward,
    Model,
    ModelInput,
    ModelUpdate,
    OperationalError,
    Read,
    Relation,
    Write,
    engines,
    transaction,
)
from ferro.raw import execute, fetch_one
from ferro.rest import Problem, Resource, problem_for
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter
from tests._pg_lock_wait import named_url, until_a_backend_waits_on_a_lock

pytestmark = pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality")

FRAMEWORKS = ["fastapi", "litestar"]
CONTEXT = {"tenant_id": 7, "user_id": 3}
CONFLICT = "https://ferro-orm.x54.sh/reference/problems/conflict/"
INVALID_VALUE = "https://ferro-orm.x54.sh/reference/problems/invalid-value/"
PROBLEM = "application/problem+json"


class Author(Model):
    __ferro_table__ = "writes_author"
    __ferro_dtos__ = {
        "AuthorCard": Read(lambda author: (author.id, author.name)),
        "AuthorCreate": Write(lambda author: (author.name,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str


class Article(Model):
    __ferro_table__ = "writes_article"
    __ferro_dtos__ = {
        "ArticleCard": Read(
            lambda article: (
                article.id,
                article.title,
                article.slug,
                article.tenant_id,
                article.owner_id,
            )
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str
    slug: str = Field(unique=True)
    tenant_id: int
    owner_id: int
    published: bool = True
    author_id: int | None = Field(
        default=None, foreign_key=Author, on_delete="RESTRICT"
    )

    @field_validator("title")
    @classmethod
    def no_shouting(cls, title: str) -> str:
        if title.isupper():
            raise ValueError("no shouting")
        return title


class Node(Model):
    """A model whose key points at its own table, so a blocked delete names its own constraint."""

    __ferro_table__ = "writes_node"
    __ferro_dtos__ = {"NodeCard": Read(lambda node: (node.id, node.name))}

    id: int | None = Field(default=None, primary_key=True)
    name: str
    parent_id: int | None = Field(
        default=None, foreign_key="Node", on_delete="RESTRICT"
    )


AuthorCard = Author.dtos()["AuthorCard"]
ArticleCard = Article.dtos()["ArticleCard"]


class ArticleDraft(ModelInput[Article]):
    title: str
    slug: str
    author_id: int | None


class ArticleDraftPublished(ModelInput[Article]):
    title: str
    slug: str
    author_id: int | None
    published: bool


class ArticleOwned(ModelInput[Article]):
    title: str
    slug: str
    owner_id: int


class ArticleTenanted(ModelInput[Article]):
    title: str
    slug: str
    tenant_id: int


class ArticleEdit(ModelUpdate[Article]):
    title: str


def _articles(**options: Any) -> Resource[Any]:
    """The resource of the module docstring, with any option replaced."""
    return Resource(
        Article,
        **{
            "read": ArticleCard,
            "create": ArticleDraft,
            "scope": {"tenant_id": "tenant_id"},
            "server_values": {"owner_id": "user_id"},
            **options,
        },
    )


articles = _articles()
authors = Resource(Author, read=AuthorCard, routes=("page", "get", "delete"))
nodes = Resource(Node, read=Node.dtos()["NodeCard"], routes=("page", "get", "delete"))


def _conflict(detail: str, field: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": CONFLICT,
        "title": "Conflict",
        "status": 409,
        "detail": detail,
    }
    if field is not None:
        body["field"] = field
    return body


def _invalid(detail: str, field: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": INVALID_VALUE,
        "title": "Invalid value",
        "status": 422,
        "detail": detail,
    }
    if field is not None:
        body["field"] = field
    return body


async def tenant_context() -> dict[str, Any]:
    return dict(CONTEXT)


def _fastapi(
    resource: Resource[Any], path: str, *, dependency: Any = None, **router: Any
) -> FastAPI:
    app = FastAPI(dependencies=[Depends(dependency)] if dependency else [])
    if resource.context_keys:
        router.setdefault("context", tenant_context)
    app.include_router(FastAPIRouter(resource, prefix=path, **router))
    install(app)
    return app


def _litestar(
    resource: Resource[Any], path: str, *, middleware: Any = None, **router: Any
) -> Litestar:
    if resource.context_keys:
        router.setdefault("context", tenant_context)
    return Litestar(
        [LitestarRouter(resource, path=path, **router)],
        plugins=[FerroPlugin()],
        middleware=[middleware] if middleware else [],
    )


@contextmanager
def _client(
    framework: str,
    resource: Resource[Any] = articles,
    path: str = "/articles",
    *,
    raise_server_exceptions: bool = False,
    **app: Any,
) -> Iterator[Any]:
    if framework == "fastapi":
        with FastAPIClient(
            _fastapi(resource, path, **app),
            raise_server_exceptions=raise_server_exceptions,
        ) as client:
            yield client
    else:
        with LitestarClient(app=_litestar(resource, path, **app)) as client:
            yield client


async def _seed(db_url: str) -> None:
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Author.create(name="Ada Lovelace")


async def _slugs() -> list[str]:
    async with engines.session():
        return [article.slug for article in await Article.select().order_by("id").all()]


def _answer(response: Any) -> tuple[int, str, Any]:
    return (
        response.status_code,
        response.headers["content-type"].split(";")[0],
        response.json(),
    )


@contextmanager
def _errors_logged() -> Iterator[list[logging.LogRecord]]:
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


# -- problem_for maps each error the core raises ---------------------------------------


class Kind(enum.StrEnum):
    SMALL = "small"
    LARGE = "large"


class Box(Model):
    __ferro_table__ = "writes_box"
    __ferro_composite_uniques__ = (("a", "b"),)
    __ferro_checks__ = (Check("ordered", lambda box: box.b >= box.a),)

    id: int | None = Field(default=None, primary_key=True)
    label: str = Field(unique=True)
    a: int = 0
    b: int = 0
    must: str = "set"
    kind: Kind = Field(default=Kind.SMALL, db_type="text", db_check=True)
    total: int = Field(generated=lambda box: box.a + box.b)


class Crate(Model):
    __ferro_table__ = "writes_crate"

    id: int | None = Field(default=None, primary_key=True)
    box_id: int | None = Field(default=None, foreign_key=Box, on_delete="RESTRICT")


async def _raised(write: Any) -> FerroError:
    try:
        await write
    except FerroError as error:
        return error
    raise AssertionError("expected the write to raise")


@pytest.mark.asyncio
@pytest.mark.backend_matrix
# The column check's and the not-null value are written past the model's validation, as a client cannot.
@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
async def test_problem_for_maps_each_error_the_core_raises_alike_on_both_databases(
    db_url,
):
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Box.create(label="first", a=1, b=2)
        await Crate.create(box_id=1)
        root = await Node.create(name="root")
        await Node.create(name="leaf", parent_id=root.id)
        self_blocked = await _raised(
            Node.where(lambda node: node.id == root.id).delete()
        )
        errors = {
            "unique": (Box, await _raised(Box.create(label="first", a=5, b=6))),
            "composite unique": (Box, await _raised(Box.create(label="x", a=1, b=2))),
            "dangling key": (Crate, await _raised(Crate.create(box_id=99))),
            "blocked delete": (
                Box,
                await _raised(Box.where(lambda box: box.id == 1).delete()),
            ),
            "table check": (Box, await _raised(Box.create(label="y", a=5, b=1))),
            "column check": (
                Box,
                await _raised(
                    Box.model_construct(
                        label="z", a=3, b=4, must="set", kind="huge"
                    ).save()
                ),
            ),
            "not null": (
                Box,
                await _raised(
                    Box.model_construct(label="n", a=7, b=8, must=None).save()
                ),
            ),
            "overflow": (Box, await _raised(Box.create(label="w", a=2**62, b=2**62))),
            "operational": (
                Box,
                await _raised(ferro.raw.execute("SELECT * FROM writes_nowhere")),
            ),
        }
    assert isinstance(errors["overflow"][1], DataError)
    assert isinstance(errors["operational"][1], OperationalError)
    with_model = {
        name: problem.body() if (problem := problem_for(error, model=model)) else None
        for name, (model, error) in errors.items()
    }
    without_model = {
        name: problem.body() if (problem := problem_for(error)) else None
        for name, (_, error) in errors.items()
    }
    no_reference = "This change would leave a reference to a row that does not exist."
    dangling_with_field = problem_for(
        errors["dangling key"][1], model=Crate, field="box_id"
    )
    assert dangling_with_field is not None
    assert dangling_with_field.body() == _conflict(
        "The box_id names a Box that does not exist.", "box_id"
    )
    # A delete's foreign-key error means another row still points here, which
    # the error alone cannot tell when the model points at its own table.
    for model, error in (errors["blocked delete"], (Node, self_blocked)):
        deleted = problem_for(error, model=model, from_delete=True)
        assert deleted is not None
        assert deleted.body() == _conflict(no_reference)
    # Postgres names the refused key's constraint; SQLite names nothing, so
    # a create finds the dangling key itself and passes it as field=.
    dangling = (
        _conflict("The box_id names a Box that does not exist.", "box_id")
        if db_url.startswith("postgres")
        else _conflict(no_reference)
    )
    assert with_model == {
        "unique": _conflict("Another Box already has this label.", "label"),
        "composite unique": _conflict("Another Box already has these values."),
        "dangling key": dangling,
        "blocked delete": _conflict(no_reference),
        "table check": _invalid("This Box fails a check."),
        "column check": _invalid("The kind of this Box fails a check.", "kind"),
        "not null": _invalid("The must of this Box must not be null.", "must"),
        "overflow": _invalid("A value of this Box cannot be stored."),
        "operational": None,
    }
    assert without_model == {
        "unique": _conflict("Another row already has these values."),
        "composite unique": _conflict("Another row already has these values."),
        "dangling key": _conflict(no_reference),
        "blocked delete": _conflict(no_reference),
        "table check": _invalid("This row fails a check."),
        "column check": _invalid("This row fails a check."),
        "not null": _invalid("A value of this row must not be null."),
        "overflow": _invalid("A value of this row cannot be stored."),
        "operational": None,
    }


# -- the resource refuses what a client could abuse, when it is built ------------------


@pytest.mark.parametrize(
    ("options", "named", "fix"),
    [
        (
            {"create": ArticleOwned},
            ["ArticleOwned", "owner_id", "'user_id'"],
            "Fix it: leave owner_id out of ArticleOwned, or out of server_values= "
            "or scope=, whichever fills it.",
        ),
        (
            {"create": ArticleTenanted},
            ["ArticleTenanted", "tenant_id", "'tenant_id'"],
            "Fix it: leave tenant_id out of ArticleTenanted, or out of "
            "server_values= or scope=, whichever fills it.",
        ),
        (
            {"create": None, "server_values": {"nope": "user_id"}},
            ["nope", "not a column of Article"],
            "Map one of its columns to the context key instead: id, title, slug, "
            "tenant_id, owner_id, published and author_id.",
        ),
        (
            {"create": None, "server_values": {"tenant_id": "tenant"}},
            ["tenant_id", "scope= already fills"],
            "Fix it: leave tenant_id out of server_values=.",
        ),
        (
            {"routes": ("page", "list")},
            ["'list'"],
            "Fix it: name only 'page', 'get', 'create', 'update' and 'delete'.",
        ),
        (
            {"create": None, "routes": ("page", "create")},
            ["'create'", "no write DTO"],
            "Fix it: pass create=, a class declared on ModelInput[Article], or drop "
            "'create' from routes=.",
        ),
        (
            {"create": ArticleEdit},
            ["ArticleEdit", "update DTO"],
            "Fix it: pass a write DTO of Article, one it declares (none) or a class "
            "declared on ModelInput[Article].",
        ),
        (
            {"create": Author.dtos()["AuthorCreate"]},
            ["AuthorCreate", "write DTO of Author"],
            "Fix it: pass a write DTO of Article, one it declares (none) or a class "
            "declared on ModelInput[Article].",
        ),
        (
            {"create": ArticleCard},
            ["ArticleCard", "read DTO"],
            "Fix it: pass a write DTO of Article, one it declares (none) or a class "
            "declared on ModelInput[Article].",
        ),
    ],
)
def test_a_resource_refuses_when_built_naming_the_fix(options, named, fix):
    with pytest.raises(TypeError) as refused:
        _articles(**options)
    message = str(refused.value)
    for name in named:
        assert name in message, message
    # The fix is the message's last sentence, word for word.
    assert message.endswith(fix), message


def test_the_one_server_filled_check_names_the_column_and_both_fixes():
    with pytest.raises(TypeError) as refused:
        Resource._refuse_server_filled(ArticleOwned, {"owner_id": "user_id"})
    message = str(refused.value)
    assert "owner_id" in message
    assert "leave owner_id out of ArticleOwned" in message
    assert "server_values=" in message and "scope=" in message
    assert Resource._refuse_server_filled(ArticleDraft, {"owner_id": "user_id"}) is None


@pytest.mark.parametrize(
    ("resource", "routes"),
    [
        (Resource(Article, read=ArticleCard), {"page", "get"}),
        (
            Resource(Article, read=ArticleCard, create=ArticleDraft),
            {"page", "get", "create", "delete"},
        ),
        (
            Resource(
                Article, read=ArticleCard, create=ArticleDraft, routes=("page", "get")
            ),
            {"page", "get"},
        ),
        (authors, {"page", "get", "delete"}),
    ],
)
def test_routes_default_to_the_dtos_given_and_follow_routes_when_named(
    resource, routes
):
    assert resource.routes == frozenset(routes)
    assert isinstance(resource.routes, frozenset)


def test_server_values_join_the_context_keys():
    assert articles.server_values == {"owner_id": "user_id"}
    assert articles.context_keys == {"tenant_id", "user_id"}


# -- routes a resource does not serve are the framework's own 405 ---------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize(
    "resource",
    [
        Resource(Article, read=ArticleCard),
        Resource(
            Article, read=ArticleCard, create=ArticleDraft, routes=("page", "get")
        ),
    ],
)
async def test_a_route_the_resource_does_not_serve_is_the_frameworks_405(
    db_url, framework, resource
):
    await _seed(db_url)
    with _client(framework, resource) as client:
        posted = client.post("/articles", json={"title": "Hi", "slug": "hi"})
        deleted = client.delete("/articles/1")
        document = client.get(
            "/openapi.json" if framework == "fastapi" else "/schema/openapi.json"
        ).json()
    assert (posted.status_code, deleted.status_code) == (405, 405)
    operations = {method for path in document["paths"].values() for method in path} - {
        "parameters"
    }
    assert operations == {"get"}


# -- a body the model refuses stays the framework's own --------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_refused_body_is_the_frameworks_own_answer_and_saves_nothing(
    db_url, framework
):
    await _seed(db_url)
    with _errors_logged() as logged, _client(framework) as client:
        shouting = client.post(
            "/articles", json={"title": "HELLO", "slug": "hello", "author_id": 1}
        )
        extra = client.post(
            "/articles", json={"title": "Hi", "slug": "hi", "tenant_id": 8}
        )
    if framework == "fastapi":
        assert shouting.status_code == 422, shouting.text
        assert [error["loc"] for error in shouting.json()["detail"]] == [
            ["body", "title"]
        ]
        assert extra.status_code == 422, extra.text
        assert [error["loc"] for error in extra.json()["detail"]] == [
            ["body", "tenant_id"]
        ]
    else:
        assert shouting.status_code == 400, shouting.text
        assert [error["key"] for error in shouting.json()["extra"]] == ["title"]
        assert extra.status_code == 400, extra.text
        assert "tenant_id" in str(extra.json()["extra"])
    assert await _slugs() == []
    assert logged == []


# -- delete ------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_delete_of_a_row_another_scope_hides_is_404_and_keeps_the_row(
    db_url, framework
):
    await _seed(db_url)
    async with engines.session():
        await Article.create(title="Theirs", slug="theirs", tenant_id=8, owner_id=1)
    with _client(framework) as client:
        refused = client.delete("/articles/1")
    assert _answer(refused) == (
        404,
        PROBLEM,
        {
            "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
            "title": "Not found",
            "status": 404,
            "detail": "No Article has the id 1.",
        },
    )
    assert await _slugs() == ["theirs"]


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
# Postgres names the constraint of the table that points here: another table's,
# or, for a model that points at itself, one of the model's own.
@pytest.mark.parametrize("pointing", ["another table", "its own table"])
async def test_a_delete_another_rows_key_blocks_is_409_with_no_field(
    db_url, framework, pointing
):
    await _seed(db_url)
    async with engines.session():
        if pointing == "another table":
            await Article.create(
                title="Kept", slug="kept", tenant_id=7, owner_id=3, author_id=1
            )
            model, resource, path = Author, authors, "/authors"
        else:
            root = await Node.create(name="root")
            await Node.create(name="leaf", parent_id=root.id)
            model, resource, path = Node, nodes, "/nodes"
    with _errors_logged() as logged, _client(framework, resource, path) as client:
        refused = client.delete(f"{path}/1")
    assert _answer(refused) == (
        409,
        PROBLEM,
        _conflict("This change would leave a reference to a row that does not exist."),
    )
    async with engines.session():
        assert (await model.get(1)).id == 1
    assert logged == []


class DeleteWriter(Model):
    __ferro_table__ = "writes_delete_writer"

    id: int | None = Field(default=None, primary_key=True)
    active: bool


class DeleteNote(Model):
    """A note whose resource serves only notes by an active writer: its `where=` reads a related column."""

    __ferro_table__ = "writes_delete_note"
    __ferro_dtos__ = {"NoteCard": Read(lambda delete_note: (delete_note.id,))}

    id: int | None = Field(default=None, primary_key=True)
    writer_id: int = Field(foreign_key=DeleteWriter)

    writer: Relation[DeleteWriter] = Forward("writer_id")


notes_by_active_writers = Resource(
    DeleteNote,
    read=DeleteNote.dtos()["NoteCard"],
    routes=("page", "get", "delete"),
    where=lambda delete_note: delete_note.writer.active == True,  # noqa: E712
)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_delete_under_a_where_over_a_related_column_deletes_only_what_it_serves(
    db_url, framework
):
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        active = await DeleteWriter.create(active=True)
        retired = await DeleteWriter.create(active=False)
        served = await DeleteNote.create(writer_id=active.id)
        hidden = await DeleteNote.create(writer_id=retired.id)
    with (
        _errors_logged() as logged,
        _client(framework, notes_by_active_writers, "/notes") as client,
    ):
        deleted = client.delete(f"/notes/{served.id}")
        refused = client.delete(f"/notes/{hidden.id}")

    assert deleted.status_code == 204, deleted.text
    assert _answer(refused) == (
        404,
        PROBLEM,
        {
            "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
            "title": "Not found",
            "status": 404,
            "detail": f"No DeleteNote has the id {hidden.id}.",
        },
    )
    async with engines.session():
        assert [note.id for note in await DeleteNote.select().all()] == [hidden.id]
    assert logged == []


def _not_found_body(model: str, pk: int) -> dict[str, Any]:
    return {
        "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
        "title": "Not found",
        "status": 404,
        "detail": f"No {model} has the id {pk}.",
    }


class DeleteShade(BaseModel):
    width: int

    @field_validator("width")
    @classmethod
    def positive(cls, width: int) -> int:
        if width <= 0:
            raise ValueError("a shade has a width")
        return width


class DeleteLamp(Model):
    """A lamp whose stored shade the model's validator no longer accepts."""

    __ferro_table__ = "writes_delete_lamp"
    __ferro_dtos__ = {"LampCard": Read(lambda delete_lamp: (delete_lamp.id,))}

    id: int | None = Field(default=None, primary_key=True)
    shade: DeleteShade


class DeleteToken(Model):
    """A token whose secret column is still text on Postgres."""

    __ferro_table__ = "writes_delete_token"
    __ferro_dtos__ = {"TokenCard": Read(lambda delete_token: (delete_token.id,))}

    id: int | None = Field(default=None, primary_key=True)
    secret: SecretBytes


lamps = Resource(
    DeleteLamp, read=DeleteLamp.dtos()["LampCard"], routes=("page", "get", "delete")
)
tokens = Resource(
    DeleteToken, read=DeleteToken.dtos()["TokenCard"], routes=("page", "get", "delete")
)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_delete_of_a_row_whose_stored_json_no_longer_validates_deletes_it(
    db_url, framework
):
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await execute(
            'INSERT INTO "writes_delete_lamp" ("id", "shade") '
            """VALUES (1, '{"width": -3}')"""
        )
    with _errors_logged() as logged, _client(framework, lamps, "/lamps") as client:
        deleted = client.delete("/lamps/1")

    assert deleted.status_code == 204, deleted.text
    async with engines.session():
        assert (await fetch_one('SELECT count(*) AS n FROM "writes_delete_lamp"'))[
            "n"
        ] == 0
    assert logged == []


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_delete_of_a_row_with_a_text_column_declared_bytes_deletes_it(
    db_url, framework
):
    """The delete selects no column, so the bytes-over-text refusal of a fetch is not its answer."""
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await execute('DROP TABLE "writes_delete_token"')
        await execute(
            'CREATE TABLE "writes_delete_token" '
            '("id" integer PRIMARY KEY, "secret" varchar NOT NULL)'
        )
        await execute(
            """INSERT INTO "writes_delete_token" ("id", "secret") VALUES (1, 'x')"""
        )
    ferro.reset_engine()
    await ferro.connect(db_url)
    with _client(framework, tokens, "/tokens") as client:
        deleted = client.delete("/tokens/1")

    assert deleted.status_code == 204, deleted.text
    async with engines.session():
        assert (await fetch_one('SELECT count(*) AS n FROM "writes_delete_token"'))[
            "n"
        ] == 0


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_a_delete_inside_the_apps_plain_transaction_deletes_the_row(db_url):
    await _seed(db_url)
    async with engines.session():
        async with transaction():
            await authors.delete({}, 1)
        assert await Author.select().count() == 0


# -- a row another transaction moves out of reach while a write waits -----------------------


async def _while_another_transaction_moves_the_row(
    name: str, write: Any, move: Any
) -> Any:
    """Run `move` in a transaction that holds the row until `write` waits on it.

    The write starts once the row is moved but not committed, and the move
    commits once a backend named `name` waits on the row's lock, so the write
    meets the committed row. Returns what `write` returned or raised, and
    raises what the move raised, such as the write never waiting on the row.
    """
    moved = asyncio.Event()

    async def mover() -> None:
        async with engines.session(), transaction():
            await move()
            moved.set()
            await until_a_backend_waits_on_a_lock(name)

    async def writer() -> Any:
        await moved.wait()
        async with engines.session():
            return await write()

    moved_out, written = await asyncio.gather(mover(), writer(), return_exceptions=True)
    if isinstance(moved_out, BaseException):
        raise moved_out
    return written


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("write", ["delete", "update"])
@pytest.mark.parametrize("moved_by", ["the scope", "the where"])
async def test_a_write_waiting_on_a_row_moved_out_of_reach_is_404_and_keeps_it(
    db_url, write, moved_by
):
    url, name = named_url(db_url)
    await _seed(url)
    async with engines.session():
        await Article.create(title="Mine", slug="mine", tenant_id=7, owner_id=3)
    if moved_by == "the scope":
        resource, change = _articles(update=ArticleEdit), {"tenant_id": 8}
    else:
        resource = _articles(
            update=ArticleEdit,
            where=lambda article: article.published == True,  # noqa: E712
        )
        change = {"published": False}

    written = await _while_another_transaction_moves_the_row(
        name,
        lambda: (
            resource.delete(dict(CONTEXT), 1)
            if write == "delete"
            else resource.update(dict(CONTEXT), 1, {"title": "Ours"})
        ),
        lambda: Article.where(lambda article: article.id == 1).update(**change),
    )

    assert isinstance(written, Problem) and written.status == 404, written
    async with engines.session():
        assert (await Article.get(1)).title == "Mine"


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_delete_waiting_on_a_row_moved_to_a_hidden_related_row_is_404_and_keeps_it(
    db_url,
):
    """The note moves to a retired writer while the delete under `writer.active` waits."""
    url, name = named_url(db_url)
    await ferro.connect(url, auto_migrate=True)
    async with engines.session():
        active = await DeleteWriter.create(active=True)
        retired = await DeleteWriter.create(active=False)
        note = await DeleteNote.create(writer_id=active.id)

    deleted = await _while_another_transaction_moves_the_row(
        name,
        lambda: notes_by_active_writers.delete({}, note.id),
        lambda: DeleteNote.where(lambda delete_note: delete_note.id == note.id).update(
            writer_id=retired.id
        ),
    )

    assert isinstance(deleted, Problem) and deleted.status == 404, deleted
    async with engines.session():
        assert (await DeleteNote.get(note.id)).writer_id == retired.id


# -- a database role with less than every right -----------------------------------------

READER_PASSWORD = "writes-reader"


def _role_url(db_url: str, role: str) -> str:
    parsed = urlparse(db_url)
    netloc = (
        f"{quote(role, safe='')}:{quote(READER_PASSWORD, safe='')}@{parsed.hostname}"
    )
    if parsed.port:
        netloc += f":{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


async def _connect_as_reader(db_url: str, role: str, rights: str) -> None:
    """Create a login role with `rights` on the authors' table and connect it as `reader`."""
    async with engines.session():
        schema = (await fetch_one("SELECT current_schema() AS s"))["s"]
        await execute(
            f"CREATE ROLE \"{role}\" LOGIN NOSUPERUSER PASSWORD '{READER_PASSWORD}'"
        )
        await execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
        await execute(f'GRANT {rights} ON "writes_author" TO "{role}"')
    await ferro.connect(_role_url(db_url, role), name="reader")


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_role_that_may_read_and_delete_but_not_update_deletes(
    db_url, pg_role, framework
):
    await _seed(db_url)
    await _connect_as_reader(db_url, pg_role("deleter"), "SELECT, DELETE")
    with _client(framework, authors, "/authors", using="reader") as client:
        deleted = client.delete("/authors/1")

    assert deleted.status_code == 204, deleted.text
    async with engines.session():
        assert await Author.select().count() == 0


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_delete_policy_narrower_than_the_read_policy_is_404_and_keeps_the_row(
    db_url, pg_role, framework
):
    await _seed(db_url)
    async with engines.session():
        await execute('ALTER TABLE "writes_author" ENABLE ROW LEVEL SECURITY')
        for command, using in (("SELECT", "true"), ("UPDATE", "true")):
            await execute(
                f'CREATE POLICY "{command.lower()}_all" ON "writes_author" '
                f"FOR {command} USING ({using})"
            )
        await execute(
            'CREATE POLICY "delete_none" ON "writes_author" FOR DELETE USING (false)'
        )
    await _connect_as_reader(db_url, pg_role("narrow"), "SELECT, UPDATE, DELETE")
    with _client(framework, authors, "/authors", using="reader") as client:
        refused = client.delete("/authors/1")

    assert _answer(refused) == (404, PROBLEM, _not_found_body("Author", 1))
    async with engines.session():
        assert (await Author.get(1)).name == "Ada Lovelace"


# -- a create inside the app's own transaction ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_conflict_inside_the_apps_transaction_keeps_the_apps_earlier_write(
    db_url, framework
):
    await _seed(db_url)
    async with engines.session():
        await Article.create(title="Hello", slug="hello", tenant_id=7, owner_id=3)

    async def earlier_write() -> None:
        await Author.create(name="Grace Hopper")

    if framework == "fastapi":

        async def request_transaction():
            async with engines.session():
                answered: Problem | None = None
                async with transaction():
                    await earlier_write()
                    try:
                        yield
                    except Problem as problem:
                        answered = problem
                if answered is not None:
                    raise answered

        app: dict[str, Any] = {"dependency": request_transaction}
    else:

        class RequestTransaction(ASGIMiddleware):
            async def handle(self, scope, receive, send, next_app) -> None:
                async with engines.session():
                    async with transaction():
                        await earlier_write()
                        await next_app(scope, receive, send)

        app = {"middleware": RequestTransaction()}
    with _client(framework, **app) as client:
        refused = client.post(
            "/articles", json={"title": "Again", "slug": "hello", "author_id": 1}
        )
    assert _answer(refused) == (
        409,
        PROBLEM,
        _conflict("Another Article already has this slug.", "slug"),
    )
    async with engines.session():
        names = [author.name for author in await Author.select().order_by("id").all()]
    assert names == ["Ada Lovelace", "Grace Hopper"]
    assert await _slugs() == ["hello"]


# -- a create the where hides, and a context without a server value ----------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_create_the_where_hides_is_422_invalid_value_and_saves_nothing(
    db_url, framework
):
    await _seed(db_url)
    published = _articles(
        create=ArticleDraftPublished,
        where=lambda article: article.published == True,  # noqa: E712
    )
    with _client(framework, published) as client:
        refused = client.post(
            "/articles",
            json={"title": "Hi", "slug": "hi", "author_id": 1, "published": False},
        )
    assert _answer(refused) == (
        422,
        PROBLEM,
        _invalid("The new Article is outside the rows this resource serves."),
    )
    assert await _slugs() == []


async def without_user() -> dict[str, Any]:
    return {"tenant_id": 7}


async def user_none() -> dict[str, Any]:
    return {"tenant_id": 7, "user_id": None}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize("context", [without_user, user_none])
async def test_a_context_without_a_server_value_is_refused_and_saves_nothing(
    db_url, framework, context
):
    await _seed(db_url)
    body = {"title": "Hi", "slug": "hi", "author_id": 1}
    if framework == "fastapi":
        with _client(
            framework, context=context, raise_server_exceptions=True
        ) as client:
            with pytest.raises(ValueError) as refused:
                client.post("/articles", json=body)
        assert "'user_id'" in str(refused.value)
        assert "context=" in str(refused.value)
    else:
        with _errors_logged() as logged, _client(framework, context=context) as client:
            answered = client.post("/articles", json=body)
        assert answered.status_code == 500
        assert len(logged) == 1
        assert "'user_id'" in logged[0].getMessage()
    assert await _slugs() == []


def test_a_router_over_server_values_alone_without_context_is_refused():
    only_server_values = Resource(
        Article,
        read=ArticleCard,
        create=ArticleDraft,
        server_values={"owner_id": "user_id"},
    )
    for build in (
        lambda: FastAPIRouter(only_server_values),
        lambda: LitestarRouter(only_server_values, path="/articles"),
    ):
        with pytest.raises(TypeError) as refused:
            build()
        assert "context=" in str(refused.value)
        assert "'user_id'" in str(refused.value)


# -- a hand-written route ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_a_hand_written_route_creates_and_deletes_through_the_resource(db_url):
    await _seed(db_url)
    app = FastAPI()

    @app.post("/mine")
    async def mine() -> dict[str, Any]:
        async with engines.session():
            card = await articles.create(
                CONTEXT, {"title": "Hi", "slug": "hi", "author_id": None}
            )
            deleted = await articles.delete(CONTEXT, card.id)
        return {"card": card.model_dump(), "deleted": deleted}

    install(app)
    with FastAPIClient(app) as client:
        answered = client.post("/mine")
    assert answered.status_code == 200, answered.text
    assert answered.json() == {
        "card": {"id": 1, "title": "Hi", "slug": "hi", "tenant_id": 7, "owner_id": 3},
        "deleted": None,
    }
    assert await _slugs() == []


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_create_takes_a_model_input_and_a_resource_without_create_refuses_it(
    db_url,
):
    await _seed(db_url)
    async with engines.session():
        card = await articles.create(
            CONTEXT, ArticleDraft(title="Hi", slug="hi", author_id=1)
        )
        assert (card.tenant_id, card.owner_id) == (7, 3)
        with pytest.raises(TypeError, match="create="):
            await Resource(Article, read=ArticleCard).create({}, {"title": "Hi"})


# -- the OpenAPI document ---------------------------------------------------------------------


def test_each_apps_document_lists_the_write_routes_answers():
    fastapi = FastAPIClient(_fastapi(articles, "/articles")).get("/openapi.json").json()
    with LitestarClient(app=_litestar(articles, "/articles")) as client:
        litestar = client.get("/schema/openapi.json").json()
    for document, item in ((fastapi, "/articles/{id}"), (litestar, "/articles/{id}")):
        posted = document["paths"]["/articles"]["post"]["responses"]
        deleted = document["paths"][item]["delete"]["responses"]
        assert {"201", "409", "422"} <= set(posted), posted
        assert posted["201"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ArticleCard"
        }
        assert PROBLEM in posted["409"]["content"]
        assert PROBLEM in posted["422"]["content"]
        assert {"204", "404", "409"} <= set(deleted), deleted
        assert PROBLEM in deleted["404"]["content"]
        assert PROBLEM in deleted["409"]["content"]
    # The body's schema is Ferro's on both, an included router's route too.
    assert (
        fastapi["components"]["schemas"]["ArticleDraft"]
        == litestar["components"]["schemas"]["ArticleDraft"]
    )
    validation = fastapi["paths"]["/articles"]["post"]["responses"]["422"]["content"]
    assert validation["application/json"]["schema"] == {
        "$ref": "#/components/schemas/HTTPValidationError"
    }


@pytest.mark.parametrize("nested", [False, True], ids=["included", "nested"])
def test_a_router_the_app_includes_out_of_its_schema_is_left_out_of_the_document(
    nested,
):
    app = FastAPI()
    served = FastAPIRouter(articles, prefix="/articles", context=tenant_context)
    if nested:
        outer = APIRouter()
        outer.include_router(served)
        app.include_router(outer, include_in_schema=False)
    else:
        app.include_router(served, include_in_schema=False)
    install(app)
    document = FastAPIClient(app).get("/openapi.json").json()
    assert document["paths"] == {}
    assert "ArticleDraft" not in document.get("components", {}).get("schemas", {})
