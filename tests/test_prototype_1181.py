"""Prototype for #1181: Ferro's list query names carry a prefix, every bare name is the app's.

Throwaway. It answers one question: do the settled URLs work on FastAPI and
Litestar, from one source of names (`ferro.rest.resource.list_query_names`)?
Run with `-s` to print each framework's OpenAPI parameters for the list.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import fastapi
import pytest
from fastapi import Depends, FastAPI, Query
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar, Request
from litestar.params import Parameter
from litestar.testing import TestClient as LitestarClient
from pydantic import BaseModel

import ferro
from ferro import Field, Model, Read, engines
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter

pytestmark = [
    pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality"),
    pytest.mark.filterwarnings("ignore::DeprecationWarning"),
]

FRAMEWORKS = ["fastapi", "litestar"]
UNKNOWN = "https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/"


class ProtoArticle(Model):
    __ferro_table__ = "proto_1181_article"
    __ferro_dtos__ = {
        "ProtoCard": Read(
            lambda proto_article: (
                proto_article.id,
                proto_article.title,
                proto_article.author_id,
                proto_article.is_draft,
            )
        )
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str
    author_id: int
    is_draft: bool


articles = Resource(
    ProtoArticle,
    read=ProtoArticle.dtos()["ProtoCard"],
    filters=lambda proto_article: (proto_article.author_id, proto_article.is_draft),
    sorts=lambda proto_article: (proto_article.title,),
)

SEEN: dict[str, Any] = {}


# FastAPI: an app-level dependency with a bare parameter, a query model, a
# hidden parameter, a raw `request.query_params` read, and one that reads
# Ferro's own `sort`.
class Paging(BaseModel):
    hint: str | None = None


def fastapi_reads(
    region: str | None = None,
    paging: Annotated[Paging, Query()] = Paging(),
    secret: Annotated[str | None, Query(include_in_schema=False)] = None,
    sort: str | None = None,
) -> None:
    SEEN.update(region=region, hint=paging.hint, secret=secret, dep_sort=sort)


def fastapi_raw(request: fastapi.Request) -> None:
    SEEN["raw"] = request.query_params.get("raw")


def _fastapi() -> FastAPI:
    app = FastAPI(dependencies=[Depends(fastapi_reads), Depends(fastapi_raw)])
    app.include_router(FastAPIRouter(articles, prefix="/articles"))
    install(app)
    return app


# Litestar: the router's context function takes the app's reads.
async def litestar_context(
    request: Request[Any, Any, Any],
    region: str | None = None,
    secret: Annotated[str | None, Parameter(include_in_schema=False)] = None,
    sort: str | None = None,
) -> dict[str, Any]:
    SEEN.update(
        region=region,
        secret=secret,
        dep_sort=sort,
        raw=request.query_params.get("raw"),
    )
    return {}


def _litestar() -> Litestar:
    return Litestar(
        [LitestarRouter(articles, path="/articles", context=litestar_context)],
        plugins=[FerroPlugin()],
    )


@contextmanager
def _client(framework: str) -> Iterator[Any]:
    if framework == "fastapi":
        with FastAPIClient(_fastapi(), raise_server_exceptions=False) as client:
            yield client
    else:
        with LitestarClient(app=_litestar()) as client:
            yield client


async def _seed(db_url: str) -> None:
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await ProtoArticle.bulk_create(
            [
                ProtoArticle(title="Alpha", author_id=1, is_draft=False),
                ProtoArticle(title="Bravo", author_id=1, is_draft=True),
                ProtoArticle(title="Charlie", author_id=1, is_draft=False),
                ProtoArticle(title="Delta", author_id=2, is_draft=False),
                ProtoArticle(title="Echo", author_id=1, is_draft=False),
            ]
        )


def _titles(response: Any) -> list[str]:
    return [item["title"] for item in response.json()["items"]]


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_the_wish_url_binds_typed_and_leaves_the_apps_names_alone(
    db_url, framework
):
    await _seed(db_url)
    SEEN.clear()
    with _client(framework) as client:
        first = client.get(
            "/articles?filter[author_id]=1&filter[is_draft]=false"
            "&sort=-title&page[limit]=2&region=east&hint=h&secret=s&raw=r"
        )
        assert first.status_code == 200, first.text
        assert _titles(first) == ["Echo", "Charlie"]
        item = first.json()["items"][0]
        assert (type(item["author_id"]), item["is_draft"]) == (int, False)
        assert SEEN["region"] == "east"
        assert SEEN["secret"] == "s"
        assert SEEN["raw"] == "r"
        assert SEEN["dep_sort"] == "-title"  # a dependency reads Ferro's own name
        if framework == "fastapi":
            assert SEEN["hint"] == "h"

        after = first.json()["next_cursor"]
        second = client.get(
            "/articles?filter[author_id]=1&filter[is_draft]=false"
            f"&sort=-title&page[limit]=2&page[after]={after}"
        )
        assert _titles(second) == ["Alpha"]
        assert second.json()["next_cursor"] is None


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize(
    "name",
    ["filtr[author_id]", "page[size]", "filter[nope]", "filter[title]", "ids[]"],
)
async def test_every_unknown_bracketed_name_is_the_unknown_query_parameter_422(
    db_url, framework, name
):
    await _seed(db_url)
    with _client(framework) as client:
        response = client.get(f"/articles?{name}=1&region=east")
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["type"] == UNKNOWN
    assert body["detail"] == (
        f"The query parameter {name} is not one this list reads; it reads "
        "filter[author_id], filter[is_draft], sort, page[limit] and page[after]. "
        "A list claims every query parameter whose name holds a bracket: if the "
        f"app reads {name} itself, rename it without brackets."
    )


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_bare_old_spellings_are_the_apps_and_answer_unfiltered(db_url, framework):
    """The old URL shape: `author_id=2` and `limit=1` are now bare app names, unread."""
    await _seed(db_url)
    with _client(framework) as client:
        response = client.get("/articles?author_id=2&limit=1&after=x&sort=title")
    assert response.status_code == 200
    assert _titles(response) == ["Alpha", "Bravo", "Charlie", "Delta", "Echo"]


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize(
    "query", ["filter[author_id]=abc", "filter[is_draft]=maybe", "page[limit]=500"]
)
async def test_a_bad_bracketed_value_is_the_frameworks_own_answer(
    db_url, framework, query
):
    await _seed(db_url)
    with _client(framework) as client:
        response = client.get(f"/articles?{query}")
    print(f"\n{framework} ?{query} -> {response.status_code} {response.text}")
    assert response.status_code in (400, 422)
    assert query.split("=")[0] in response.text


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_print_the_list_operations_openapi_parameters(framework):
    with _client(framework) as client:
        document = client.get(
            "/openapi.json" if framework == "fastapi" else "/schema/openapi.json"
        ).json()
    parameters = document["paths"]["/articles"]["get"]["parameters"]
    print(f"\n{framework} GET /articles parameters:\n{json.dumps(parameters, indent=1)}")
    names = [parameter["name"] for parameter in parameters]
    assert {"filter[author_id]", "filter[is_draft]", "page[limit]", "page[after]"} <= set(names)
