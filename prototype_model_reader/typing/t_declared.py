"""Typing: the declared spelling."""

from typing import reveal_type

from fastapi import FastAPI
from pydantic import Base64Bytes

from ferro import Field, Model, ModelReader


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    avatar: Base64Bytes
    content: str


class ArticleRead(ModelReader, of=Article):  # D1: the class keyword
    id: int | None
    avatar: Base64Bytes


app = FastAPI()


@app.get("/a/{pk}", response_model=ArticleRead)  # D2
async def one(pk: int) -> ArticleRead:  # D3
    row = await ArticleRead.get(pk)
    reveal_type(row)  # D4
    reveal_type(row.avatar)  # D5
    reveal_type(row.id)  # D6
    row.content  # D7: a column the reader does not list
    await row.save()  # D8: a write
    rows = await ArticleRead.where(lambda article: article.id == pk).all()
    reveal_type(rows)  # D9
    first = await ArticleRead.where(lambda article: article.id == pk).first()
    reveal_type(first)  # D10
    return row


async def filters(pk: int) -> list[ArticleRead]:
    # D11: filtering on a column of the model that the reader does not list
    return await ArticleRead.where(lambda article: article.content == "x").all()


async def model_reads(pk: int) -> None:
    reveal_type(await Article.get(pk))  # D12: the model's own reads, now inherited
    reveal_type(await Article.where(lambda article: article.id == pk).first())  # D13
    reveal_type(await Article.all())  # D14
