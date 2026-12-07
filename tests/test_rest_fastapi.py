"""Proof prototype for #1103 (reshaped 2026-12-07): a route takes the DTO class
itself as its body, `body: RestArticleCreate`, and `install(app)` registers
Ferro once: a model refusal from `create_instance` is FastAPI's 422, every
other `ValidationError` goes where it went before, nested definitions are
`<Name>-In`, a schema-name clash is refused at startup, and an app run without
its startup check is refused on the first body request.

Run: uv run --no-sync pytest tests/test_rest_fastapi.py --no-cov -q -p no:randomly
"""

import importlib
import importlib.util
import json
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError, create_model
from pydantic import Field as PydanticField

from ferro import Field, Model
from ferro.model_input import ModelInput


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
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    card: Card | None = None
    pet: Pet | None = None
    owner_id: int = 0
    is_admin: bool = False


class RestArticleCreate(ModelInput[RestArticle]):
    title: str
    body: str
    card: Card | None
    pet: Pet | None


OtherCard = create_model("Card", serial=(int, ...))


class RestOther(Model):
    id: int | None = Field(default=None, primary_key=True)
    card: OtherCard | None = None  # ty: ignore[invalid-type-form]


class RestOtherCreate(ModelInput[RestOther]):
    card: OtherCard | None  # ty: ignore[invalid-type-form]


class ControlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str


def _rest():
    assert importlib.util.find_spec("ferro.rest.fastapi") is not None, "no FastAPI piece"
    return importlib.import_module("ferro.rest.fastapi")


def _app(install: bool = True, extra=None):
    from fastapi import FastAPI

    app = FastAPI()

    @app.post("/articles")
    async def create_article(body: RestArticleCreate) -> dict:
        assert isinstance(body, RestArticleCreate)
        return json.loads(body.create_instance(owner_id=9).model_dump_json())

    @app.get("/card")
    async def read_card() -> Card:
        return Card(number="1", cvv="2")

    @app.post("/control")
    async def control(payload: ControlBody):
        return payload

    @app.post("/own-error")
    async def own_error():
        return RestArticle(title=5)

    @app.post("/articles/own-error")
    async def body_route_own_error(body: RestArticleCreate):
        return RestArticle(title=5)

    @app.post("/articles/caught")
    async def caught(body: RestArticleCreate):
        try:
            body.create_instance(owner_id=9)
        except ValidationError as error:
            return {"caught": error.errors(include_url=False)[0]["loc"]}
        return {"caught": None}

    if extra:
        extra(app)
    if install:
        _rest().install(app)
    return app


def _client(app, **kwargs):
    from fastapi.testclient import TestClient

    return TestClient(app, **kwargs)


def test_a_bare_body_builds_the_constructors_row():
    with _client(_app()) as client:
        response = client.post("/articles", json={"title": "t", "body": "b"})
    assert response.status_code == 200, response.text
    expected = RestArticle(title="t", body="b", owner_id=9)
    assert response.json() == json.loads(expected.model_dump_json())


def test_a_refused_key_is_fastapis_own_422():
    with _client(_app()) as client:
        refused = client.post("/articles", json={"title": "t", "is_admin": True})
        control = client.post("/control", json={"title": "t", "is_admin": True})
    assert control.status_code == refused.status_code == 422
    assert refused.json() == control.json()


@pytest.mark.parametrize("sent", [{"body": "b"}, {"title": 5}])
def test_a_model_refusal_is_fastapis_422_at_body(sent):
    with pytest.raises(ValidationError) as constructed:
        RestArticle(**sent, owner_id=9)
    with _client(_app()) as client:
        response = client.post("/articles", json=sent)
    assert response.status_code == 422, response.text
    assert [(e["type"], e["loc"]) for e in response.json()["detail"]] == [
        (e["type"], ["body", *e["loc"]]) for e in constructed.value.errors()
    ]


def test_a_route_still_catches_the_models_own_error():
    with _client(_app()) as client:
        assert client.post("/articles/caught", json={"body": "b"}).json() == {
            "caught": ["title"]
        }


def test_a_validation_error_from_other_code_is_left_alone():
    with _client(_app(), raise_server_exceptions=False) as client:
        assert client.post("/own-error").status_code == 500
        assert client.post("/articles/own-error", json={"title": "t"}).status_code == 500


def _own_handler(app):
    from fastapi.responses import JSONResponse

    async def teapot(request, error):
        return JSONResponse({"own": True}, status_code=418)

    app.add_exception_handler(ValidationError, teapot)


def test_other_errors_go_to_the_apps_own_handler_registered_before_install():
    with _client(_app(extra=_own_handler)) as client:
        assert client.post("/own-error").status_code == 418
        assert client.post("/articles/own-error", json={"title": "t"}).status_code == 418
        refused = client.post("/articles", json={"title": 5})
    assert refused.status_code == 422
    assert refused.json()["detail"][0]["loc"] == ["body", "title"]


def test_a_handler_added_after_install_is_refused_at_startup():
    app = _app()
    _own_handler(app)
    with pytest.raises(TypeError, match=r"before ferro\.rest\.fastapi\.install\(app\)"):
        with _client(app):
            pass


def test_a_lifespan_set_after_install_is_refused_on_the_first_body_request():
    app = _app()

    @asynccontextmanager
    async def lifespan(_app):
        yield

    app.router.lifespan_context = lifespan
    with _client(app) as client:
        assert client.get("/card").status_code == 200
        with pytest.raises(RuntimeError, match=r"install\(app\) last"):
            client.post("/articles", json={"title": "t"})


def test_an_app_served_without_its_lifespan_is_refused_naming_the_fix():
    client = _client(_app())
    with pytest.raises(RuntimeError, match=r"with TestClient\(app\) as client:"):
        client.post("/articles", json={"title": "t"})


def test_without_install_keys_are_checked_but_a_model_refusal_is_a_500():
    app = _app(install=False)
    with _client(app, raise_server_exceptions=False) as client:
        assert client.post("/articles", json={"title": "t"}).status_code == 200
        assert client.post("/articles", json={"title": "t", "x": 1}).status_code == 422
        assert client.post("/articles", json={"title": 5}).status_code == 500
    with _client(app) as client:
        with pytest.raises(ValidationError) as unanswered:
            client.post("/articles", json={"title": 5})
    # #1101's note names the fix on the 500's error.
    assert unanswered.value.__notes__ == [
        "RestArticleCreate refused this body. To answer it as the framework's validation "
        "response, call ferro.rest.fastapi.install(app) on FastAPI, or add FerroPlugin() "
        "from ferro.rest.litestar to your Litestar app."
    ]
    schemas = app.openapi()["components"]["schemas"]
    assert not [name for name in schemas if name.endswith("-In")]


def test_the_body_is_the_dto_component_with_nested_definitions_apart():
    document = _app().openapi()
    schemas = document["components"]["schemas"]
    body = document["paths"]["/articles"]["post"]["requestBody"]["content"]
    assert body["application/json"]["schema"] == {
        "$ref": "#/components/schemas/RestArticleCreate"
    }
    create = schemas["RestArticleCreate"]
    assert tuple(create["properties"]) == ("title", "body", "card", "pet")
    assert create["required"] == ["title"]
    for name in ("Card-In", "Cat-In", "Dog-In"):
        assert schemas[name]["title"] == name
    assert "cvv" in schemas["Card-In"]["properties"]
    response = document["paths"]["/card"]["get"]["responses"]["200"]["content"]
    output = response["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]
    assert not output.endswith("-In")
    assert "cvv" not in schemas[output]["properties"]
    assert schemas[output]["title"] != "Card-In"
    pet = json.dumps(create["properties"]["pet"])
    assert '"cat": "#/components/schemas/Cat-In"' in pet
    assert '"dog": "#/components/schemas/Dog-In"' in pet
    text = json.dumps(document)
    assert "$defs" not in text
    assert "Card-Input" not in schemas and "Cat" not in schemas and "Dog" not in schemas
    assert "is_admin" not in text


def _clashing_response(app):
    class RestArticleCreate(BaseModel):
        other: int

    @app.get("/clash")
    async def clash() -> RestArticleCreate:
        return RestArticleCreate(other=1)


def test_an_app_class_named_like_a_dto_is_refused_at_startup_naming_it():
    app = _app(extra=_clashing_response)
    with pytest.raises(TypeError) as refused:
        with _client(app):
            pass
    message = str(refused.value)
    assert message == (
        "The OpenAPI schema name 'RestArticleCreate' belongs to two different schemas: "
        "the body of the DTO RestArticleCreate on RestArticle, and the class "
        "tests.test_rest_fastapi._clashing_response.<locals>.RestArticleCreate. "
        "Rename one of them: a DTO in its model's __ferro_dtos__, a class where it is defined."
    )
    with pytest.raises(TypeError, match="RestArticleCreate"):
        app.openapi()


def _second_card(app):
    @app.post("/others")
    async def create_other(body: RestOtherCreate):
        return {}


def test_two_different_nested_schemas_of_one_name_are_refused_at_startup():
    with pytest.raises(TypeError) as refused:
        with _client(_app(extra=_second_card)):
            pass
    assert str(refused.value) == (
        "The OpenAPI schema name 'Card-In' belongs to two different schemas: the class "
        "Card nested in the body of the DTO RestArticleCreate on RestArticle, and the "
        "class Card nested in the body of the DTO RestOtherCreate on RestOther. Rename "
        "one of them: a DTO in its model's __ferro_dtos__, a class where it is defined."
    )


def test_a_clash_is_refused_at_startup_with_the_apps_own_lifespan():
    def own_lifespan(app):
        @asynccontextmanager
        async def lifespan(_app):
            yield

        app.router.lifespan_context = lifespan
        _clashing_response(app)

    with pytest.raises(TypeError, match="RestArticleCreate"):
        with _client(_app(extra=own_lifespan)):
            pass


def test_a_422_never_sends_a_server_value():
    """`create_instance(owner_id=9)` validates the merged row; a missing field's
    error carries that row as its `input`. The 422 shows what the client sent,
    as FastAPI's own answer for the same body does."""
    with _client(_app()) as client:
        response = client.post("/articles", json={"body": "b"})
    assert response.status_code == 422
    assert response.json()["detail"] == [
        {"type": "missing", "loc": ["body", "title"], "msg": "Field required", "input": {"body": "b"}}
    ]
    assert "owner_id" not in response.text


def test_install_recognises_the_refusal_by_the_model_inputs_marker_alone():
    """A refusal re-raised from a helper thread keeps no create_instance frame in
    the route's traceback chain; the marker still identifies it."""
    import asyncio

    def extra(app):
        @app.post("/articles/threaded")
        async def threaded(body: RestArticleCreate):
            try:
                await asyncio.to_thread(body.create_instance, owner_id=9)
            except ValidationError as error:
                raise error.with_traceback(None)

    with _client(_app(extra=extra)) as client:
        response = client.post("/articles/threaded", json={"title": 5})
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "title"]
