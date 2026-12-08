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
from contextlib import ExitStack, asynccontextmanager
from typing import Annotated, Literal

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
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

    @app.post("/articles/caught")
    async def caught(body: ArticleCreate):
        try:
            body.create_instance(owner_id=9)
        except ValidationError as error:
            return {"caught": error.errors()[0]["loc"]}

    @app.post("/own-error")
    async def own_error():
        return Article(title=5)  # ty: ignore[invalid-argument-type]

    @app.post("/articles/own-error")
    async def body_route_own_error(body: ArticleCreate):
        return Article(title=5)  # ty: ignore[invalid-argument-type]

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


def test_a_route_that_catches_the_refusal_gets_the_models_own_error():
    with TestClient(_app()) as client:
        response = client.post("/articles/caught", json={"title": 5})
    assert response.json() == {"caught": ["title"]}


def test_a_validation_error_from_the_routes_own_code_stays_a_500():
    with TestClient(_app(), raise_server_exceptions=False) as client:
        assert client.post("/own-error").status_code == 500
        assert client.post("/articles/own-error", json={"title": "t"}).status_code == 500


def _teapot(app: FastAPI, caught: type[Exception] = ValidationError) -> None:
    async def teapot(request, error):
        return JSONResponse({"own": True}, status_code=418)

    app.add_exception_handler(caught, teapot)


# A `ValueError` handler took a `ValidationError` before Ferro's was added, too.
@pytest.mark.parametrize("caught", [ValidationError, ValueError])
def test_the_apps_own_handler_before_install_answers_every_other_validation_error(
    caught,
):
    with TestClient(_app(extra=lambda app: _teapot(app, caught))) as client:
        assert client.post("/own-error").status_code == 418
        assert client.post("/articles/own-error", json={"title": "t"}).status_code == 418
        refused = client.post("/articles", json={"title": 5})
    assert refused.status_code == 422
    assert refused.json()["detail"][0]["loc"] == ["body", "title"]


def test_a_handler_added_after_install_stops_startup_naming_the_fix():
    app = _app()
    _teapot(app)
    with pytest.raises(TypeError, match=r"before ferro\.rest\.fastapi\.install\(app\)"):
        with TestClient(app):
            pass


@pytest.mark.parametrize("late_lifespan", [True, False], ids=["late", "unrun"])
def test_an_app_served_without_ferros_startup_check_refuses_a_body_request(
    late_lifespan,
):
    app = _app()
    with ExitStack() as stack:
        client = TestClient(app)
        if late_lifespan:

            @asynccontextmanager
            async def lifespan(_app):
                yield

            app.router.lifespan_context = lifespan
            stack.enter_context(client)
        assert client.get("/card").status_code == 200
        with pytest.raises(RuntimeError, match=r"install\(app\) last") as refused:
            client.post("/articles", json={"title": "t"})
    assert "with TestClient(app) as client:" in str(refused.value)
