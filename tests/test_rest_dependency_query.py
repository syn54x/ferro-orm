"""A query parameter the route's own dependencies read is never an unknown list parameter.

A list route refuses a query parameter that is not a filter, a sort, a
limit or a cursor. A parameter the router's `dependencies=` or its
`context=` function reads, or on a sub-route either router's, is the app's
own and is left to them. A filter column with the name of such a
parameter is refused before the app serves a request.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import pytest
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import APIKeyQuery
from fastapi.testclient import TestClient as FastAPIClient
from litestar import Litestar, Router
from litestar.di import NamedDependency, Provide
from litestar.exceptions import NotAuthorizedException
from litestar.params import QueryParameter
from litestar.testing import TestClient as LitestarClient

import ferro
from ferro import Field, Forward, Model, Read, Relation, Reverse, engines
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install
from ferro.rest.litestar import FerroPlugin, LitestarRouter

FRAMEWORKS = ["fastapi", "litestar"]
UNKNOWN = "https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/"


class DepQueryWidget(Model):
    __ferro_table__ = "dep_query_widget"
    __ferro_dtos__ = {"WidgetCard": Read(lambda widget: (widget.id, widget.name))}

    id: int | None = Field(default=None, primary_key=True)
    name: str
    tenant: str

    parts: Relation[list["DepQueryPart"]] = Reverse("widget_id")


class DepQueryPart(Model):
    __ferro_table__ = "dep_query_part"
    __ferro_dtos__ = {"PartCard": Read(lambda part: (part.id, part.name))}

    id: int | None = Field(default=None, primary_key=True)
    name: str
    tenant: str
    widget_id: int = Field(foreign_key=DepQueryWidget)

    widget: Relation[DepQueryWidget] = Forward("widget_id")


WidgetCard = DepQueryWidget.dtos()["WidgetCard"]
PartCard = DepQueryPart.dtos()["PartCard"]
widgets = Resource(
    DepQueryWidget,
    read=WidgetCard,
    scope={"tenant": "tenant"},
    filters=lambda widget: (widget.name,),
)
parts = Resource(
    DepQueryPart,
    read=PartCard,
    scope={"tenant": "tenant"},
    filters=lambda part: (part.name,),
)


async def _seed(db_url: str) -> None:
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await DepQueryWidget.bulk_create(
            [
                DepQueryWidget(name="Gear", tenant="a"),
                DepQueryWidget(name="Cog", tenant="b"),
            ]
        )
        await DepQueryPart.bulk_create(
            [
                DepQueryPart(name="Tooth", tenant="a", widget_id=1),
                DepQueryPart(name="Hub", tenant="a", widget_id=1),
            ]
        )


# -- FastAPI: a router dependency reads ?api_key=, the context function ?tenant= ------


async def fastapi_require_key(api_key: str | None = Query(default=None)) -> None:
    if api_key != "k":
        raise HTTPException(status_code=401)


async def fastapi_context(tenant: str = Query()) -> dict[str, Any]:
    return {"tenant": tenant}


async def fastapi_reads_name(name: str | None = Query(default=None)) -> None:
    """A dependency that reads ?name=, the name of a filter column."""


def _fastapi(widget_dependencies: list[Any] | None = None) -> FastAPI:
    checked = [Depends(fastapi_require_key)]
    parts_router = FastAPIRouter(
        parts, prefix="/parts", context=fastapi_context, dependencies=checked
    )
    widgets_router = FastAPIRouter(
        widgets,
        prefix="/widgets",
        context=fastapi_context,
        dependencies=widget_dependencies or checked,
        children={"parts": parts_router},
    )
    app = FastAPI()
    app.include_router(widgets_router)
    app.include_router(parts_router)
    install(app)
    return app


# -- Litestar: the same, as dependencies Litestar resolves ----------------------------


async def litestar_require_key(
    api_key: Annotated[str | None, QueryParameter()] = None,
) -> bool:
    if api_key != "k":
        raise NotAuthorizedException()
    return True


async def litestar_context(
    tenant: Annotated[str, QueryParameter()], key_checked: NamedDependency[bool]
) -> dict[str, Any]:
    return {"tenant": tenant}


async def litestar_context_reading_name(
    tenant: Annotated[str, QueryParameter()],
    name: Annotated[str | None, QueryParameter()],
    key_checked: NamedDependency[bool],
) -> dict[str, Any]:
    """A context function that reads ?name=, the name of a filter column."""
    return {"tenant": tenant}


def _litestar(widget_context: Any = None) -> Litestar:
    checked = {"key_checked": Provide(litestar_require_key)}
    parts_router = LitestarRouter(
        parts, path="/parts", context=litestar_context, dependencies=checked
    )
    widgets_router = LitestarRouter(
        widgets,
        path="/widgets",
        context=widget_context or litestar_context,
        dependencies=checked,
        children={"parts": parts_router},
    )
    return Litestar([widgets_router, parts_router], plugins=[FerroPlugin()])


@contextmanager
def _client(framework: str, **app: Any) -> Iterator[Any]:
    if framework == "fastapi":
        with FastAPIClient(_fastapi(**app)) as client:
            yield client
    else:
        with LitestarClient(app=_litestar(**app)) as client:
            yield client


LISTS = {
    "own list": ("/widgets", ["Gear"]),
    "sub-route list": ("/widgets/1/parts", ["Tooth", "Hub"]),
    "child's own list": ("/parts", ["Tooth", "Hub"]),
}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("listed", list(LISTS))
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_list_leaves_the_query_parameters_its_dependencies_read_to_them(
    db_url, framework, listed
):
    await _seed(db_url)
    path, names = LISTS[listed]
    with _client(framework) as client:
        served = client.get(path, params={"api_key": "k", "tenant": "a"})
        filtered = client.get(
            path, params={"api_key": "k", "tenant": "a", "name": names[-1]}
        )
        no_key = client.get(path, params={"tenant": "a"})
        unknown = client.get(
            path, params={"api_key": "k", "tenant": "a", "colour": "red"}
        )
    assert served.status_code == 200, served.text
    assert [card["name"] for card in served.json()["items"]] == names
    assert filtered.status_code == 200, filtered.text
    assert [card["name"] for card in filtered.json()["items"]] == names[-1:]
    assert no_key.status_code == 401, no_key.text
    assert unknown.status_code == 422, unknown.text
    assert unknown.json()["type"] == UNKNOWN
    assert "colour" in unknown.json()["detail"]


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_filter_column_a_dependency_also_reads_stops_the_app(framework):
    """The app is refused before it serves a request, naming both and the fix."""
    if framework == "fastapi":
        app: Any = _fastapi(widget_dependencies=[Depends(fastapi_reads_name)])
        client: Any = FastAPIClient(app)
    else:
        # Litestar resolves a dependency only when something takes it.
        app = _litestar(widget_context=litestar_context_reading_name)
        client = LitestarClient(app=app)
    with pytest.raises(BaseException) as info:
        with client:
            pass
    error = info.value
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    assert isinstance(error, TypeError), repr(error)
    assert str(error) == (
        "GET /widgets filters DepQueryWidget rows by ?name=, and a dependency "
        "of the route reads ?name= too, so one value would answer both. Fix it: "
        "leave name out of the resource's filters=, or have the dependency read "
        "its query parameter under another name."
    ), error


# -- every level a dependency can be given at -----------------------------------------
#
# FastAPI runs a dependency given to the app, to `include_router` or to the
# router on each route under it. Litestar resolves one given at any layer when
# something takes it, here the router's context function.

LEVELS = ["app", "include", "router"]


async def fastapi_require_token(token: str | None = Query(default=None)) -> None:
    if token != "k":
        raise HTTPException(status_code=401)


def _fastapi_at(level: str, dependency: Any, *, children: bool = True) -> FastAPI:
    """The widgets router, and its parts sub-route, under one dependency at `level`."""
    given = [Depends(dependency)]
    parts_router = FastAPIRouter(
        parts,
        prefix="/parts",
        context=fastapi_context,
        dependencies=given if level == "router" else None,
    )
    widgets_router = FastAPIRouter(
        widgets,
        prefix="/widgets",
        context=fastapi_context,
        dependencies=given if level == "router" else None,
        children={"parts": parts_router} if children else None,
    )
    app = FastAPI(dependencies=given if level == "app" else None)
    app.include_router(
        widgets_router, dependencies=given if level == "include" else None
    )
    install(app)
    return app


async def litestar_require_token(
    token: Annotated[str | None, QueryParameter()] = None,
) -> bool:
    if token != "k":
        raise NotAuthorizedException()
    return True


async def litestar_reads_name(
    name: Annotated[str | None, QueryParameter()] = None,
) -> bool:
    """A dependency that reads ?name=, the name of a filter column."""
    return True


async def litestar_context_taking_check(
    tenant: Annotated[str, QueryParameter()], checked: NamedDependency[bool]
) -> dict[str, Any]:
    return {"tenant": tenant}


def _litestar_at(level: str, dependency: Any, *, children: bool = True) -> Litestar:
    """The widgets router, and its parts sub-route, under one dependency at `level`."""
    given = {"checked": Provide(dependency)}
    parts_router = LitestarRouter(
        parts,
        path="/parts",
        context=litestar_context_taking_check,
        dependencies=given if level == "router" else None,
    )
    widgets_router = LitestarRouter(
        widgets,
        path="/widgets",
        context=litestar_context_taking_check,
        dependencies=given if level == "router" else None,
        children={"parts": parts_router} if children else None,
    )
    included = Router(
        path="/",
        route_handlers=[widgets_router],
        dependencies=given if level == "include" else None,
    )
    return Litestar(
        [included],
        dependencies=given if level == "app" else None,
        plugins=[FerroPlugin()],
    )


def _app_at(framework: str, level: str, dependency: str, **options: Any) -> Any:
    if framework == "fastapi":
        given = {"token": fastapi_require_token, "name": fastapi_reads_name}
        return _fastapi_at(level, given[dependency], **options)
    given = {"token": litestar_require_token, "name": litestar_reads_name}
    return _litestar_at(level, given[dependency], **options)


def _started(framework: str, app: Any) -> Any:
    if framework == "fastapi":
        return FastAPIClient(app)
    return LitestarClient(app=app)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_list_leaves_a_query_parameter_to_a_dependency_given_at_any_level(
    db_url, framework, level
):
    await _seed(db_url)
    with _started(framework, _app_at(framework, level, "token")) as client:
        answers = {
            path: (
                client.get(path, params={"tenant": "a", "token": "k"}),
                client.get(path, params={"tenant": "a"}),
            )
            for path in ("/widgets", "/widgets/1/parts")
        }
    for path, (served, no_token) in answers.items():
        assert served.status_code == 200, (path, served.text)
        assert no_token.status_code == 401, (path, no_token.text)
    assert [card["name"] for card in answers["/widgets"][0].json()["items"]] == ["Gear"]


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_filter_column_a_dependency_reads_stops_the_app_at_any_level(
    framework, level
):
    """The same refusal whichever level the dependency is given at."""
    app = _app_at(framework, level, "name", children=False)
    with pytest.raises(BaseException) as info:
        with _started(framework, app):
            pass
    error = info.value
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    assert isinstance(error, TypeError), repr(error)
    assert str(error) == (
        "GET /widgets filters DepQueryWidget rows by ?name=, and a dependency "
        "of the route reads ?name= too, so one value would answer both. Fix it: "
        "leave name out of the resource's filters=, or have the dependency read "
        "its query parameter under another name."
    ), error


# -- Litestar: a guard reads the connection, so the list cannot know its reads -------


async def litestar_plain_context(
    tenant: Annotated[str, QueryParameter()],
) -> dict[str, Any]:
    return {"tenant": tenant}


def require_api_key_guard(connection: Any, _: Any) -> None:
    if connection.query_params.get("api_key") != "k":
        raise NotAuthorizedException()


async def fastapi_reads_api_key_itself(request: Request) -> None:
    """A check that reads the query string itself and declares no parameter."""
    if request.query_params.get("api_key") != "k":
        raise HTTPException(status_code=401)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_query_parameter_a_check_reads_undeclared_is_refused_naming_the_dependency_fix(
    db_url, framework
):
    """A Litestar guard, or a FastAPI dependency reading the query string itself: one body."""
    await _seed(db_url)
    if framework == "fastapi":
        app: Any = FastAPI()
        app.include_router(
            FastAPIRouter(
                widgets,
                prefix="/widgets",
                context=fastapi_context,
                dependencies=[Depends(fastapi_reads_api_key_itself)],
            )
        )
        install(app)
    else:
        app = Litestar(
            [
                LitestarRouter(
                    widgets,
                    path="/widgets",
                    context=litestar_plain_context,
                    guards=[require_api_key_guard],
                )
            ],
            plugins=[FerroPlugin()],
        )
    with _started(framework, app) as client:
        listed = client.get("/widgets", params={"tenant": "a", "api_key": "k"})
        one = client.get("/widgets/1", params={"tenant": "a", "api_key": "k"})
    assert one.status_code == 200, one.text
    assert listed.status_code == 422, listed.text
    assert listed.json() == {
        "type": UNKNOWN,
        "title": "Unknown query parameter",
        "status": 422,
        "detail": (
            "The query parameter api_key is not one this list reads; it reads "
            "name, sort, limit and after. If a check of this route reads it, "
            "declare it as a query parameter of a dependency the router's "
            "context= function takes: a list leaves the query parameters its "
            "dependencies declare to them."
        ),
    }


# -- the fix as the refusal words it: a dependency the context= function takes ----------


async def fastapi_check_key(api_key: str | None = Query(default=None)) -> None:
    if api_key != "k":
        raise HTTPException(status_code=401)


async def fastapi_context_taking_key_check(
    tenant: str = Query(), checked: None = Depends(fastapi_check_key)
) -> dict[str, Any]:
    return {"tenant": tenant}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_a_check_declared_on_a_dependency_the_context_takes_is_served_and_runs(
    db_url, framework
):
    """The refusal's fix followed as written: the list accepts the parameter, and the check runs."""
    await _seed(db_url)
    if framework == "fastapi":
        app: Any = FastAPI()
        app.include_router(
            FastAPIRouter(
                widgets, prefix="/widgets", context=fastapi_context_taking_key_check
            )
        )
        install(app)
    else:
        app = Litestar(
            [
                LitestarRouter(
                    widgets,
                    path="/widgets",
                    context=litestar_context_taking_check,
                    dependencies={"checked": Provide(litestar_require_key)},
                )
            ],
            plugins=[FerroPlugin()],
        )
    with _started(framework, app) as client:
        served = client.get("/widgets", params={"tenant": "a", "api_key": "k"})
        checked = client.get("/widgets", params={"tenant": "a", "api_key": "bad"})
    assert served.status_code == 200, served.text
    assert [card["name"] for card in served.json()["items"]] == ["Gear"]
    assert checked.status_code == 401, checked.text


# -- FastAPI: a security scheme FastAPI reads from the query string ------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("level", LEVELS)
async def test_a_list_leaves_an_api_key_query_parameter_to_its_scheme_at_any_level(
    db_url, level
):
    await _seed(db_url)
    with FastAPIClient(_fastapi_at(level, APIKeyQuery(name="token"))) as client:
        answers = {
            path: client.get(path, params={"tenant": "a", "token": "k"})
            for path in ("/widgets", "/widgets/1/parts")
        }
        unknown = client.get(
            "/widgets", params={"tenant": "a", "token": "k", "colour": "red"}
        )
    for path, served in answers.items():
        assert served.status_code == 200, (path, served.text)
    assert unknown.status_code == 422, unknown.text


@pytest.mark.parametrize("level", LEVELS)
def test_an_api_key_query_named_like_a_filter_column_stops_the_app_at_any_level(
    level,
):
    app = _fastapi_at(level, APIKeyQuery(name="name"), children=False)
    with pytest.raises(BaseException) as info:
        with FastAPIClient(app):
            pass
    error = info.value
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    assert isinstance(error, TypeError), repr(error)
    assert str(error) == (
        "GET /widgets filters DepQueryWidget rows by ?name=, and a dependency "
        "of the route reads ?name= too, so one value would answer both. Fix it: "
        "leave name out of the resource's filters=, or have the dependency read "
        "its query parameter under another name."
    ), error
