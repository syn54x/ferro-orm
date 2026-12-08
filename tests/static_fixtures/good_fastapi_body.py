"""A FastAPI route taking a declared write DTO as its body: every line type-checks.

Checked by tests/test_rest_fastapi.py with `ty check`; never run.
"""

from typing import assert_type

from fastapi import FastAPI

from ferro import Field, Model, ModelInput
from ferro.rest.fastapi import install


class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    owner_id: int = 0


class ArticleCreate(ModelInput[Article]):
    title: str
    body: str


app = FastAPI()


@app.post("/articles")
async def create_article(body: ArticleCreate) -> None:
    article = body.create_instance(owner_id=9)
    assert_type(article, Article)
    await article.save()


install(app)
