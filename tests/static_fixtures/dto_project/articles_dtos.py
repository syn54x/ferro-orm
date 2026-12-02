# Written by `ferro dto sync` from the DTOs declared in articles. Do not edit
# this file: change __ferro_dtos__ there and run `ferro dto sync` again.
# fmt: off
# ruff: noqa

from ferro.dto import require_current

# Refuses this file, before it imports a model or builds a class, once sync
# would write any other line of it differently.
require_current("articles", "e0f31c88b47ba862")

from articles import Article
from ferro.dto import column, config, update_column
from pydantic import BaseModel, SecretStr
from typing import Annotated


class ArticleWrite(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleWrite")
    # Runs Article's field validators: title_is_not_shouted on title

    title: Annotated[str, column(Article, "title")]
    token: Annotated[SecretStr, column(Article, "token")]
    tags: list[str] = column(Article, "tags")
    slug: str = column(Article, "slug")


class ArticleUpdate(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleUpdate")
    # Runs Article's field validators: title_is_not_shouted on title

    title: str | None = update_column(Article, "title")
    summary: str | None = update_column(Article, "summary")
