"""Runnable companion to the DTOs guide's Litestar section (docs/pages/guide/dtos.md).

A Litestar app whose hand-written handlers take the DTO classes from
``dtos.py`` as their bodies and return reader rows. It runs through
Litestar's sync ``TestClient`` used with ``with``, so the app's own startup
connects Ferro.
"""

import json

from litestar.testing import TestClient

# --8<-- [start:app]
from litestar import Litestar, get, patch, post
from litestar.middleware import ASGIMiddleware

from dtos import Article, ArticleCard, ArticleCreate, ArticleEdit
from ferro import connect, engines
from ferro.rest.litestar import FerroPlugin


async def connect_ferro() -> None:
    await connect("sqlite::memory:", auto_migrate=True)


class SessionMiddleware(ASGIMiddleware):
    async def handle(self, scope, receive, send, next_app) -> None:
        async with engines.session():
            await next_app(scope, receive, send)


@post("/articles")
async def create_article(data: ArticleCreate) -> ArticleCard:
    article = data.create_instance()
    await article.save()
    return await ArticleCard.get(article.id)


@patch("/articles/{pk:int}")
async def edit_article(pk: int, data: ArticleEdit) -> ArticleCard:
    row = await Article.get(pk)
    await row.save(only=data.update_instance(row))
    return await ArticleCard.get(pk)


@get("/articles")
async def published_articles() -> list[ArticleCard]:
    return await ArticleCard.where(lambda article: article.is_draft == False).all()


app = Litestar(
    route_handlers=[create_article, edit_article, published_articles],
    on_startup=[connect_ferro],
    middleware=[SessionMiddleware()],
    plugins=[FerroPlugin()],
)
# --8<-- [end:app]


def main() -> None:
    # --8<-- [start:requests]
    with TestClient(app=app) as client:
        created = client.post(
            "/articles", json={"title": "On Computable Numbers", "body": "A number..."}
        )
        print(created.status_code, created.json())

        edited = client.patch("/articles/1", json={"is_draft": False})
        print(edited.status_code, edited.json())

        print(client.get("/articles").json())
        # --8<-- [end:requests]

        # --8<-- [start:refusals]
        extra = client.post(
            "/articles", json={"title": "Draft", "body": "Text", "is_admin": True}
        )
        print(extra.status_code, json.dumps(extra.json(), indent=2))

        refused = client.post("/articles", json={"title": 42, "body": "Text"})
        print(refused.status_code, json.dumps(refused.json(), indent=2))
        # --8<-- [end:refusals]

        # --8<-- [start:openapi]
        document = client.get("/schema/openapi.json").json()
        operation = document["paths"]["/articles"]["post"]
        print(operation["requestBody"]["content"]["application/json"]["schema"])
        # --8<-- [end:openapi]


if __name__ == "__main__":
    main()
