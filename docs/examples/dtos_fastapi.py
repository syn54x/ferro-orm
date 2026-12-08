"""Runnable companion to the DTOs guide's FastAPI section (docs/pages/guide/dtos.md).

A FastAPI app whose hand-written routes take the DTO classes from ``dtos.py``
as their bodies and return reader rows. It runs through FastAPI's sync
``TestClient`` used with ``with``, so the app's own lifespan connects Ferro.
"""

import json

from fastapi.testclient import TestClient

# --8<-- [start:app]
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from dtos import Article, ArticleCard, ArticleCreate, ArticleEdit
from ferro import connect, engines
from ferro.rest.fastapi import install


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect("sqlite::memory:", auto_migrate=True)
    yield


async def session():
    async with engines.session():
        yield


app = FastAPI(lifespan=lifespan, dependencies=[Depends(session)])


@app.post("/articles", status_code=201)
async def create_article(body: ArticleCreate) -> ArticleCard:
    article = body.create_instance()
    await article.save()
    return await ArticleCard.get(article.id)


@app.patch("/articles/{pk}")
async def edit_article(pk: int, body: ArticleEdit) -> ArticleCard:
    row = await Article.get(pk)
    await row.save(only=body.update_instance(row))
    return await ArticleCard.get(pk)


@app.get("/articles")
async def published_articles() -> list[ArticleCard]:
    return await ArticleCard.where(lambda article: article.is_draft == False).all()


install(app)
# --8<-- [end:app]


def main() -> None:
    # --8<-- [start:requests]
    with TestClient(app) as client:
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
        document = client.get("/openapi.json").json()
        operation = document["paths"]["/articles"]["post"]
        print(operation["requestBody"]["content"]["application/json"]["schema"])
        # --8<-- [end:openapi]


if __name__ == "__main__":
    main()
