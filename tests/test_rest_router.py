"""Proof prototype for #1150: a Litestar Router subclass fills its own handlers.

Claim: a subclass of Litestar's `Router` can build its own route handlers in
`__init__` (closures over the resource, annotated with the resource's read DTO
and `Page` of it) and pass `path` and `guards` through to `Router` unchanged:
the app serves the handlers under the given path, runs the given guard on
each, and builds its OpenAPI document with `FerroPlugin` listed.
"""

from typing import Any

import pytest
from litestar import Litestar
from litestar.connection import ASGIConnection
from litestar.exceptions import NotAuthorizedException
from litestar.handlers.base import BaseRouteHandler
from litestar.testing import TestClient

import ferro
import ferro.rest.litestar as litestar_piece
from ferro import Field, Model, Read
from ferro.rest import Resource
from ferro.rest.litestar import FerroPlugin

pytestmark = [
    pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality"),
]


def _router_class() -> Any:
    found = getattr(litestar_piece, "LitestarRouter", None)
    assert found is not None, "ferro.rest.litestar has no LitestarRouter subclass of Router"
    return found


def _no_robots(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if connection.headers.get("x-robot") == "yes":
        raise NotAuthorizedException("no robots")


def test_a_router_subclass_fills_its_handlers_and_passes_path_and_guards(tmp_path):
    LitestarRouter = _router_class()

    class GuardArticle(Model):
        __ferro_dtos__ = {
            "GuardArticleCard": Read(lambda guard_article: (guard_article.id, guard_article.title)),
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str

    card = GuardArticle.dtos()["GuardArticleCard"]
    router = LitestarRouter(
        Resource(GuardArticle, read=card), path="/articles", guards=[_no_robots]
    )

    async def seed() -> None:
        await ferro.connect(f"sqlite:{tmp_path / 'guard.db'}?mode=rwc", auto_migrate=True)
        async with ferro.engines.session():
            await GuardArticle(title="one").save()

    app = Litestar([router], plugins=[FerroPlugin()], on_startup=[seed])
    with TestClient(app=app) as client:
        listed = client.get("/articles")
        one = client.get("/articles/1")
        refused = client.get("/articles", headers={"x-robot": "yes"})
        document = client.get("/schema/openapi.json")

    assert router.path == "/articles"
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"items": [{"id": 1, "title": "one"}], "next_cursor": None}
    assert one.status_code == 200, one.text
    assert one.json() == {"id": 1, "title": "one"}
    assert refused.status_code == 401
    assert document.status_code == 200, document.text
    assert set(document.json()["paths"]) == {"/articles", "/articles/{pk}"}
