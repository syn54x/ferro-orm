"""Runnable companion to the REST router guide's Litestar tab (docs/pages/guide/rest-router.md).

A Litestar app serving the articles of ``dtos.py`` through a
``LitestarRouter``. It runs through Litestar's sync ``TestClient`` used with
``with``, so the app's own startup connects Ferro, and the rows are added on
the app's own loop before the requests.
"""

import json

from dataclasses import dataclass

from litestar import Request, get
from litestar.connection import ASGIConnection
from litestar.di import NamedDependency, Provide
from litestar.exceptions import NotAuthorizedException, PermissionDeniedException
from litestar.handlers.base import BaseRouteHandler
from litestar.testing import TestClient

from dtos import Author
from ferro import ModelInput, engines
from rest_router_relations import Player, Team, add_teams

# --8<-- [start:app]
from litestar import Litestar

from dtos import Article
from ferro import connect
from ferro.rest import Resource
from ferro.rest.litestar import FerroPlugin, LitestarRouter

# --8<-- [start:resource]
articles = Resource(
    Article,
    read=Article.dtos()["ArticleWithAuthor"],
    filters=lambda article: (article.is_draft, article.author_id),
    sorts=lambda article: (article.title,),
)
# --8<-- [end:resource]


async def connect_ferro() -> None:
    await connect("sqlite::memory:", auto_migrate=True)


app = Litestar(
    [LitestarRouter(articles, path="/articles", tags=["articles"])],
    on_startup=[connect_ferro],
    plugins=[FerroPlugin()],
)
# --8<-- [end:app]


# The sections on request context, access checks and scope serve a second
# app; `list_app` keeps the one above for the sections before them.
list_app = app


# --8<-- [start:context]
@dataclass
class User:
    id: int


async def current_user(request: Request) -> User:
    """Your app's own authentication: here, the user's id from a header."""
    return User(id=int(request.headers["x-user-id"]))


async def context(current_user: NamedDependency[User]) -> dict:
    return {"author_id": current_user.id}


# --8<-- [end:context]


# --8<-- [start:check]
def require_login(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if "x-user-id" not in connection.headers:
        raise NotAuthorizedException("Sign in first")


# --8<-- [end:check]


# --8<-- [start:scope]
articles = Resource(
    Article,
    read=Article.dtos()["ArticleWithAuthor"],
    scope={"author_id": "author_id"},
    where=lambda article: article.is_draft == False,
)
# --8<-- [end:scope]


# --8<-- [start:hand-written]
@get("/my-articles", dependencies={"ctx": Provide(context)})
async def my_articles(ctx: NamedDependency[dict]) -> dict:
    async with engines.session():
        page = await articles.page(ctx)
        count = await articles.count(ctx)
    return {"titles": [row.title for row in page.items], "count": count}


# --8<-- [end:hand-written]


# --8<-- [start:router]
app = Litestar(
    [
        LitestarRouter(
            articles, path="/articles", context=context, guards=[require_login]
        ),
        my_articles,
    ],
    dependencies={"current_user": Provide(current_user)},
    on_startup=[connect_ferro],
    plugins=[FerroPlugin()],
)
# --8<-- [end:router]

# The writes section serves a third app; `scoped_app` keeps the one above.
scoped_app = app


# --8<-- [start:writes]
class ArticleDraft(ModelInput[Article]):
    title: str
    body: str
    is_draft: bool


articles = Resource(
    Article,
    read=Article.dtos()["ArticleWithAuthor"],
    create=ArticleDraft,
    update=Article.dtos()["ArticleUpdate"],
    scope={"author_id": "author_id"},
    where=lambda article: article.is_draft == False,
)
authors = Resource(
    Author,
    read=Author.dtos()["AuthorCard"],
    create=Author.dtos()["AuthorCreate"],
    routes=("page", "get", "create"),
)

app = Litestar(
    [
        LitestarRouter(articles, path="/articles", context=context),
        LitestarRouter(authors, path="/authors"),
    ],
    dependencies={"current_user": Provide(current_user)},
    on_startup=[connect_ferro],
    plugins=[FerroPlugin()],
)
# --8<-- [end:writes]


# The relations section serves a fourth app; `writes_app` keeps the one above.
writes_app = app


# --8<-- [start:relations]
def require_coach(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    if connection.headers.get("x-coach") != "yes":
        raise PermissionDeniedException("Coaches only")


players = Resource(
    Player,
    read=Player.dtos()["PlayerCard"],
    create=Player.dtos()["PlayerCreate"],
)
teams = Resource(Team, read=Team.dtos()["TeamCard"])

players_router = LitestarRouter(players, path="/players", guards=[require_coach])
teams_router = LitestarRouter(
    teams, path="/teams", children={"players": players_router}
)

app = Litestar(
    [teams_router, players_router],
    on_startup=[connect_ferro],
    plugins=[FerroPlugin()],
)
# --8<-- [end:relations]


async def add_articles() -> None:
    """The two authors and four articles of the DTOs guide."""
    from dtos import Author
    from ferro import engines

    async with engines.session():
        ada = await Author.create(name="Ada Lovelace", email="ada@example.com")
        grace = await Author.create(name="Grace Hopper", email="grace@example.com")
        await Article.bulk_create(
            [
                Article(
                    title="Notes on the Analytical Engine",
                    body="",
                    is_draft=False,
                    author_id=ada.id,
                ),
                Article(
                    title="The Education of a Computer",
                    body="",
                    is_draft=False,
                    author_id=grace.id,
                ),
                Article(
                    title="Sketch of a Difference Engine", body="", author_id=ada.id
                ),
                Article(title="An Unsigned Letter", body="", is_draft=False),
            ]
        )


def main() -> None:
    with TestClient(app=list_app) as client:
        client.blocking_portal.call(add_articles)

        # --8<-- [start:list]
        first = client.get("/articles", params={"page[limit]": 2}).json()
        print(json.dumps(first, indent=2))

        rest = client.get(
            "/articles", params={"page[limit]": 2, "page[after]": first["next_cursor"]}
        ).json()
        print(json.dumps(rest, indent=2))
        # --8<-- [end:list]

        # --8<-- [start:get]
        print(client.get("/articles/1").json())
        # --8<-- [end:get]

        # --8<-- [start:not-found]
        missing = client.get("/articles/99")
        print(missing.status_code, missing.headers["content-type"])
        print(json.dumps(missing.json(), indent=2))
        # --8<-- [end:not-found]

        # --8<-- [start:invalid-cursor]
        refused = client.get("/articles", params={"page[after]": "not-a-cursor"})
        print(refused.status_code, refused.headers["content-type"])
        print(json.dumps(refused.json(), indent=2))
        # --8<-- [end:invalid-cursor]

        # --8<-- [start:sorted]
        params = {"filter[author_id]": 1, "sort": "-title", "page[limit]": 1}
        first = client.get("/articles", params=params).json()
        print(json.dumps(first, indent=2))

        rest = client.get(
            "/articles", params={**params, "page[after]": first["next_cursor"]}
        ).json()
        print(json.dumps(rest, indent=2))
        # --8<-- [end:sorted]

        # --8<-- [start:invalid-sort]
        refused = client.get("/articles", params={"sort": "body"})
        print(refused.status_code, refused.headers["content-type"])
        print(json.dumps(refused.json(), indent=2))
        # --8<-- [end:invalid-sort]

        # --8<-- [start:unknown-query-parameter]
        refused = client.get("/articles", params={"filter[auther_id]": 1})
        print(refused.status_code, refused.headers["content-type"])
        print(json.dumps(refused.json(), indent=2))
        # --8<-- [end:unknown-query-parameter]

        # --8<-- [start:unknown-bare-name]
        refused = client.get("/articles", params={"author_id": 1})
        print(refused.json()["detail"])
        # --8<-- [end:unknown-bare-name]

    # The second app connects in its own startup, as the first one did.
    from ferro import reset_engine

    reset_engine()
    with TestClient(app=scoped_app) as client:
        client.blocking_portal.call(add_articles)

        # --8<-- [start:scoped]
        ada = {"x-user-id": "1"}
        print(json.dumps(client.get("/articles", headers=ada).json(), indent=2))
        for path in ("/articles/1", "/articles/2", "/articles/3"):
            print(path, client.get(path, headers=ada).status_code)
        # --8<-- [end:scoped]

        # --8<-- [start:hand-written-request]
        print(client.get("/my-articles", headers={"x-user-id": "1"}).json())
        # --8<-- [end:hand-written-request]

        # --8<-- [start:check-request]
        refused = client.get("/articles")
        print(refused.status_code, refused.json())
        # --8<-- [end:check-request]

    reset_engine()
    with TestClient(app=writes_app) as client:
        client.blocking_portal.call(add_articles)

        # --8<-- [start:create]
        ada = {"x-user-id": "1"}
        created = client.post(
            "/articles",
            json={"title": "On the Bernoulli Numbers", "body": "", "is_draft": False},
            headers=ada,
        )
        print(created.status_code, created.json())
        # --8<-- [end:create]

        # --8<-- [start:update]
        renamed = client.patch(
            "/articles/1", json={"title": "Notes on the engine"}, headers=ada
        )
        print(renamed.status_code, renamed.json())

        unchanged = client.patch("/articles/1", json={}, headers=ada)
        print(unchanged.status_code, unchanged.json())
        # --8<-- [end:update]

        # --8<-- [start:delete]
        deleted = client.delete("/articles/5", headers=ada)
        print(deleted.status_code, repr(deleted.text))
        print(client.get("/articles/5", headers=ada).status_code)
        # --8<-- [end:delete]

        # --8<-- [start:conflict]
        taken = client.post(
            "/authors", json={"name": "Ada King", "email": "ada@example.com"}
        )
        print(taken.status_code, taken.headers["content-type"])
        print(json.dumps(taken.json(), indent=2))
        # --8<-- [end:conflict]

        # --8<-- [start:outside]
        draft = client.post(
            "/articles",
            json={"title": "Unfinished", "body": "", "is_draft": True},
            headers=ada,
        )
        print(draft.status_code, draft.headers["content-type"])
        print(json.dumps(draft.json(), indent=2))
        # --8<-- [end:outside]

        # --8<-- [start:refused-body]
        refused = client.post(
            "/articles",
            json={"title": "x" * 121, "body": "", "is_draft": False},
            headers=ada,
        )
        print(refused.status_code, [error["key"] for error in refused.json()["extra"]])
        # --8<-- [end:refused-body]

    reset_engine()
    with TestClient(app=app) as client:
        client.blocking_portal.call(add_teams)

        # --8<-- [start:sub-routes]
        coach = {"x-coach": "yes"}
        first = client.get("/teams/1/players", params={"page[limit]": 2}, headers=coach)
        print(json.dumps(first.json(), indent=2))

        created = client.post("/teams/1/players", json={"name": "Grace"}, headers=coach)
        print(created.status_code, created.json())
        # --8<-- [end:sub-routes]

        # --8<-- [start:sub-route-missing]
        missing = client.get("/teams/99/players", headers=coach)
        print(missing.status_code, missing.headers["content-type"])
        print(json.dumps(missing.json(), indent=2))
        # --8<-- [end:sub-route-missing]

        # --8<-- [start:sub-route-check]
        own = client.get("/players")
        print(own.status_code, own.json())
        refused = client.get("/teams/1/players")
        print(refused.status_code, refused.json())
        # --8<-- [end:sub-route-check]


if __name__ == "__main__":
    main()
