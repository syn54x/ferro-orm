"""PROTOTYPE (Epic #1074): what ty sees on a write DTO declared as a class.

Checked by tests/test_model_input_class.py with `ty check`; never run.
"""

from typing import assert_type

from ferro import Field, Model
from ferro.model_input import ModelInput


class StArticle(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    owner_id: int = 0


class StArticleCreate(ModelInput[StArticle]):
    title: str
    body: str


async def create(body: StArticleCreate) -> None:
    article = body.create_instance(owner_id=1)
    assert_type(article, StArticle)
    assert_type(article.title, str)
    assert_type(StArticleCreate.dto_columns, tuple[str, ...])
