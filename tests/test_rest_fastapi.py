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
from pydantic import BaseModel, ConfigDict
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


def _app(seen: list):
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
