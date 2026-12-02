# Written by `ferro dto sync` from the DTOs declared in articles. Do not edit
# this file: change __ferro_dtos__ there and run `ferro dto sync` again.
# fmt: off
# ruff: noqa

from articles import Article
from ferro.dto import column, config, require_current, update_column
from pydantic import BaseModel, SecretStr
from typing import Annotated


class ArticleWrite(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleWrite")

    title: Annotated[str, column(Article, "title")]
    token: Annotated[SecretStr, column(Article, "token")]
    tags: list[str] = column(Article, "tags")
    slug: str = column(Article, "slug")


class ArticleUpdate(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleUpdate")

    title: str | None = update_column(Article, "title")
    summary: str | None = update_column(Article, "summary")


# Refuses this file once the DTOs declared in its models module change.
require_current("articles", "cb5f2b28bf478ebf")
