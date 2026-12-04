"""Typing: the runtime-value spelling."""

from typing import reveal_type

from fastapi import FastAPI
from pydantic import Base64Bytes

from ferro import Field, Model


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    avatar: Base64Bytes
    content: str


ArticleRead = Article.slice(lambda article: (article.id, article.avatar))
reveal_type(ArticleRead)  # S1
app = FastAPI()


@app.get("/a/{pk}", response_model=ArticleRead)  # S2: a value in response_model
async def one(pk: int) -> ArticleRead:  # S3: a runtime value as an annotation
    row = await ArticleRead.get(pk)
    reveal_type(row)  # S4
    reveal_type(row.avatar)  # S5
    row.nope  # S6: a name no column has
    return row


async def loose(pk: int):
    row = await ArticleRead.get(pk)
    reveal_type(row)  # S7
    reveal_type(row.avatar)  # S8
    row.nope  # S9


ViaAttr = Article.slice(Article.avatar)  # S10: the class-attribute spelling
reveal_type(Article.avatar)  # S11
