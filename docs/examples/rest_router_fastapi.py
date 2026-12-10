"""Runnable companion to the REST router guide's FastAPI tab (docs/pages/guide/rest-router.md).

A FastAPI app serving the articles of ``dtos.py`` through a ``FastAPIRouter``.
It runs through FastAPI's sync ``TestClient`` used with ``with``, so the app's
own lifespan connects Ferro, and the rows are added on the app's own loop
before the requests.
"""

import json

from fastapi.testclient import TestClient

# --8<-- [start:app]
from contextlib import asynccontextmanager

from fastapi import FastAPI

from dtos import Article
from ferro import connect
from ferro.rest import Resource
from ferro.rest.fastapi import FastAPIRouter, install

# --8<-- [start:resource]
articles = Resource(
    Article,
    read=Article.dtos()["ArticleWithAuthor"],
    filters=lambda article: (article.is_draft, article.author_id),
    sorts=lambda article: (article.title,),
)
# --8<-- [end:resource]


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect("sqlite::memory:", auto_migrate=True)
    yield


app = FastAPI(lifespan=lifespan)
app.include_router(FastAPIRouter(articles, prefix="/articles", tags=["articles"]))
install(app)
# --8<-- [end:app]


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
                    title="Notes on the Analytical Engine", body="", author_id=ada.id
                ),
                Article(
                    title="The Education of a Computer", body="", author_id=grace.id
                ),
                Article(
                    title="Sketch of a Difference Engine", body="", author_id=ada.id
                ),
                Article(title="An Unsigned Letter", body=""),
            ]
        )


def main() -> None:
    with TestClient(app) as client:
        client.portal.call(add_articles)

        # --8<-- [start:list]
        first = client.get("/articles", params={"limit": 2}).json()
        print(json.dumps(first, indent=2))

        rest = client.get(
            "/articles", params={"limit": 2, "after": first["next_cursor"]}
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
        refused = client.get("/articles", params={"after": "not-a-cursor"})
        print(refused.status_code, refused.headers["content-type"])
        print(json.dumps(refused.json(), indent=2))
        # --8<-- [end:invalid-cursor]

        # --8<-- [start:sorted]
        params = {"author_id": 1, "sort": "-title", "limit": 1}
        first = client.get("/articles", params=params).json()
        print(json.dumps(first, indent=2))

        rest = client.get(
            "/articles", params={**params, "after": first["next_cursor"]}
        ).json()
        print(json.dumps(rest, indent=2))
        # --8<-- [end:sorted]

        # --8<-- [start:invalid-sort]
        refused = client.get("/articles", params={"sort": "body"})
        print(refused.status_code, refused.headers["content-type"])
        print(json.dumps(refused.json(), indent=2))
        # --8<-- [end:invalid-sort]

        # --8<-- [start:unknown-query-parameter]
        refused = client.get("/articles", params={"auther_id": 1})
        print(refused.status_code, refused.headers["content-type"])
        print(json.dumps(refused.json(), indent=2))
        # --8<-- [end:unknown-query-parameter]


if __name__ == "__main__":
    main()
