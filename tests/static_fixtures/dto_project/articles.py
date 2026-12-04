"""The models module of the DTO fixture project; `articles_dtos.py` is what `ferro dto sync` writes for it.

test_cli_dto_sync.py holds the checked-in `articles_dtos.py` to what sync
renders for this module, byte for byte, and test_static_contracts.py runs
`ty` over `good_dtos.py` and `bad_dtos.py`, which use it.
"""

from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    SecretStr,
    StringConstraints,
    field_validator,
)

from ferro import Field, Model, Read, Update, Write

type Title = Annotated[str, StringConstraints(max_length=120)]
"""A `type` alias the generated file imports by name."""

type Pair[T] = tuple[T, T]
"""A generic one, printed with its argument."""


class Titled(BaseModel):
    @field_validator("title", check_fields=False)
    @classmethod
    def title_is_not_shouted(cls, title: str) -> str:
        if title.isupper():
            raise ValueError("a title is not written in capitals")
        return title


class Article(Titled, Model):
    __ferro_dtos__ = {
        "ArticleWrite": Write(
            lambda article: (article.title, article.token, article.tags, article.slug)
        ),
        "ArticleUpdate": Update(
            lambda article: (article.title, article.summary, article.labels)
        ),
        "ArticleRead": Read(
            lambda article: (article.id, article.heading, article.labels)
        ),
    }
    model_config = ConfigDict(str_strip_whitespace=True)

    id: int | None = Field(default=None, primary_key=True)
    slug: Annotated[str, AfterValidator(lambda slug: slug.lower())] = "draft"
    title: str = Field(unique=True, max_length=120)
    tags: list[str] = Field(default_factory=list)
    token: SecretStr
    summary: str | None = None
    featured: bool = False
    heading: Title = "h"
    labels: Pair[Title] = ("a", "b")
