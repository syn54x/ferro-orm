"""Proof prototype for #1150: a Litestar Router subclass fills its own handlers.

Claim: a subclass of Litestar's `Router` can build its own route handlers in
`__init__` (closures over the resource, annotated with the resource's read DTO
and `Page` of it) and pass `path` and `guards` through to `Router` unchanged:
the app serves the handlers under the given path, runs the given guard on
each, and builds its OpenAPI document with `FerroPlugin` listed.
"""

import inspect
import warnings
from typing import Any

import pytest
from litestar import Litestar, Request
from litestar.di import NamedDependency, Provide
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


# Proof prototype for #1152: Litestar resolves the router's context function,
# registered as a dependency under a key Ferro owns, by its own parameters.
#
# Claim: a context function given to `LitestarRouter(..., context=...)` is
# resolved by Litestar the way any dependency is: its parameters (an app-level
# dependency such as `current_user`, and `request`) are filled by Litestar, and
# the dict it returns is what the resource's method receives. The key Ferro
# registers it under is never a query parameter of the route.


async def _current_user(request: Request) -> dict[str, int]:
    """The app's own dependency, registered at app level."""
    return {"id": 7, "tenant_id": int(request.headers["x-tenant"])}


async def _async_context(
    current_user: NamedDependency[dict[str, int]], request: Request
) -> dict[str, Any]:
    return {"tenant_id": current_user["tenant_id"], "path": request.url.path}


def _sync_context(
    current_user: NamedDependency[dict[str, int]], request: Request
) -> dict[str, Any]:
    return {"tenant_id": current_user["tenant_id"], "path": request.url.path}


@pytest.mark.parametrize("context", [_async_context, _sync_context], ids=["async", "sync"])
def test_litestar_resolves_the_context_function_by_its_own_parameters(tmp_path, context):
    LitestarRouter = _router_class()
    assert "context" in inspect.signature(LitestarRouter.__init__).parameters, (
        "LitestarRouter takes no context= function"
    )

    class CtxArticle(Model):
        __ferro_dtos__ = {
            "CtxArticleCard": Read(lambda ctx_article: (ctx_article.id, ctx_article.title)),
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str

    seen: list[dict[str, Any]] = []

    class Recording(Resource):
        async def page(self, context, **kwargs):  # ty: ignore[invalid-method-override]
            seen.append(dict(context))
            return await super().page(context, **kwargs)

    card = CtxArticle.dtos()["CtxArticleCard"]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        router = LitestarRouter(Recording(CtxArticle, read=card), path="/articles", context=context)

    async def seed() -> None:
        await ferro.connect(f"sqlite:{tmp_path / 'ctx.db'}?mode=rwc", auto_migrate=True)
        async with ferro.engines.session():
            await CtxArticle(title="one").save()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app = Litestar(
            [router],
            plugins=[FerroPlugin()],
            dependencies={"current_user": Provide(_current_user)},
            on_startup=[seed],
        )
        with TestClient(app=app) as client:
            listed = client.get("/articles", headers={"x-tenant": "3"})
            document = client.get("/schema/openapi.json")

    assert listed.status_code == 200, listed.text
    ferro_warnings = [str(w.message) for w in caught if "ferro_context" in str(w.message)]
    assert ferro_warnings == []
    assert seen == [{"tenant_id": 3, "path": "/articles"}]
    parameters = document.json()["paths"]["/articles"]["get"].get("parameters", [])
    assert all("ferro" not in parameter["name"] for parameter in parameters), parameters
