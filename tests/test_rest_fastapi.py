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

import json
from typing import Annotated, Literal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic import Field as PydanticField

from ferro import Field, Model, ModelInput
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


class Article(Model):
    __ferro_table__ = "rest_article"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    card: Card | None = None
    pet: Pet | None = None
    owner_id: int = 0
    is_admin: bool = False


class ArticleCreate(ModelInput[Article]):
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
    }


@pytest.mark.parametrize("sent", [{"title": 5}, {"body": "b"}])
def test_a_model_refusal_is_fastapis_own_422_at_the_body(sent):
    with TestClient(_app()) as client:
        refused = client.post("/articles", json=sent)
        control = client.post("/control", json=sent)
    assert refused.status_code == control.status_code == 422, refused.text
    assert refused.json() == control.json()
    assert refused.json()["detail"][0]["loc"] == ["body", "title"]
