"""Proof prototype for Assumption A3 of Epic #1074 (Sub-issue #1101).

Claim: a model input uses one vocabulary for the same act, whether the body
arrives through a route or is bound by hand, and its method names are
Litestar's own (`create_instance`, `update_instance`, `as_builtins`).

The far side is stubbed: a FastAPI route and a Litestar handler that each read
the raw body and call `accept`, and an update applied by hand. The
declarations (#1096) are stubbed too: the model input is built from a field
list directly.
"""

import importlib
import importlib.util

import pytest
from pydantic import ValidationError

from ferro import Field, Model

VOCABULARY = ("create_instance", "update_instance", "as_builtins")


class SeamArticle(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    owner_id: int = 0
    is_admin: bool = False


def _model_input(kind: str, fields: tuple[str, ...]):
    found = importlib.util.find_spec("ferro.model_input")
    assert found is not None, "ferro has no model input to bind a body to"
    module = importlib.import_module("ferro.model_input")
    return module.ModelInput(SeamArticle, kind, fields)


def _fastapi_app(model_input):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    app = FastAPI()

    @app.post("/articles")
    async def create(request: Request):
        try:
            data = model_input.accept(await request.body())
        except ValidationError as error:
            return JSONResponse(
                {"detail": error.errors(include_url=False)}, status_code=422
            )
        article = data.create_instance(owner_id=9)
        return {"sent": data.as_builtins(), "row": article.model_dump()}

    return app


def _litestar_app(model_input):
    from litestar import Litestar, Request, post
    from litestar.response import Response

    @post("/articles")
    async def create(request: Request) -> Response:
        try:
            data = model_input.accept(await request.body())
        except ValidationError as error:
            return Response(
                {"detail": error.errors(include_url=False)}, status_code=400
            )
        article = data.create_instance(owner_id=9)
        return Response(
            {"sent": data.as_builtins(), "row": article.model_dump()},
            status_code=201,
        )

    return Litestar(route_handlers=[create])


def _post(framework: str, model_input, payload: bytes):
    if framework == "fastapi":
        from fastapi.testclient import TestClient

        client = TestClient(_fastapi_app(model_input))
    else:
        from litestar.testing import TestClient

        client = TestClient(_litestar_app(model_input))
    with client:
        return client.post(
            "/articles", content=payload, headers={"content-type": "application/json"}
        )


def test_the_vocabulary_is_litestars_own():
    from litestar.dto import DTOData

    create = _model_input("write", ("title", "body"))
    data = create.accept({"title": "t"})
    for name in VOCABULARY:
        assert callable(getattr(DTOData, name, None)), name
        assert callable(getattr(data, name, None)), name


@pytest.mark.parametrize("framework", ["fastapi", "litestar"])
def test_a_route_body_and_a_hand_bound_body_create_the_same_row(framework):
    create = _model_input("write", ("title", "body"))

    response = _post(framework, create, b'{"title": "t", "body": "b"}')
    by_hand = create.accept({"title": "t", "body": "b"})

    assert response.status_code in (200, 201), response.text
    assert response.json()["sent"] == by_hand.as_builtins() == {"title": "t", "body": "b"}
    constructed = SeamArticle(title="t", body="b", owner_id=9)
    assert by_hand.create_instance(owner_id=9) == constructed
    assert response.json()["row"] == constructed.model_dump()


@pytest.mark.parametrize("framework", ["fastapi", "litestar"])
def test_an_unlisted_key_is_refused_alike_through_a_route_and_by_hand(framework):
    create = _model_input("write", ("title", "body"))

    response = _post(framework, create, b'{"title": "t", "is_admin": true}')
    with pytest.raises(ValidationError) as refused:
        create.accept({"title": "t", "is_admin": True})

    assert response.status_code in (400, 422)
    [route_error] = response.json()["detail"]
    [hand_error] = refused.value.errors(include_url=False)
    assert route_error["type"] == hand_error["type"] == "extra_forbidden"
    assert route_error["loc"] == list(hand_error["loc"]) == ["is_admin"]


def test_an_update_applied_by_hand_uses_the_same_vocabulary():
    update = _model_input("update", ("title", "body"))
    row = SeamArticle(id=1, title="old", body="kept", owner_id=9)

    data = update.accept(b'{"title": "new"}')
    sent = data.update_instance(row)

    assert data.as_builtins() == {"title": "new"}
    assert sent == {"title": "new"}
    assert (row.title, row.body, row.owner_id) == ("new", "kept", 9)


def test_the_wrong_method_for_the_kind_is_refused_naming_the_fix():
    create = _model_input("write", ("title",)).accept({"title": "t"})
    update = _model_input("update", ("title",)).accept({"title": "t"})

    with pytest.raises(TypeError, match="create_instance"):
        create.update_instance(SeamArticle(id=1, title="old"))
    with pytest.raises(TypeError, match="update_instance"):
        update.create_instance()
