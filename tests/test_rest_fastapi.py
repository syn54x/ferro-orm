"""Proof prototype for #1103: one import gives a hand-written FastAPI route a
checked, documented body from a model input, with no app-level call.

The far side is stubbed: the model input is the seam prototype's, built from a
field list, with a stub `json_schema()` (#1101 / #1102 own the real one).
"""

import importlib
import importlib.util
import json
from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError, create_model
from pydantic import Field as PydanticField

from ferro import Field, Model


class Card(BaseModel):
    number: str
    cvv: str = PydanticField(default="", exclude=True)


class Cat(BaseModel):
    kind: Literal["cat"]
    lives: int


class Dog(BaseModel):
    kind: Literal["dog"]
    good: bool


class RestArticle(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    card: Card | None = None
    pet: Annotated[Cat | Dog, PydanticField(discriminator="kind")] | None = None
    owner_id: int = 0
    is_admin: bool = False


WRITE = ("title", "body", "card", "pet")
UPDATE = ("title", "card")


def _adapter():
    found = importlib.util.find_spec("ferro.rest.fastapi")
    assert found is not None, "ferro has no FastAPI route piece"
    return importlib.import_module("ferro.rest.fastapi")


def _inputs():
    from ferro.model_input import ModelInput

    return ModelInput(RestArticle, "write", WRITE), ModelInput(RestArticle, "update", UPDATE)


class ControlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str


def _app(seen: list, install: bool = True, extra=None):
    from fastapi import FastAPI

    from ferro.model_input import InputData

    body = _adapter().body
    create, update = _inputs()
    original = create.accept

    def spy(raw):
        seen.append(raw)
        return original(raw)

    create.accept = spy
    app = FastAPI()

    @app.post("/articles", response_model=RestArticle)
    async def create_article(data: Annotated[InputData, body(create)]):
        assert isinstance(data, InputData)
        return data.create_instance(owner_id=9)

    @app.patch("/articles/{pk}")
    async def update_article(pk: int, data: Annotated[InputData, body(update)]):
        return data.as_builtins()

    @app.post("/control")
    async def control(payload: ControlBody):
        return payload

    @app.post("/own-error")
    async def own_error():
        return RestArticle(title=5)

    @app.post("/articles/own-error")
    async def body_route_own_error(data: Annotated[InputData, body(create)]):
        return RestArticle(title=5)

    @app.post("/articles/caught")
    async def caught(data: Annotated[InputData, body(create)]):
        try:
            data.create_instance(owner_id=9)
        except ValidationError as error:
            return {"caught": error.errors(include_url=False)[0]["loc"]}
        return {"caught": None}

    if extra:
        extra(app, body)
    if install:
        _adapter().install(app)
    return app


def _client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


def test_a_route_gets_the_raw_body_bound_and_builds_the_constructors_row():
    seen: list = []
    with _client(_app(seen)) as client:
        response = client.post("/articles", json={"title": "t", "body": "b"})
    assert response.status_code == 200, response.text
    assert seen == [b'{"title":"t","body":"b"}']
    expected = RestArticle(title="t", body="b", owner_id=9)
    assert response.json() == json.loads(expected.model_dump_json())


def test_a_refused_key_is_fastapis_own_422_at_the_fields_body_location():
    with _client(_app([])) as client:
        refused = client.post("/articles", json={"title": "t", "is_admin": True})
        control = client.post("/control", json={"title": "t", "is_admin": True})
    assert control.status_code == refused.status_code == 422
    assert refused.json() == control.json()
    assert refused.json()["detail"][0]["loc"] == ["body", "is_admin"]


def test_the_body_is_documented_under_the_dtos_name_with_input_definitions_apart():
    doc = _app([]).openapi()
    schemas = doc["components"]["schemas"]
    post = doc["paths"]["/articles"]["post"]["requestBody"]["content"]["application/json"]
    assert post["schema"] == {"$ref": "#/components/schemas/RestArticleCreate"}
    create = schemas["RestArticleCreate"]
    assert set(create["properties"]) == set(WRITE)
    assert create["required"] == ["title"]
    assert "$defs" not in json.dumps(doc)
    # the response's Card and the body's Card are named apart with distinct titles
    assert schemas["Card"]["title"] != schemas["Card-In"]["title"]
    assert "cvv" in schemas["Card-In"]["properties"]
    assert "cvv" not in schemas["Card"]["properties"]
    pet = json.dumps(create["properties"]["pet"])
    assert '"cat": "#/components/schemas/Cat-In"' in pet
    assert '"dog": "#/components/schemas/Dog-In"' in pet
    update = schemas["RestArticleUpdate"]
    assert "required" not in update
    assert update["properties"]["title"] == {"type": "string", "title": "Title"}


@pytest.mark.parametrize("missing", ["title"])
def test_a_body_the_model_refuses_after_the_key_check_is_not_a_server_error(missing):
    with _client(_app([])) as client:
        response = client.post("/articles", json={"body": "b"})
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", missing]


def test_a_validation_error_from_the_routes_own_code_is_left_alone():
    from fastapi.testclient import TestClient

    with TestClient(_app([]), raise_server_exceptions=False) as client:
        assert client.post("/own-error").status_code == 500
        assert client.post("/articles/own-error", json={"title": "t"}).status_code == 500


def test_a_route_still_catches_the_models_own_validation_error():
    with _client(_app([])) as client:
        response = client.post("/articles/caught", json={"body": "b"})
    assert response.json() == {"caught": ["title"]}


def test_without_install_a_body_route_refuses_naming_install():
    with _client(_app([], install=False)) as client:
        with pytest.raises(RuntimeError, match=r"ferro\.rest\.fastapi\.install\(app\)"):
            client.post("/articles", json={"title": "t"})


def _clashing_response(app, body):
    class RestArticleCreate(BaseModel):
        other: int

    @app.get("/clash", response_model=RestArticleCreate)
    async def clash():
        return RestArticleCreate(other=1)


def test_an_app_class_named_like_a_dto_is_refused_at_startup_naming_it():
    from fastapi.testclient import TestClient

    app = _app([], extra=_clashing_response)
    with pytest.raises(TypeError) as refused:
        with TestClient(app):
            pass
    message = str(refused.value)
    assert "RestArticleCreate" in message
    assert "_clashing_response.<locals>.RestArticleCreate" in message
    assert "rename" in message
    with pytest.raises(TypeError):
        app.openapi()


OtherCard = create_model("Card", serial=(int, ...))


class RestOther(Model):
    id: int | None = Field(default=None, primary_key=True)
    card: OtherCard | None = None


def _second_card(app, body):
    from ferro.model_input import InputData, ModelInput

    other = ModelInput(RestOther, "write", ("card",))

    @app.post("/others")
    async def create_other(data: Annotated[InputData, body(other)]):
        return {}


def test_two_different_nested_definitions_of_one_name_are_refused_at_startup():
    from fastapi.testclient import TestClient

    with pytest.raises(TypeError, match="Card-In"):
        with TestClient(_app([], extra=_second_card)):
            pass


def test_a_clash_is_refused_at_startup_when_the_app_has_its_own_lifespan():
    from contextlib import asynccontextmanager

    from fastapi.testclient import TestClient

    started = []

    def own_lifespan(app, body):
        @asynccontextmanager
        async def lifespan(_app):
            started.append(True)
            yield

        app.router.lifespan_context = lifespan
        _clashing_response(app, body)

    with pytest.raises(TypeError, match="RestArticleCreate"):
        with TestClient(_app([], extra=own_lifespan)):
            pass


def _own_handler(app, body):
    from fastapi.responses import JSONResponse

    async def teapot(request, error):
        return JSONResponse({"own": True}, status_code=418)

    app.add_exception_handler(ValidationError, teapot)


def test_install_delegates_every_other_validation_error_to_the_apps_own_handler():
    with _client(_app([], extra=_own_handler)) as client:
        assert client.post("/own-error").status_code == 418
        assert client.post("/articles/own-error", json={"title": "t"}).status_code == 418
        refused = client.post("/articles", json={"title": "t", "is_admin": True})
    assert refused.status_code == 422
    assert refused.json()["detail"][0]["loc"] == ["body", "is_admin"]


def test_a_validation_error_handler_added_after_install_is_refused_at_startup():
    app = _app([])
    _own_handler(app, None)
    with pytest.raises(TypeError, match=r"before ferro\.rest\.fastapi\.install\(app\)"):
        with _client(app):
            pass


def test_a_lifespan_set_after_install_is_refused_on_the_first_body_request():
    from contextlib import asynccontextmanager

    app = _app([])

    @asynccontextmanager
    async def lifespan(_app):
        yield

    app.router.lifespan_context = lifespan
    with _client(app) as client:
        with pytest.raises(RuntimeError, match=r"install\(app\) last"):
            client.post("/articles", json={"title": "t"})


def test_an_app_served_without_its_lifespan_is_refused_naming_the_fix():
    client = _client(_app([]))
    with pytest.raises(RuntimeError, match=r"with TestClient\(app\)"):
        client.post("/articles", json={"title": "t"})
