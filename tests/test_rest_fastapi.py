"""A hand-written FastAPI route taking a model input class as its body.

```python
@app.post("/articles")
async def create_article(body: ArticleCreate):
    article = body.create_instance(owner_id=9)
    ...

install(app)
```

`install(app)` answers a model refusal from `create_instance` or
`update_instance` as FastAPI's own 422 at `("body", ...)`, names nested input
definitions `<Name>-In` in the document and refuses a schema-name clash when
the app starts. FastAPI's own answer for the same body, on a route whose body
FastAPI parses itself, is the oracle for every 422.
"""

import asyncio
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import (
    TypeAdapter,
    AfterValidator,
    BaseModel,
    ConfigDict,
    ValidationError,
    model_validator,
)
from pydantic import Field as PydanticField

import ferro
from ferro import Field, Model, ModelInput, ModelReader, ModelUpdate, Read
from ferro.rest import fastapi as fastapi_piece
from ferro.rest.fastapi import install


class Card(BaseModel):
    number: str
    cvv: str = PydanticField(default="", exclude=True)


class Cat(BaseModel):
    kind: Literal["cat"]
    lives: int


class Dog(BaseModel):
    kind: Literal["dog"]
    good: bool


Pet = Annotated[Cat | Dog, PydanticField(discriminator="kind")]


class RestArticle(Model):
    __ferro_table__ = "rest_article"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    card: Card | None = None
    pet: Pet | None = None
    owner_id: int = 0
    is_admin: bool = False
    rank: int = Field(default=1, gt=0, alias="rankNo")


class ArticleCreate(ModelInput[RestArticle]):
    title: str
    body: str
    card: Card | None
    pet: Pet | None


class ControlBody(BaseModel):
    """A body FastAPI parses itself: the oracle for FastAPI's own answer."""

    model_config = ConfigDict(extra="forbid")
    title: str
    body: str = ""


def _app(*, installed: bool = True, extra=None) -> FastAPI:
    app = FastAPI()

    @app.post("/articles")
    async def create_article(body: ArticleCreate) -> dict:
        assert isinstance(body, ArticleCreate)
        return json.loads(body.create_instance(owner_id=9).model_dump_json())

    @app.get("/card")
    async def read_card() -> Card:
        return Card(number="1", cvv="2")

    @app.post("/control")
    async def control(payload: ControlBody):
        return payload

    @app.post("/articles/caught")
    async def caught(body: ArticleCreate):
        try:
            body.create_instance(owner_id=9)
        except ValidationError as error:
            return {"caught": error.errors()[0]["loc"]}

    @app.post("/own-error")
    async def own_error():
        return RestArticle(title=5)  # ty: ignore[invalid-argument-type]

    @app.post("/articles/own-error")
    async def body_route_own_error(body: ArticleCreate):
        return RestArticle(title=5)  # ty: ignore[invalid-argument-type]

    if extra is not None:
        extra(app)
    if installed:
        install(app)
    return app


def test_a_valid_body_reaches_the_route_and_builds_the_constructors_row():
    with TestClient(_app()) as client:
        response = client.post("/articles", json={"title": "t", "body": "b"})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": None,
        "title": "t",
        "body": "b",
        "card": None,
        "pet": None,
        "owner_id": 9,
        "is_admin": False,
        "rank": 1,
    }


@pytest.mark.parametrize("sent", [{"title": 5}, {"body": "b"}])
def test_a_model_refusal_is_fastapis_own_422_at_the_body(sent):
    with TestClient(_app()) as client:
        refused = client.post("/articles", json=sent)
        control = client.post("/control", json=sent)
    assert refused.status_code == control.status_code == 422, refused.text
    assert refused.json() == control.json()
    assert refused.json()["detail"][0]["loc"] == ["body", "title"]


def test_a_route_that_catches_the_refusal_gets_the_models_own_error():
    with TestClient(_app()) as client:
        response = client.post("/articles/caught", json={"title": 5})
    assert response.json() == {"caught": ["title"]}


def test_a_validation_error_from_the_routes_own_code_stays_a_500():
    with TestClient(_app(), raise_server_exceptions=False) as client:
        assert client.post("/own-error").status_code == 500
        assert (
            client.post("/articles/own-error", json={"title": "t"}).status_code == 500
        )


def _teapot(
    app: FastAPI, caught: type[Exception] = ValidationError, *, sync: bool = False
) -> None:
    async def teapot(request, error):
        return JSONResponse({"own": True}, status_code=418)

    def sync_teapot(request, error):
        return JSONResponse({"own": True}, status_code=418)

    app.add_exception_handler(caught, sync_teapot if sync else teapot)


# A `ValueError` handler took a `ValidationError` before Ferro's was added, and
# Starlette takes a sync handler as well as an async one.
@pytest.mark.parametrize(
    ("caught", "sync"),
    [(ValidationError, False), (ValueError, False), (ValidationError, True)],
    ids=["ValidationError", "ValueError", "sync"],
)
def test_the_apps_own_handler_before_install_answers_every_other_validation_error(
    caught, sync
):
    with TestClient(_app(extra=lambda app: _teapot(app, caught, sync=sync))) as client:
        assert client.post("/own-error").status_code == 418
        assert (
            client.post("/articles/own-error", json={"title": "t"}).status_code == 418
        )
        refused = client.post("/articles", json={"title": 5})
    assert refused.status_code == 422
    assert refused.json()["detail"][0]["loc"] == ["body", "title"]


def test_a_handler_added_after_install_stops_startup_naming_the_fix():
    app = _app()
    _teapot(app)
    with pytest.raises(TypeError, match=r"before ferro\.rest\.fastapi\.install\(app\)"):
        with TestClient(app):
            pass


def _served(app: FastAPI, how: str, stack: ExitStack) -> tuple[TestClient, str]:
    """A client for `app` served so its own lifespan never runs Ferro's, and its path prefix."""
    if how == "mounted":
        # Starlette never runs a mounted app's lifespan.
        parent = FastAPI()
        parent.mount("/api", app)
        return stack.enter_context(TestClient(parent)), "/api"
    if how == "late-lifespan":

        @asynccontextmanager
        async def lifespan(_app):
            yield

        app.router.lifespan_context = lifespan
        return stack.enter_context(TestClient(app)), ""
    return TestClient(app), ""  # unrun: no `with`, so no lifespan


SERVED = ["mounted", "late-lifespan", "unrun"]


@pytest.mark.parametrize("how", SERVED)
def test_an_app_whose_lifespan_skips_ferro_runs_the_check_on_its_first_request(how):
    with ExitStack() as stack:
        client, prefix = _served(_app(), how, stack)
        made = client.post(f"{prefix}/articles", json={"title": "t"})
        refused = client.post(f"{prefix}/articles", json={"title": 5})
    assert made.status_code == 200, made.text
    assert refused.status_code == 422
    assert refused.json()["detail"][0]["loc"] == ["body", "title"]


@pytest.mark.parametrize("how", SERVED)
def test_an_app_whose_lifespan_skips_ferro_refuses_a_clash_on_every_request(how):
    with ExitStack() as stack:
        client, prefix = _served(_app(extra=_second_card), how, stack)
        for path in ("/articles", "/card"):
            with pytest.raises(TypeError) as refused:
                client.post(f"{prefix}{path}", json={"title": "t"})
            assert str(refused.value) == CLASH_OF_TWO_CARDS


def test_a_mounted_app_refuses_a_late_handler_on_its_first_request():
    app = _app()
    _teapot(app)
    with ExitStack() as stack:
        client, prefix = _served(app, "mounted", stack)
        with pytest.raises(TypeError, match=r"before ferro\.rest\.fastapi\.install"):
            client.post(f"{prefix}/articles", json={"title": "t"})


def test_first_requests_arriving_together_run_the_check_once():
    built: list[int] = []

    def counted(app: FastAPI) -> None:
        build = app.openapi

        def openapi() -> dict:
            built.append(1)
            time.sleep(0.05)  # hold the check open while the other requests arrive
            return build()

        app.openapi = openapi  # ty: ignore[invalid-assignment]

    with ExitStack() as stack:
        client, prefix = _served(_app(extra=counted), "unrun", stack)
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(
                pool.map(
                    lambda _: (
                        client.post(
                            f"{prefix}/articles", json={"title": "t"}
                        ).status_code
                    ),
                    range(8),
                )
            )
    assert statuses == [200] * 8
    assert built == [1]


def test_without_install_a_model_refusal_is_a_500_whose_note_names_install():
    app = _app(installed=False)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post("/articles", json={"title": "t"}).status_code == 200
        refused_key = client.post("/articles", json={"title": "t", "is_admin": True})
        assert refused_key.status_code == 422
        assert refused_key.json()["detail"][0]["loc"] == ["body", "is_admin"]
        assert client.post("/articles", json={"title": 5}).status_code == 500
    with TestClient(app) as client:
        with pytest.raises(ValidationError) as unanswered:
            client.post("/articles", json={"title": 5})
    assert unanswered.value.__notes__ == [
        "ArticleCreate refused this body. To answer it as the framework's validation "
        "response, call ferro.rest.fastapi.install(app) on FastAPI, or add FerroPlugin() "
        "from ferro.rest.litestar to your Litestar app."
    ]
    schemas = app.openapi()["components"]["schemas"]
    assert [name for name in schemas if name.endswith("-In")] == []
    assert {"Card-Input", "Cat", "Dog"} <= set(schemas)


def _threaded(app: FastAPI) -> None:
    @app.post("/articles/threaded")
    async def threaded(body: ArticleCreate):
        try:
            await asyncio.to_thread(body.create_instance, owner_id=9)
        except ValidationError as error:
            raise error.with_traceback(None) from None


def test_a_refusal_raised_from_a_thread_without_its_traceback_is_still_the_422():
    with TestClient(_app(extra=_threaded)) as client:
        response = client.post("/articles/threaded", json={"title": 5})
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "title"]
    source = Path(fastapi_piece.__file__).read_text(encoding="utf-8")
    assert not re.search(r"__traceback__|tb_frame|f_back|inspect|traceback", source)


def test_a_422_shows_the_clients_body_and_never_a_server_value():
    with TestClient(_app()) as client:
        response = client.post("/articles", json={"body": "b"})
    assert response.status_code == 422
    assert response.json() == {
        "detail": [
            {
                "type": "missing",
                "loc": ["body", "title"],
                "msg": "Field required",
                "input": {"body": "b"},
            }
        ]
    }
    assert "owner_id" not in response.text


class RestNote(Model):
    __ferro_table__ = "rest_note"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    owner_id: int = PydanticField(default=0, alias="ownerId")

    @model_validator(mode="before")
    @classmethod
    def _refuse_a_draft(cls, row: Any) -> Any:
        if isinstance(row, dict) and row.get("body") == "draft":
            raise ValueError("a draft is not published")
        return row


class NoteCreate(ModelInput[RestNote]):
    title: str
    body: str


def _notes(app: FastAPI) -> None:
    @app.post("/notes")
    async def create_note(body: NoteCreate):
        body.create_instance(owner_id=9)


@pytest.mark.parametrize("sent", [{"body": "b"}, {"title": "t", "body": "draft"}])
def test_a_server_value_under_an_alias_never_reaches_a_422(sent):
    with TestClient(_app(extra=_notes)) as client:
        response = client.post("/notes", json=sent)
    assert response.status_code == 422, response.text
    assert [error["input"] for error in response.json()["detail"]] == [sent]
    assert "ownerId" not in response.text and "owner_id" not in response.text


class RestAccount(Model):
    __ferro_table__ = "rest_account"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    summary: str = PydanticField(default="", max_length=3)
    password_hash: str = PydanticField(default="", max_length=8)
    owner_id: int = PydanticField(default=1, gt=0, alias="ownerId")


class AccountCreate(ModelInput[RestAccount]):
    title: str
    summary: str


SERVER_SECRET = "$2b$12$SERVERSECRETHASH"


def _accounts(app: FastAPI) -> None:
    @app.post("/accounts")
    async def create_account(body: AccountCreate):
        body.create_instance(password_hash=SERVER_SECRET, owner_id=-7)

    @app.post("/accounts/listed")
    async def create_account_listed(body: AccountCreate):
        # A server value under a key the DTO lists and the client left out.
        body.create_instance(summary=SERVER_SECRET)


# The client sent nothing at these keys, so the values are the server's: a 422
# would show them and blame the client.
@pytest.mark.parametrize(
    ("path", "keys"),
    [("/accounts", "password_hash, ownerId"), ("/accounts/listed", "summary")],
)
def test_a_server_value_the_model_refuses_is_a_server_error_never_a_422(path, keys):
    app = _app(extra=_accounts)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(path, json={"title": "t"})
    assert response.status_code == 500
    assert SERVER_SECRET not in response.text and "-7" not in response.text
    with TestClient(app) as client:
        with pytest.raises(RuntimeError) as raised:
            client.post(path, json={"title": "t"})
    assert f"at {keys}" in str(raised.value)
    assert SERVER_SECRET not in str(raised.value)
    assert isinstance(raised.value.__cause__, ValidationError)


def test_the_body_is_the_dtos_component_and_nested_input_definitions_are_apart():
    document = _app().openapi()
    schemas = document["components"]["schemas"]
    content = document["paths"]["/articles"]["post"]["requestBody"]["content"]
    assert content["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ArticleCreate"
    }
    create = schemas["ArticleCreate"]
    assert list(create["properties"]) == ["title", "body", "card", "pet"]
    assert create["required"] == ["title"]
    assert create["properties"]["card"]["anyOf"] == [
        {"$ref": "#/components/schemas/Card-In"},
        {"type": "null"},
    ]
    for name in ("Card-In", "Cat-In", "Dog-In"):
        assert schemas[name]["title"] == name
    # The input keeps the field the response excludes; the response keeps its name.
    assert "cvv" in schemas["Card-In"]["properties"]
    assert schemas["Card-Output"]["title"] == "Card"
    assert "cvv" not in schemas["Card-Output"]["properties"]
    pet = create["properties"]["pet"]["anyOf"][0]
    assert pet["oneOf"] == [
        {"$ref": "#/components/schemas/Cat-In"},
        {"$ref": "#/components/schemas/Dog-In"},
    ]
    assert pet["discriminator"]["mapping"] == {
        "cat": "#/components/schemas/Cat-In",
        "dog": "#/components/schemas/Dog-In",
    }
    assert "$defs" not in json.dumps(document)
    assert not {"Card-Input", "Cat", "Dog"} & set(schemas)


class _App:
    """Classes of the application's own whose names a DTO's component takes."""

    class ArticleCreate(BaseModel):
        other: int

    class HiddenCreate(BaseModel):
        other: int

    class Card(BaseModel):
        serial: int


class RestShop(Model):
    __ferro_table__ = "rest_shop"

    id: int | None = Field(default=None, primary_key=True)
    card: _App.Card | None = None


class ShopCreate(ModelInput[RestShop]):
    card: _App.Card | None


def _response_named_like_the_dto(app: FastAPI) -> None:
    @app.get("/clash")
    async def clash() -> _App.ArticleCreate:
        return _App.ArticleCreate(other=1)


def _second_card(app: FastAPI) -> None:
    @app.post("/shops")
    async def create_shop(body: ShopCreate):
        return {}


CLASH_WITH_AN_APP_CLASS = (
    "The OpenAPI schema name 'ArticleCreate' belongs to two different schemas: "
    "the body of the DTO ArticleCreate on RestArticle, and the class "
    f"{__name__}._App.ArticleCreate. Rename one of them: a DTO in its model's "
    "__ferro_dtos__, a class where it is defined."
)
CLASH_OF_TWO_CARDS = (
    "The OpenAPI schema name 'Card-In' belongs to two different schemas: the class "
    "Card nested in the body of the DTO ArticleCreate on RestArticle, and the class Card "
    "nested in the body of the DTO ShopCreate on RestShop. Rename one of them: a DTO in "
    "its model's __ferro_dtos__, a class where it is defined."
)


def _with_own_lifespan(clash):
    def extra(app: FastAPI) -> None:
        @asynccontextmanager
        async def lifespan(_app):
            yield

        app.router.lifespan_context = lifespan
        clash(app)

    return extra


@pytest.mark.parametrize(
    ("clash", "message"),
    [
        pytest.param(
            _response_named_like_the_dto, CLASH_WITH_AN_APP_CLASS, id="app-class"
        ),
        pytest.param(_second_card, CLASH_OF_TWO_CARDS, id="two-cards"),
    ],
)
@pytest.mark.parametrize("own_lifespan", [False, True], ids=["", "own-lifespan"])
def test_a_schema_name_clash_stops_startup_naming_both_owners(
    clash, message, own_lifespan
):
    app = _app(extra=_with_own_lifespan(clash) if own_lifespan else clash)
    with pytest.raises(TypeError) as at_startup:
        with TestClient(app):
            pass
    assert str(at_startup.value) == message
    with pytest.raises(TypeError) as from_openapi:
        app.openapi()
    assert str(from_openapi.value) == message


class HiddenCreate(ModelInput[RestArticle]):
    title: str


def _hidden(app: FastAPI, *, named_like_it: bool) -> None:
    # FastAPI writes no component for a route left out of the schema.
    @app.post("/internal", include_in_schema=False)
    async def internal(body: HiddenCreate) -> dict:
        return {"title": body.create_instance().title}

    if named_like_it:
        # A class named like the hidden body is no clash: that body is not documented.
        @app.get("/hidden-name")
        async def hidden_name() -> _App.HiddenCreate:
            return _App.HiddenCreate(other=1)


@pytest.mark.parametrize("named_like_it", [False, True], ids=["alone", "app-class"])
def test_a_body_route_left_out_of_the_schema_starts_and_serves(named_like_it):
    app = _app(extra=lambda app: _hidden(app, named_like_it=named_like_it))
    with TestClient(app) as client:
        response = client.post("/internal", json={"title": "t"})
    assert response.status_code == 200, response.text
    assert response.json() == {"title": "t"}
    schemas = app.openapi()["components"]["schemas"]
    if named_like_it:
        assert schemas["HiddenCreate"]["properties"] == {
            "other": {"title": "Other", "type": "integer"}
        }
    else:
        assert "HiddenCreate" not in schemas


class ArticleEdit(ModelUpdate[RestArticle]):
    title: str
    card: Card | None
    rank: int


def _edits(app: FastAPI) -> None:
    @app.patch("/articles/{pk}")
    async def update_article(pk: int, body: ArticleEdit) -> None:
        async with ferro.engines.session():
            row = await RestArticle.get(pk)
            await row.save(only=body.update_instance(row))


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize(
    ("key", "field", "value"),
    [("title", "title", None), ("title", "title", 5), ("rankNo", "rank", -5)],
)
async def test_an_update_the_model_refuses_is_the_422_and_leaves_the_row(
    db_url, key, field, value
):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        saved = RestArticle(title="kept")
        await saved.save()
        with pytest.raises(ValidationError) as assigned:
            saved.patch({field: value})
    with TestClient(_app(extra=_edits)) as client:
        response = client.patch(f"/articles/{saved.id}", json={key: value})
    assert response.status_code == 422, response.text
    # An aliased field is refused at the key the client sent, as FastAPI's own is.
    assert response.json()["detail"] == [
        {**error, "loc": ["body", key, *error["loc"][1:]]}
        for error in assigned.value.errors(include_url=False)
    ]
    assert response.json()["detail"][0]["loc"] == ["body", key]
    assert response.json()["detail"][0]["input"] == value
    async with ferro.engines.session():
        kept = await RestArticle.get(saved.id)
        assert (kept.title, kept.rank) == ("kept", 1)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_an_empty_update_body_answers_200_and_leaves_the_row(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        saved = RestArticle(title="kept")
        await saved.save()
    with TestClient(_app(extra=_edits)) as client:
        response = client.patch(f"/articles/{saved.id}", json={})
    assert response.status_code == 200, response.text
    async with ferro.engines.session():
        kept = await RestArticle.get(saved.id)
        assert (kept.title, kept.rank) == ("kept", 1)


def test_an_update_bodys_component_requires_nothing_and_keeps_its_columns_nullability():
    document = _app(extra=_edits).openapi()
    content = document["paths"]["/articles/{pk}"]["patch"]["requestBody"]["content"]
    assert content["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ArticleEdit"
    }
    edit = document["components"]["schemas"]["ArticleEdit"]
    assert "required" not in edit
    assert edit["properties"]["title"] == {"title": "Title", "type": "string"}
    assert edit["properties"]["card"]["anyOf"] == [
        {"$ref": "#/components/schemas/Card-In"},
        {"type": "null"},
    ]


VALIDATED: list[str] = []
"""Each run of `RestPost.title`'s validator."""


def _count(value: str) -> str:
    VALIDATED.append(value)
    return value


class RestPost(Model):
    __ferro_table__ = "rest_post"
    __ferro_dtos__ = {
        "PostRead": Read(lambda rest_post: (rest_post.id, rest_post.title))
    }

    id: int | None = Field(default=None, primary_key=True)
    title: Annotated[str, AfterValidator(_count)] = Field(max_length=10)
    body: str = ""


def _reader(made: type) -> type[ModelReader[Any]]:
    """An entry of `Model.dtos()`, narrowed to a reader as a caller narrows it."""
    assert issubclass(made, ModelReader)
    return made


post_read = _reader(RestPost.dtos()["PostRead"])


def _posts(app: FastAPI) -> None:
    @app.get("/posts/{pk}")
    async def read_post(pk: int):
        async with ferro.engines.session():
            return await post_read.get(pk)

    @app.get("/posts")
    async def read_posts():
        async with ferro.engines.session():
            return await post_read.all()


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_reader_rows_are_sent_as_stored_with_no_validator_run(db_url):
    long_title = "a title far longer than ten characters"
    await ferro.connect(db_url, auto_migrate=True)
    marks = "?, ?, ?" if db_url.startswith("sqlite") else "$1, $2, $3"
    async with ferro.engines.session():
        for pk, title in [(1, "short"), (2, long_title)]:
            await ferro.execute(
                f'INSERT INTO "rest_post" ("id", "title", "body") VALUES ({marks})',
                pk,
                title,
                "",
            )
        stored = await post_read.all()
    VALIDATED.clear()
    with TestClient(_app(extra=_posts)) as client:
        one = client.get("/posts/2")
        every = client.get("/posts")
    assert one.status_code == every.status_code == 200
    assert one.json() == {"id": 2, "title": long_title}
    assert every.json() == [row.model_dump(mode="json") for row in stored]
    assert VALIDATED == []


def test_a_route_body_builds_a_model_the_type_checker_reads_as_the_model():
    root = Path(__file__).parent.parent
    fixture = root / "tests" / "static_fixtures" / "good_fastapi_body.py"
    result = subprocess.run(
        ["uv", "run", "ty", "check", "--output-format", "concise", str(fixture)],
        capture_output=True,
        text=True,
        cwd=root,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


def _two_bodies(app: FastAPI) -> None:
    @app.post("/articles/embedded")
    async def embedded(body: ArticleCreate, extra: ControlBody):
        body.create_instance(owner_id=9)

    @app.post("/control/embedded")
    async def control_embedded(body: ControlBody, extra: ControlBody):
        return body


# FastAPI embeds each body under its parameter's name when a route has two.
@pytest.mark.parametrize("sent", [{"title": 5}, {"body": "b"}])
def test_an_embedded_body_is_refused_at_its_parameters_name(sent):
    payload = {"body": sent, "extra": {"title": "x"}}
    with TestClient(_app(extra=_two_bodies)) as client:
        refused = client.post("/articles/embedded", json=payload)
        control = client.post("/control/embedded", json=payload)
    assert refused.status_code == control.status_code == 422, refused.text
    assert refused.json() == control.json()
    assert refused.json()["detail"][0]["loc"] == ["body", "body", "title"]


def _built_by_hand(app: FastAPI) -> None:
    @app.post("/articles/by-hand")
    async def by_hand():
        ArticleCreate(body="b").create_instance(owner_id=9)  # ty: ignore[missing-argument]

    @app.post("/accounts/by-hand")
    async def account_by_hand():
        AccountCreate(title="t", summary=SERVER_SECRET).create_instance()

    @app.post("/accounts/by-hand/validated")
    async def account_validated():
        sent = {"title": "t", "summary": "far too long"}
        TypeAdapter(AccountCreate).validate_python(sent).create_instance()


# A body the server builds in code holds no key a client sent, so every value
# the model refuses in it, a missing one included, is the server's.
@pytest.mark.parametrize("path", ["/articles/by-hand", "/accounts/by-hand"])
def test_a_body_built_by_keyword_in_code_is_the_servers_never_a_422(path):
    app = _app(extra=_built_by_hand)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(path)
    assert response.status_code == 500, response.text
    assert SERVER_SECRET not in response.text and "owner_id" not in response.text


def test_a_body_validated_in_the_route_is_the_clients_422():
    with TestClient(_app(extra=_built_by_hand)) as client:
        response = client.post("/accounts/by-hand/validated")
    assert response.status_code == 422, response.text
    assert [e["loc"] for e in response.json()["detail"]] == [["body", "summary"]]


class RestPage(Model):
    __ferro_table__ = "rest_page"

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
    def _not_bad(self) -> "RestPage":
        if self.title == "bad":
            raise ValueError("title is bad")
        return self


class RestPageCreate(ModelInput[RestPage]):
    title: str


class RestPageEdit(ModelUpdate[RestPage]):
    title: str


class RestPageControl(BaseModel):
    """A body FastAPI parses itself, refused as a whole as `RestPage` refuses one."""

    title: str

    @model_validator(mode="after")
    def _not_bad(self) -> "RestPageControl":
        if self.title == "bad":
            raise ValueError("title is bad")
        return self


def _pages(app: FastAPI) -> None:
    # Each update builds the row as a fetch returns it, so it needs no database.
    @app.post("/pages")
    async def create_page(body: RestPageCreate) -> None:
        body.create_instance()

    @app.post("/pages/owned")
    async def create_owned_page(body: RestPageCreate) -> None:
        body.create_instance(owner_id=7)

    @app.post("/pages/built")
    async def create_built_page() -> None:
        RestPageCreate(title="bad").create_instance()

    @app.patch("/pages/{pk}")
    async def update_page(pk: int, body: RestPageEdit) -> None:
        body.update_instance(RestPage(id=pk, title="short"))

    @app.patch("/pages/{pk}/built")
    async def update_built_page(pk: int) -> None:
        RestPageEdit(title="bad").update_instance(RestPage(id=pk, title="short"))

    @app.post("/pages/control")
    async def control_page(body: RestPageControl) -> None:
        return None


def _server_error(app: FastAPI, method: str, path: str, sent: Any) -> RuntimeError:
    """The 500 a route answers, then the error behind it, which shows no value."""
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.request(method, path, json=sent)
    assert response.status_code == 500
    with TestClient(app) as client, pytest.raises(RuntimeError) as raised:
        client.request(method, path, json=sent)
    assert isinstance(raised.value.__cause__, ValidationError)
    return raised.value


# The client sent only the title; the model validator derived a slug the
# column refuses, so the fix is the validator's, on a create and an update.
@pytest.mark.parametrize(
    ("method", "path"), [("POST", "/pages"), ("PATCH", "/pages/1")]
)
def test_a_column_a_model_validator_derives_is_a_server_error_naming_it(method, path):
    app = _app(extra=_pages)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.request(method, path, json={"title": "A Much Longer Title"})
    assert "a-much-longer-title" not in response.text
    raised = _server_error(app, method, path, {"title": "A Much Longer Title"})
    assert str(raised) == (
        "RestPage refused values the client did not send, so Ferro answers this as "
        "a server error rather than show them to the client in a 422. The value at "
        "slug was set by the model validator RestPage._slug_from_title. Change "
        "RestPage._slug_from_title so it gives slug a value RestPage accepts."
    )


# A before model validator that breaks the row patch() reads is the
# developer's bug: patch() raises a TypeError naming it, never a 422.
def test_a_validator_that_breaks_the_patch_row_is_a_500_naming_it():
    app = _app(extra=_pages)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.patch("/pages/1", json={"title": "drop"})
    assert response.status_code == 500
    with TestClient(app) as client, pytest.raises(TypeError) as raised:
        client.patch("/pages/1", json={"title": "drop"})
    assert (
        str(raised.value)
        == "patch() cannot read the row the model validator RestPage._slug_from_title returned: it is a dict without title, and patch() needs a dict holding every field it sends. Change RestPage._slug_from_title to return the row it was given as a dict, with every field in it."
    )


# A refusal with no place is about the body as a whole: the client's 422 at the
# body, as FastAPI answers its own body, when the body came from the request.
@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/pages"), ("POST", "/pages/owned"), ("PATCH", "/pages/1")],
    ids=["create", "create-with-server-values", "update"],
)
def test_a_refusal_of_the_body_as_a_whole_is_fastapis_own_422(method, path):
    with TestClient(_app(extra=_pages)) as client:
        response = client.request(method, path, json={"title": "bad"})
        control = client.post("/pages/control", json={"title": "bad"})
    assert response.status_code == control.status_code == 422, response.text
    assert response.json() == control.json()
    assert response.json()["detail"][0]["loc"] == ["body"]
    assert response.json()["detail"][0]["input"] == {"title": "bad"}


@pytest.mark.parametrize(
    ("method", "path", "dto"),
    [
        ("POST", "/pages/built", "RestPageCreate"),
        ("PATCH", "/pages/1/built", "RestPageEdit"),
    ],
    ids=["create", "update"],
)
def test_a_refusal_of_a_built_body_as_a_whole_is_a_server_error(method, path, dto):
    raised = _server_error(_app(extra=_pages), method, path, None)
    assert str(raised) == (
        "RestPage refused values the client did not send, so Ferro answers this as "
        "a server error rather than show them to the client in a 422. The row was "
        "refused as a whole, and the code that built the body gave its values: fix "
        f"the values passed to {dto}()."
    )
