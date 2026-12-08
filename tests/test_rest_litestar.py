"""A hand-written Litestar handler taking a model input class as its body.

```python
@post("/articles")
async def create_article(data: ArticleCreate) -> ArticleRead:
    article = data.create_instance(owner_id=9)
    ...

app = Litestar(route_handlers=[create_article], plugins=[FerroPlugin()])
```

`FerroPlugin()` decodes the body, answers a key or model refusal as
Litestar's own 400 under the key the client sent, names nested definitions
`<Name>-In` and `<Name>-Out` in the document and refuses a schema-name clash
when the app starts. Litestar's own answer for the same body, on a route whose
body is a Pydantic class, is the oracle for every 400.
"""

import asyncio
import json
import logging
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Literal

import pytest
import msgspec
from litestar import Litestar, Response, get, patch, post
from litestar.enums import RequestEncodingType
from litestar.exceptions import ImproperlyConfiguredException
from litestar.params import Body, JSONBody
from litestar.plugins import InitPlugin, OpenAPISchemaPlugin
from litestar.testing import TestClient
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    TypeAdapter,
    ValidationError,
    create_model,
    model_validator,
)
from pydantic import Field as PydanticField

import ferro
import ferro.rest.litestar as litestar_piece
from ferro import Field, Model, ModelInput, ModelReader, ModelUpdate, Read
from ferro.rest.litestar import FerroPlugin

# Litestar 2.25 asks a bare `data:` for a body marker, and the bare form is
# tested; the marker its path parameters ask for is not in Litestar 2.23.
pytestmark = [
    pytest.mark.filterwarnings("ignore:.*Reserved kwarg 'data' declared without"),
    pytest.mark.filterwarnings("ignore:.*declared using deprecated inferred style"),
    pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality"),
]

VALIDATED: list[str] = []
"""Each run of a validator a reader row must not run on the way out."""


def _count(value: str) -> str:
    VALIDATED.append(value)
    return value


LsTitle = Annotated[str, AfterValidator(_count)]
"""A title whose validator counts its runs; the model and its DTOs declare it alike."""


class LsCard(BaseModel):
    number: str


class LsCat(BaseModel):
    kind: Literal["cat"]
    lives: int


class LsDog(BaseModel):
    kind: Literal["dog"]
    good: bool


LsPet = Annotated[LsCat | LsDog, PydanticField(discriminator="kind")]


class LsArticle(Model):
    __ferro_table__ = "ls_article"
    __ferro_dtos__ = {
        "LsArticleRead": Read(
            lambda ls_article: (
                ls_article.id,
                ls_article.title,
                ls_article.card,
                ls_article.pet,
            )
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    title: LsTitle
    body: str = ""
    card: LsCard | None = None
    pet: LsPet | None = None
    owner_id: int = Field(default=1, gt=0)
    is_admin: bool = False
    rank: int = Field(default=1, gt=0, alias="rankNo")
    summary: str = Field(default="", max_length=3)

    @model_validator(mode="after")
    def _count_rows(self) -> "LsArticle":
        VALIDATED.append("row")
        return self


class LsArticleCreate(ModelInput[LsArticle]):
    title: LsTitle
    body: str
    card: LsCard | None
    pet: LsPet | None


class LsArticleEdit(ModelUpdate[LsArticle]):
    title: LsTitle
    rank: int


class LsArticleSummarised(ModelInput[LsArticle]):
    title: LsTitle
    summary: str


def _reader(made: type) -> type[ModelReader[Any]]:
    """An entry of `Model.dtos()`, narrowed to a reader as a caller narrows it."""
    assert issubclass(made, ModelReader)
    return made


ls_article_read = _reader(LsArticle.dtos()["LsArticleRead"])

SEEN: list[Any] = []
"""What each handler received, or the row it built."""

FIX = (
    "Fix it: Litestar(..., plugins=[FerroPlugin()]), with FerroPlugin "
    "imported from ferro.rest.litestar."
)


@post("/articles")
async def create_article(data: LsArticleCreate) -> ls_article_read:  # ty: ignore[invalid-type-form]
    SEEN.append(data)
    article = data.create_instance(owner_id=9)
    SEEN.append(article)
    return ls_article_read.model_construct(
        id=7, title=article.title, card=article.card, pet=article.pet
    )


@post("/marked")
async def create_marked(data: JSONBody[LsArticleCreate]) -> dict[str, Any]:
    SEEN.append(data)
    return dict(data)


@post("/plain")
async def plain() -> None:
    LsCard(number=5)  # ty: ignore[invalid-argument-type]


@post("/articles/own-error")
async def own_error(data: JSONBody[LsArticleCreate]) -> None:
    LsArticle(title=5)  # ty: ignore[invalid-argument-type]


@post("/articles/threaded")
async def threaded(data: JSONBody[LsArticleCreate]) -> None:
    try:
        await asyncio.to_thread(data.create_instance, id=7)
    except ValidationError as error:
        raise error.with_traceback(None)


@post("/articles/server")
async def server_value(data: JSONBody[LsArticleCreate]) -> None:
    SEEN.append(data.create_instance(owner_id=-7))


@post("/articles/summarised")
async def summarised(data: JSONBody[LsArticleSummarised]) -> None:
    SEEN.append(data.create_instance(summary="far too long"))


@post("/articles/by-hand")
async def built_by_hand() -> None:
    LsArticleSummarised(title="t", summary="far too long").create_instance()


@post("/articles/by-hand/validated")
async def validated_by_hand() -> None:
    sent = {"title": "t", "summary": "far too long"}
    TypeAdapter(LsArticleSummarised).validate_python(sent).create_instance()


@patch("/articles/{pk:int}")
async def update_article(pk: int, data: JSONBody[LsArticleEdit]) -> None:
    async with ferro.engines.session():
        row = await LsArticle.get(pk)
        await row.save(only=data.update_instance(row))


MsgpackBody = Body(media_type=RequestEncodingType.MESSAGEPACK)
"""A body sent as MessagePack, which Litestar decodes before Ferro's decoder."""


@post("/articles/msgpack")
async def create_msgpack(data: Annotated[LsArticleCreate, MsgpackBody]) -> None:
    SEEN.append(data.create_instance(owner_id=9))


@patch("/articles/{pk:int}/msgpack")
async def update_msgpack(pk: int, data: Annotated[LsArticleEdit, MsgpackBody]) -> None:
    async with ferro.engines.session():
        row = await LsArticle.get(pk)
        await row.save(only=data.update_instance(row))


def _msgpack(sent: dict[str, Any]) -> dict[str, Any]:
    """A request's keyword arguments that send `sent` as MessagePack."""
    return {
        "content": msgspec.msgpack.encode(sent),
        "headers": {"content-type": "application/x-msgpack"},
    }


@get("/articles/{pk:int}")
async def read_article(pk: int) -> ls_article_read:  # ty: ignore[invalid-type-form]
    async with ferro.engines.session():
        return await ls_article_read.get(pk)


@get("/articles")
async def read_articles() -> list[ls_article_read]:  # ty: ignore[invalid-type-form]
    async with ferro.engines.session():
        return await ls_article_read.all()


ROUTES = [
    create_article,
    create_marked,
    plain,
    own_error,
    threaded,
    server_value,
    summarised,
    built_by_hand,
    validated_by_hand,
    update_article,
    create_msgpack,
    update_msgpack,
    read_article,
    read_articles,
]


class LsControl(BaseModel):
    """A body Litestar parses itself: the oracle for Litestar's own answer."""

    model_config = ConfigDict(extra="forbid")
    title: str
    body: str = ""


class LsControlRank(BaseModel):
    """The oracle for a refused aliased value: the model's own rule on `rank`."""

    title: str = ""
    rank: int = PydanticField(default=1, gt=0, alias="rankNo")


@post("/control")
async def control(data: JSONBody[LsControl]) -> None:
    return None


@patch("/control/{pk:int}")
async def control_rank(pk: int, data: JSONBody[LsControlRank]) -> None:
    return None


def _app(*, plugin: bool = True, **config: Any) -> Litestar:
    return Litestar(
        route_handlers=[*ROUTES, control, control_rank],
        plugins=[FerroPlugin()] if plugin else [],
        **config,
    )


@contextmanager
def _logged() -> Iterator[list[logging.LogRecord]]:
    """The records `ferro.rest` logs at ERROR; Litestar resets the root handlers at startup."""
    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    keep = Keep(logging.ERROR)
    logger = logging.getLogger("ferro.rest")
    logger.addHandler(keep)
    try:
        yield records
    finally:
        logger.removeHandler(keep)


# A model input only ever served by apps without the plugin.
class LsArticleBare(ModelInput[LsArticle]):
    title: LsTitle


# A model input served by an app with the plugin, then by one without it.
class LsArticleShared(ModelInput[LsArticle]):
    title: LsTitle


def _bare_app(model_input: type, *, plugin: bool) -> tuple[Litestar, list[int]]:
    ran: list[int] = []

    @post("/bare", signature_namespace={"model_input": model_input})
    async def bare(data: JSONBody[model_input]) -> dict[str, Any]:  # ty: ignore[invalid-type-form]
        ran.append(1)
        return dict(data)

    return Litestar([bare], plugins=[FerroPlugin()] if plugin else []), ran


def test_the_plugin_is_an_init_plugin_and_a_schema_plugin_and_no_dto():
    assert isinstance(FerroPlugin(), InitPlugin)
    assert isinstance(FerroPlugin(), OpenAPISchemaPlugin)
    assert not hasattr(litestar_piece, "FerroDTO")


@pytest.mark.parametrize("served_first", [False, True], ids=["never", "by-another-app"])
def test_without_the_plugin_a_body_request_is_refused_naming_ferroplugin(served_first):
    model_input = LsArticleShared if served_first else LsArticleBare
    if served_first:
        app, ran = _bare_app(model_input, plugin=True)
        with TestClient(app) as client:
            assert client.post("/bare", json={"title": "t"}).status_code == 201
    app, ran = _bare_app(model_input, plugin=False)
    with _logged() as records, TestClient(app) as client:
        response = client.post("/bare", json={"title": "t"})
    assert response.status_code == 500, response.text
    assert "Unsupported type" not in response.text
    assert ran == []
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (
            logging.ERROR,
            f"{model_input.__name__} is a Ferro model input, and this Litestar app "
            "has no FerroPlugin to decode it. " + FIX,
        )
    ]


SENT = {
    "title": "t",
    "body": "b",
    "card": {"number": "4242"},
    "pet": {"kind": "cat", "lives": 9},
}


def test_a_bare_and_a_marked_body_reach_the_handler_as_the_class():
    SEEN.clear()
    with TestClient(_app()) as client:
        VALIDATED.clear()
        response = client.post("/articles", json=SENT)
        sent_row = list(VALIDATED)
        marked = client.post("/marked", json={"title": "t"})
    assert response.status_code == 201, response.text
    body, article, data = SEEN
    assert isinstance(body, LsArticleCreate) and dict(body) == SENT
    built = LsArticle(
        title="t",
        body="b",
        card=LsCard(number="4242"),
        pet=LsCat(kind="cat", lives=9),
        owner_id=9,
    )
    assert article.model_dump() == built.model_dump()
    assert response.json() == {
        "id": 7,
        **{k: SENT[k] for k in ("title", "card", "pet")},
    }
    # The row ran the model's validators once, in create_instance; the reader none.
    assert sent_row == ["t", "row"]
    assert marked.status_code == 201, marked.text
    assert isinstance(data, LsArticleCreate) and marked.json() == {"title": "t"}


@pytest.mark.parametrize(
    ("path", "sent"),
    [
        ("/marked", {"json": {"title": "t", "is_admin": True}}),
        ("/marked", {"json": {"title": "t", "nope": 1}}),
        (
            "/marked",
            {"content": b"{not json", "headers": {"content-type": "application/json"}},
        ),
        ("/articles", {"json": {"title": 5}}),
        ("/articles", {"json": {"body": "b"}}),
    ],
    ids=["unlisted", "unknown", "malformed", "model-refused", "missing"],
)
def test_a_refusal_is_litestars_own_400_for_a_pydantic_body(path, sent):
    SEEN.clear()
    with TestClient(_app()) as client:
        ours = client.post(path, **sent)
        theirs = client.post("/control", **sent)
    assert ours.status_code == theirs.status_code == 400, ours.text
    # The answers differ only in the path the detail names.
    detail = theirs.json()["detail"].replace("/control", path)
    assert ours.json() == {**theirs.json(), "detail": detail}
    # A key the class does not list stops the body before the handler runs.
    assert len(SEEN) == (0 if path == "/marked" else 1)


@pytest.mark.parametrize(
    "sent", [{"title": 5}, {"body": "b"}], ids=["refused", "missing"]
)
def test_a_messagepack_body_is_refused_as_the_json_one_is(sent):
    with TestClient(_app()) as client:
        ours = client.post("/articles/msgpack", **_msgpack(sent))
        as_json = client.post("/articles", json=sent)
    assert ours.status_code == as_json.status_code == 400, ours.text
    detail = as_json.json()["detail"].replace("/articles", "/articles/msgpack")
    assert ours.json() == {**as_json.json(), "detail": detail}


def test_a_body_built_by_keyword_in_code_is_the_servers_500():
    with _logged() as records, TestClient(_app()) as client:
        response = client.post("/articles/by-hand")
    assert response.status_code == 500, response.text
    assert "far too long" not in response.text and "extra" not in response.json()
    assert [r.getMessage().split(",")[0] for r in records] == [
        "LsArticle refused values the client did not send"
    ]


def test_a_body_validated_in_the_handler_is_the_clients_400():
    with TestClient(_app()) as client:
        response = client.post("/articles/by-hand/validated")
    assert response.status_code == 400, response.text
    assert response.json()["extra"] == [
        {"message": "String should have at most 3 characters", "key": "summary"}
    ]


def test_a_key_named_like_a_query_parameter_carries_litestars_source():
    with TestClient(_app()) as client:
        ours = client.post("/articles?title=q", json={"title": 5})
        theirs = client.post("/control?title=q", json={"title": 5})
    assert ours.status_code == theirs.status_code == 400, ours.text
    assert theirs.json()["extra"][0]["source"] == "query"
    detail = theirs.json()["detail"].replace("/control", "/articles")
    assert ours.json() == {**theirs.json(), "detail": detail}


def test_a_missing_listed_field_is_a_400_at_its_key():
    with TestClient(_app()) as client:
        response = client.post("/articles", json={"body": "b"})
    assert response.status_code == 400
    assert response.json()["extra"] == [{"message": "Field required", "key": "title"}]


def test_a_refusal_from_a_thread_without_its_traceback_is_still_the_400():
    with TestClient(_app()) as client:
        response = client.post("/articles/threaded", json={"title": 5})
    assert response.status_code == 400, response.text
    assert response.json()["extra"] == [
        {"message": "Input should be a valid string", "key": "title"}
    ]


def test_the_piece_reads_no_traceback_or_frame():
    source = open(litestar_piece.__file__).read()
    assert "__traceback__" not in source and "tb_frame" not in source
    assert "inspect" not in source and "sys._getframe" not in source


@pytest.mark.parametrize(
    ("path", "key", "value"),
    [
        ("/articles/server", "owner_id", "-7"),
        ("/articles/summarised", "summary", "far too long"),
    ],
)
def test_a_server_value_the_model_refuses_is_a_500_never_a_400(path, key, value):
    with _logged() as records, TestClient(_app()) as client:
        response = client.post(path, json={"title": "t"})
    assert response.status_code == 500, response.text
    assert value not in response.text and "extra" not in response.json()
    dto = "LsArticleCreate" if key == "owner_id" else "LsArticleSummarised"
    [record] = records
    assert record.levelno == logging.ERROR
    assert record.getMessage() == (
        "LsArticle refused values the client did not send, so Ferro answers this as "
        "a server error rather than show them to the client in a 400. The value at "
        f"{key} came from the server: fix the server values passed to "
        f"{dto}.create_instance()."
    )
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], ValidationError)


def _teapot(request: Any, error: Exception) -> Response[Any]:
    return Response({"own": True}, status_code=418)


def test_any_other_validation_error_gets_the_apps_answer_without_the_plugin():
    with TestClient(_app(plugin=False)) as client:
        without = [client.post("/plain"), client.post("/articles/own-error", json={})]
    with TestClient(_app(plugin=False)) as client:
        # Without the plugin, Litestar cannot decode a model input at all.
        assert (
            client.post("/articles/own-error", json={"title": "t"}).status_code == 500
        )
    with TestClient(_app()) as client:
        ours = [
            client.post("/plain"),
            client.post("/articles/own-error", json={"title": "t"}),
        ]
    assert (
        [r.status_code for r in ours] == [r.status_code for r in without] == [500, 500]
    )
    assert [r.json() for r in ours] == [r.json() for r in without]
    with TestClient(_app(exception_handlers={ValueError: _teapot})) as client:
        assert client.post("/plain").status_code == 418
        assert (
            client.post("/articles/own-error", json={"title": "t"}).status_code == 418
        )
        # Litestar's own 400 is a `ValueError` too, so the app's handler takes
        # a model's refusal exactly as it takes Litestar's for a Pydantic body.
        refused = client.post("/articles/threaded", json={"title": 5})
        theirs = client.post("/control", json={"title": 5})
        assert refused.status_code == theirs.status_code == 418
        assert refused.json() == theirs.json()


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_an_update_changes_only_the_sent_columns(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        saved = LsArticle(title="old", body="kept")
        await saved.save()
    with TestClient(_app()) as client:
        response = client.patch(f"/articles/{saved.id}", json={"title": "new"})
    assert response.status_code == 200, response.text
    async with ferro.engines.session():
        stored = await LsArticle.get(saved.id)
        assert (stored.title, stored.body) == ("new", "kept")


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_an_empty_update_body_answers_200_and_leaves_the_row(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        saved = LsArticle(title="old", body="kept")
        await saved.save()
    with TestClient(_app()) as client:
        response = client.patch(f"/articles/{saved.id}", json={})
    assert response.status_code == 200, response.text
    async with ferro.engines.session():
        stored = await LsArticle.get(saved.id)
        assert (stored.title, stored.body) == ("old", "kept")


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("encoding", ["json", "msgpack"])
async def test_an_update_the_model_refuses_is_litestars_400_at_the_sent_key(
    db_url, encoding
):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        saved = LsArticle(title="old")
        await saved.save()
    path = f"/articles/{saved.id}" + ("/msgpack" if encoding == "msgpack" else "")
    with TestClient(_app()) as client:
        answers = [
            (
                client.patch(
                    path,
                    **(_msgpack(sent) if encoding == "msgpack" else {"json": sent}),
                ),
                client.patch(f"/control/{saved.id}", json=sent),
            )
            for sent in ({"title": 5}, {"rankNo": -5})
        ]
    keys = []
    for ours, theirs in answers:
        assert ours.status_code == theirs.status_code == 400, ours.text
        detail = f"Validation failed for PATCH {path}"
        assert ours.json() == {**theirs.json(), "detail": detail}
        keys.append(ours.json()["extra"])
    assert keys == [
        [{"message": "Input should be a valid string", "key": "title"}],
        [{"message": "Input should be greater than 0", "key": "rankNo"}],
    ]
    async with ferro.engines.session():
        kept = await LsArticle.get(saved.id)
        assert (kept.title, kept.rank) == ("old", 1)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_reader_rows_are_sent_as_stored_with_no_validator_run(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        for title in ("one", "two"):
            await LsArticle(title=title, card=LsCard(number="1")).save()
        stored = await ls_article_read.all()
    app = _app()
    VALIDATED.clear()
    with TestClient(app) as client:
        key = stored[0].model_dump()["id"]
        one = client.get(f"/articles/{key}")
        every = client.get("/articles")
    assert one.status_code == every.status_code == 200
    assert one.json() == stored[0].model_dump(mode="json")
    assert every.json() == [row.model_dump(mode="json") for row in stored]
    assert VALIDATED == []
    responses = app.openapi_schema.to_schema()["paths"]["/articles"]["get"]["responses"]
    assert responses["200"]["content"]["application/json"]["schema"] == {
        "type": "array",
        "items": {"$ref": "#/components/schemas/LsArticleRead"},
    }


def _schema_of(document: dict[str, Any], path: str, method: str, part: str) -> Any:
    operation = document["paths"][path][method]
    found = operation["requestBody"] if part == "body" else operation["responses"][part]
    return found["content"]["application/json"]["schema"]


def _assert_ferro_components(document: dict[str, Any]) -> None:
    schemas = document["components"]["schemas"]
    ref = "#/components/schemas/"
    assert _schema_of(document, "/articles", "post", "body") == {
        "$ref": f"{ref}LsArticleCreate"
    }
    assert _schema_of(document, "/articles", "post", "201") == {
        "$ref": f"{ref}LsArticleRead"
    }
    assert _schema_of(document, "/articles/{pk}", "get", "200") == {
        "$ref": f"{ref}LsArticleRead"
    }
    for name in ("LsCard", "LsCat", "LsDog"):
        assert name not in schemas
        for side in ("In", "Out"):
            assert schemas[f"{name}-{side}"]["title"] == f"{name}-{side}"
    for top, side in (("LsArticleCreate", "In"), ("LsArticleRead", "Out")):
        card, pet = (
            schemas[top]["properties"]["card"],
            schemas[top]["properties"]["pet"],
        )
        assert {"$ref": f"{ref}LsCard-{side}"} in card["anyOf"]
        [union] = [choice for choice in pet["anyOf"] if "discriminator" in choice]
        assert union["discriminator"]["mapping"] == {
            "cat": f"{ref}LsCat-{side}",
            "dog": f"{ref}LsDog-{side}",
        }
    # The update schema itself, each nested definition renamed `<Name>-In`.
    update = TypeAdapter(LsArticleEdit).json_schema()
    update.pop("$defs", None)
    renamed = re.sub(r'"#/\$defs/(\w+)"', rf'"{ref}\1-In"', json.dumps(update))
    assert schemas["LsArticleEdit"] == json.loads(renamed)
    assert "required" not in schemas["LsArticleEdit"]
    assert schemas["LsArticleEdit"]["properties"]["title"] == {
        "title": "Title",
        "type": "string",
    }


def test_the_document_names_ferros_schemas_and_keeps_them_after_a_later_route():
    app = _app()
    _assert_ferro_components(app.openapi_schema.to_schema())

    @get("/later")
    async def later() -> dict[str, int]:
        return {"n": 1}

    app.register(later)
    with TestClient(app) as client:
        document = client.get("/schema/openapi.json").json()
    assert "/later" in document["paths"]
    _assert_ferro_components(document)


def test_one_dto_on_two_routes_is_one_component_and_starts():
    @post("/again")
    async def again(data: JSONBody[LsArticleCreate]) -> None:
        return None

    app = _app()
    app.register(again)
    with TestClient(app) as client:
        document = client.get("/schema/openapi.json").json()
    assert _schema_of(document, "/again", "post", "body") == {
        "$ref": "#/components/schemas/LsArticleCreate"
    }
    assert _schema_of(document, "/articles", "post", "body") == {
        "$ref": "#/components/schemas/LsArticleCreate"
    }


class _NamedLikeTheDto(BaseModel):
    other: int


_NamedLikeTheDto.__name__ = _NamedLikeTheDto.__qualname__ = "LsArticleCreate"

LsOtherCard = create_model("LsCard", serial=(int, ...))


class LsOtherArticle(Model):
    __ferro_table__ = "ls_other_article"

    id: int | None = Field(default=None, primary_key=True)
    card: LsOtherCard | None = None  # ty: ignore[invalid-type-form]


class LsOtherCreate(ModelInput[LsOtherArticle]):
    card: LsOtherCard | None  # ty: ignore[invalid-type-form]


@post("/named-like-it")
async def named_like_it(data: JSONBody[_NamedLikeTheDto]) -> None:
    return None


@post("/others")
async def create_other(data: JSONBody[LsOtherCreate]) -> None:
    return None


def _refusal(error: BaseException) -> ImproperlyConfiguredException:
    """The refusal inside the exception group a failed startup raises."""
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    assert isinstance(error, ImproperlyConfiguredException)
    return error


@pytest.mark.parametrize(
    ("route", "detail"),
    [
        (
            named_like_it,
            "The OpenAPI schema name 'LsArticleCreate' belongs to two different "
            "schemas: the body of the DTO LsArticleCreate on LsArticle, and the class "
            f"{__name__}.LsArticleCreate. Rename one of them: a DTO in its model's "
            "__ferro_dtos__, a class where it is defined.",
        ),
        (
            create_other,
            "The OpenAPI schema name 'LsCard-In' belongs to two different schemas: the "
            "class LsCard nested in the body of the DTO LsArticleCreate on LsArticle, "
            "and the class LsCard nested in the body of the DTO LsOtherCreate on "
            "LsOtherArticle. Rename one of them: a DTO in its model's __ferro_dtos__, "
            "a class where it is defined.",
        ),
    ],
    ids=["app-class", "nested-class"],
)
def test_a_schema_name_clash_stops_the_app_at_startup(route, detail):
    app = _app()
    app.register(route)
    with pytest.raises(BaseException) as refused:
        with TestClient(app):
            pass
    assert _refusal(refused.value).detail == detail


def test_without_litestar_the_piece_names_its_extra_and_ferro_still_imports():
    script = (
        "import sys\n"
        "sys.modules['litestar'] = None\n"
        "import ferro, ferro.rest, ferro.model_input\n"
        "try:\n"
        "    import ferro.rest.litestar\n"
        "except ImportError as error:\n"
        "    print(error)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert 'pip install "ferro-orm[litestar]"' in result.stdout


class LsPage(Model):
    __ferro_table__ = "ls_page"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    slug: str = Field(default="", max_length=10)
    owner_id: int = 0

    @model_validator(mode="before")
    @classmethod
    def _slug_from_title(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("title") == "drop":
            # Breaks the row patch() hands it: the developer's bug, never the client's.
            return {key: value for key, value in data.items() if key != "title"}
        if isinstance(data, dict) and "title" in data:
            return {**data, "slug": str(data["title"]).lower().replace(" ", "-")}
        return data

    @model_validator(mode="after")
    def _not_bad(self) -> "LsPage":
        if self.title == "bad":
            raise ValueError("title is bad")
        return self


class LsPageCreate(ModelInput[LsPage]):
    title: str


class LsPageEdit(ModelUpdate[LsPage]):
    title: str


class LsPageControl(BaseModel):
    """A body Litestar parses itself, refused as a whole as `LsPage` refuses one."""

    title: str

    @model_validator(mode="after")
    def _not_bad(self) -> "LsPageControl":
        if self.title == "bad":
            raise ValueError("title is bad")
        return self


# Each update builds the row as a fetch returns it, so it needs no database.
@post("/pages")
async def create_page(data: LsPageCreate) -> None:
    data.create_instance()


@post("/pages/owned")
async def create_owned_page(data: LsPageCreate) -> None:
    data.create_instance(owner_id=7)


@post("/pages/built")
async def create_built_page() -> None:
    LsPageCreate(title="bad").create_instance()


@patch("/pages/{pk:int}")
async def update_page(pk: int, data: LsPageEdit) -> None:
    data.update_instance(LsPage(id=pk, title="short"))


@patch("/pages/{pk:int}/built")
async def update_built_page(pk: int) -> None:
    LsPageEdit(title="bad").update_instance(LsPage(id=pk, title="short"))


@post("/pages/control")
async def control_page(data: JSONBody[LsPageControl]) -> None:
    return None


def _pages_app() -> Litestar:
    return Litestar(
        route_handlers=[
            create_page,
            create_owned_page,
            create_built_page,
            update_page,
            update_built_page,
            control_page,
        ],
        plugins=[FerroPlugin()],
    )


# The client sent only the title; the model validator derived a slug the
# column refuses, so the fix is the validator's, on a create and an update.
@pytest.mark.parametrize(
    ("method", "path"), [("POST", "/pages"), ("PATCH", "/pages/1")]
)
def test_a_column_a_model_validator_derives_is_a_500_naming_it(method, path):
    with _logged() as records, TestClient(_pages_app()) as client:
        response = client.request(method, path, json={"title": "A Much Longer Title"})
    assert response.status_code == 500, response.text
    assert "a-much-longer-title" not in response.text
    [record] = records
    assert record.getMessage() == (
        "LsPage refused values the client did not send, so Ferro answers this as a "
        "server error rather than show them to the client in a 400. The value at "
        "slug was set by the model validator LsPage._slug_from_title. Change "
        "LsPage._slug_from_title so it gives slug a value LsPage accepts."
    )


# A before model validator that breaks the row patch() reads is the
# developer's bug: patch() raises a TypeError naming it, never a 400.
def test_a_validator_that_breaks_the_patch_row_is_a_500_naming_it():
    raised: list[Exception] = []

    def caught(request: Any, error: Exception) -> Response[None]:
        raised.append(error)
        return Response(None, status_code=500)

    app = Litestar(
        route_handlers=[update_page],
        plugins=[FerroPlugin()],
        exception_handlers={TypeError: caught},
    )
    with _logged() as records, TestClient(app) as client:
        response = client.patch("/pages/1", json={"title": "drop"})
    assert response.status_code == 500, response.text
    assert records == []
    [error] = raised
    assert (
        str(error)
        == "patch() cannot read the row the model validator LsPage._slug_from_title returned: it is a dict without title, and patch() needs a dict holding every field it sends. Change LsPage._slug_from_title to return the row it was given as a dict, with every field in it."
    )


# A refusal with no place is about the body as a whole: the client's 400, as
# Litestar answers its own body, when the body came from the request.
@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/pages"), ("POST", "/pages/owned"), ("PATCH", "/pages/1")],
    ids=["create", "create-with-server-values", "update"],
)
def test_a_refusal_of_the_body_as_a_whole_is_litestars_own_400(method, path):
    with TestClient(_pages_app()) as client:
        response = client.request(method, path, json={"title": "bad"})
        control = client.post("/pages/control", json={"title": "bad"})
    assert response.status_code == control.status_code == 400, response.text
    detail = control.json()["detail"].replace("POST /pages/control", f"{method} {path}")
    assert response.json() == {**control.json(), "detail": detail}


@pytest.mark.parametrize(
    ("method", "path", "dto"),
    [
        ("POST", "/pages/built", "LsPageCreate"),
        ("PATCH", "/pages/1/built", "LsPageEdit"),
    ],
    ids=["create", "update"],
)
def test_a_refusal_of_a_built_body_as_a_whole_is_a_500(method, path, dto):
    with _logged() as records, TestClient(_pages_app()) as client:
        response = client.request(method, path)
    assert response.status_code == 500, response.text
    [record] = records
    assert record.getMessage() == (
        "LsPage refused values the client did not send, so Ferro answers this as a "
        "server error rather than show them to the client in a 400. The row was "
        "refused as a whole, and the code that built the body gave its values: fix "
        f"the values passed to {dto}()."
    )
