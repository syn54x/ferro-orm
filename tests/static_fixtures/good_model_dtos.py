"""A model's DTOs as `Model.dtos()` types them: every line here type-checks.

Each entry is a read DTO's model reader, or a write or update DTO's model
input class, and a caller narrows it before use. Checked by
tests/test_static_contracts.py with `ty check`; never run.
"""

from typing import Any, assert_type

from ferro import (
    Field,
    Model,
    ModelInput,
    ModelReader,
    ModelUpdate,
    Read,
    Update,
    Write,
)


class Article(Model):
    __ferro_dtos__ = {
        "ArticleRead": Read(lambda article: (article.id, article.title)),
        "ArticleWrite": Write(lambda article: (article.title,)),
        "ArticleUpdate": Update(lambda article: (article.title,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str


row = Article(id=1, title="Notes")
dtos = Article.dtos()
assert_type(
    dtos["ArticleUpdate"],
    type[ModelReader[Any]] | type[ModelInput[Any]] | type[ModelUpdate[Any]],
)

update = dtos["ArticleUpdate"]
assert_type(update.dto_columns, tuple[str, ...])
# A type checker cannot tell that no class subclasses two forms, so a caller
# who builds a body rules the other forms out.
assert not issubclass(update, (ModelInput, ModelReader))
assert_type(update(title="New").update_instance(row), frozenset[str])

write = dtos["ArticleWrite"]
assert not issubclass(write, (ModelUpdate, ModelReader))
values: dict[str, Any] = {"title": "New"}
assert_type(write(**values).create_instance(), Any)

read = dtos["ArticleRead"]
assert issubclass(read, ModelReader)
assert_type(read.dto_columns, tuple[str, ...])
