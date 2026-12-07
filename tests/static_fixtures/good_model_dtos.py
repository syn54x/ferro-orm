"""A model's DTOs as `Model.dtos()` types them: every line here type-checks.

Each entry is a read DTO's `Dto`, or a write or update DTO's model input
class, and a caller narrows it before use. Checked by
tests/test_static_contracts.py with `ty check`; never run.
"""

from typing import Any, assert_type

from ferro import Dto, Field, Model, ModelInput, ModelUpdate, Read, Update, Write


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
assert_type(dtos["ArticleUpdate"], Dto | type[ModelInput[Any]] | type[ModelUpdate[Any]])

update = dtos["ArticleUpdate"]
assert isinstance(update, type)
assert_type(update.dto_columns, tuple[str, ...])
# A type checker cannot tell that no class subclasses both forms, so a caller
# who builds a body rules the other form out.
assert not issubclass(update, ModelInput)
assert_type(update(title="New").update_instance(row), frozenset[str])

write = dtos["ArticleWrite"]
assert isinstance(write, type) and not issubclass(write, ModelUpdate)
values: dict[str, Any] = {"title": "New"}
assert_type(write(**values).create_instance(), Any)

read = dtos["ArticleRead"]
assert isinstance(read, Dto)
assert_type(read.columns, tuple[str, ...])
