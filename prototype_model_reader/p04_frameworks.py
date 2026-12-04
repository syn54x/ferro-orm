"""Q4: slice rows returned from FastAPI and Litestar routes."""

import asyncio
import json

import httpx
from fastapi import FastAPI
from litestar import Litestar, get
from pydantic import Base64Bytes
from shared import PG, RUNS, Article, Author, article, connect

import ferro
from ferro import ModelReader
from ferro.raw import execute

AuthorRead = Author.slice(lambda author: (author.id, author.name))
ArticleRead = Article.slice(
    *[c for c in ("id", "title", "kind", "avatar", "card", "shout") if not (PG and c == "avatar")],  # 1065 on Postgres
    author=AuthorRead,
)


class ArticleCard(ModelReader, of=Article):
    """The declared spelling, used as the Litestar return annotation below."""

    id: int | None
    title: str
    if not PG:  # 1065: a fetched Base64Bytes cannot be dumped on Postgres
        avatar: Base64Bytes


api = FastAPI()


@api.get("/cards/{pk}")
async def fa_card(pk: int) -> ArticleCard:
    async with ferro.engines.session():
        return await ArticleCard.get(pk)


@get("/cards/{pk:int}")
async def ls_card(pk: int) -> ArticleCard:
    async with ferro.engines.session():
        return await ArticleCard.get(pk)


@api.get("/articles/{pk}", response_model=ArticleRead)
async def fa_one(pk: int):
    async with ferro.engines.session():
        return await ArticleRead.get(pk)


@api.get("/articles", response_model=list[ArticleRead])
async def fa_list():
    async with ferro.engines.session():
        return await ArticleRead.where(lambda article: article.id > 0).order_by(lambda article: article.id).all()


@get("/articles/{pk:int}")
async def ls_one(pk: int) -> ArticleRead:
    async with ferro.engines.session():
        return await ArticleRead.get(pk)


@get("/articles")
async def ls_list() -> list[ArticleRead]:
    async with ferro.engines.session():
        return await ArticleRead.where(lambda article: article.id > 0).order_by(lambda article: article.id).all()


lite = Litestar([ls_one, ls_list, ls_card])


def schema_fields(doc):
    out = {}
    for name, schema in doc["components"]["schemas"].items():
        if "properties" in schema:
            out[name] = {k: (v.get("type") or v.get("$ref") or v.get("oneOf") or v.get("anyOf"), v.get("maxLength"))
                         for k, v in schema["properties"].items()}
    return out


async def main():
    backend = await connect()
    async with ferro.engines.session():
        ada = Author(name="Ada")
        await ada.save()
        a = article(author_id=ada.id)
        await a.save()
        b = article()
        await b.save()
        await execute(f"UPDATE article SET title = 'much longer than five' WHERE id = {a.id}")
        async with ferro.engines.session():
            pass
    async with ferro.engines.session():
        expected_one = (await ArticleRead.get(a.id)).model_dump(mode="json")
        expected_all = [r.model_dump(mode="json") for r in
                        await ArticleRead.where(lambda article: article.id > 0).order_by(lambda article: article.id).all()]
    print("== backend:", backend)
    print("direct dump of the slice row:", expected_one)

    for name, app in (("FastAPI", api), ("Litestar", lite)):
        RUNS.clear()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            one = await client.get(f"/articles/{a.id}")
            many = await client.get("/articles")
            card = await client.get(f"/cards/{a.id}")
            print(f"\n== {name}\n   declared class as the return annotation:", card.status_code, card.text[:200])
            docs = await client.get("/openapi.json" if name == "FastAPI" else "/schema/openapi.json")
        print("   one :", one.status_code, one.text[:400])
        print("   one equals direct dump:", one.status_code == 200 and one.json() == expected_one)
        print("   list:", many.status_code, "rows:", len(many.json()) if many.status_code == 200 else many.text[:300])
        print("   list equals direct dumps:", many.status_code == 200 and many.json() == expected_all)
        print("   AfterValidator runs during both requests:", RUNS["after_validator"],
              "| shout sent:", one.json().get("shout") if one.status_code == 200 else None,
              "| stored title longer than max_length=5 sent:", one.json().get("title") if one.status_code == 200 else None)
        if docs.status_code == 200:
            print("   OpenAPI schemas:", json.dumps(schema_fields(docs.json()), default=str))
        else:
            print("   OpenAPI:", docs.status_code, docs.text[:300])


asyncio.run(main())
