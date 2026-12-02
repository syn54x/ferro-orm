"""`ferro dto sync` writes read DTOs: built from a fetched row, checking types only.

```python
class ArticleRead(BaseModel):
    model_config = config(Article, from_attributes=True)
    __ferro_dto__ = (Article, "ArticleRead")

    title: str
    id: int
    price: Annotated[Decimal, serializers(Article, "price")]
    title_length: int
```

Every test runs the command in-process inside a throwaway project under
`tmp_path` whose `ferro.toml` names `articles`, then imports the file it
wrote, as a developer's application would.
"""

from __future__ import annotations

import importlib
import sys
import textwrap
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

import pytest
from annotated_types import Gt
from pydantic import AfterValidator, BaseModel, PlainSerializer, ValidationError

import ferro
from ferro import Field, Model
from ferro.dto import serializers
from tests.test_cli_dto_sync import sync

pytestmark = pytest.mark.usefixtures("isolated_imports", "clean_registry")

ARTICLES = """
from decimal import Decimal
from typing import Annotated

from pydantic import PlainSerializer, field_validator

from ferro import Field, Model, Read, fn

CHECKED: list[object] = []


class Article(Model):
    __ferro_dtos__ = {
        "ArticleRead": Read(
            lambda article: (
                article.title,
                article.id,
                article.price,
                article.title_length,
            )
        ),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=120)
    price: Annotated[Decimal, PlainSerializer(str)]
    title_length: int = Field(generated=lambda article: fn.length(article.title))

    @field_validator("title")
    @classmethod
    def title_is_not_long(cls, title: str) -> str:
        CHECKED.append(title)
        if len(title) > 100:
            raise ValueError("a title is at most 100 characters")
        return title
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FERRO_CONFIG", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.chdir(root)
    (root / "ferro.toml").write_text('models = ["articles"]\ndialects = ["sqlite"]\n')
    return root


@pytest.fixture
def ArticleRead(project: Path, capsys: pytest.CaptureFixture[str]) -> type:
    (project / "articles.py").write_text(textwrap.dedent(ARTICLES))
    code, _, err = sync(capsys)
    assert code == 0, err
    return importlib.import_module("articles_dtos").ArticleRead


def row(**values: object) -> SimpleNamespace:
    """An object with an article's attributes, as a fetched instance has them."""
    article = {"id": 7, "title": "On sorting", "price": Decimal("2.50")}
    return SimpleNamespace(**{**article, "title_length": 10, **values})


# -- happy paths -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_read_dto_is_built_from_a_fetched_article(ArticleRead: type, db_url):
    Article = sys.modules["articles"].Article
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        saved = await Article.create(title="On sorting", price=Decimal("2.50"))
    async with ferro.engines.session():
        article = await Article.get(saved.id)

    read = ArticleRead.model_validate(article)

    assert ArticleRead.model_config["from_attributes"] is True
    assert (read.title, read.id, read.price) == (
        "On sorting",
        saved.id,
        Decimal("2.50"),
    )
    assert read.title_length == 10


def test_the_fields_are_in_the_lambdas_order_and_all_required(
    project: Path, ArticleRead: type
):
    text = (project / "articles_dtos.py").read_text()

    assert "    title: str\n    id: int\n" in text
    assert list(ArticleRead.model_validate(row()).model_dump()) == [
        "title",
        "id",
        "price",
        "title_length",
    ]
    assert all(field.is_required() for field in ArticleRead.model_fields.values())


def test_a_generated_column_is_on_the_dto(ArticleRead: type):
    assert ArticleRead.model_validate(row(title_length=10)).title_length == 10


# -- edge cases --------------------------------------------------------------------


def test_the_key_is_typed_without_none(ArticleRead: type):
    assert ArticleRead.model_fields["id"].annotation is int


def test_a_row_breaking_a_tightened_rule_still_reads(ArticleRead: type):
    checked = sys.modules["articles"].CHECKED

    read = ArticleRead.model_validate(row(title="x" * 130))

    assert read.title == "x" * 130
    assert checked == []


def test_the_json_schema_shows_types_and_no_constraint(ArticleRead: type):
    properties = ArticleRead.model_json_schema()["properties"]

    assert properties["title"] == {"title": "Title", "type": "string"}
    for shown in properties.values():
        assert not {"maxLength", "pattern", "minimum", "maximum"} & set(shown)


def test_a_serializer_in_the_annotated_metadata_is_kept(
    project: Path, ArticleRead: type
):
    text = (project / "articles_dtos.py").read_text()

    assert '    price: Annotated[Decimal, serializers(Article, "price")]\n' in text
    assert "    title_length: int\n" in text
    assert ArticleRead.model_validate(row()).model_dump()["price"] == "2.50"


# -- error paths -------------------------------------------------------------------


def test_a_value_of_the_wrong_type_is_refused_naming_the_field(
    ArticleRead: type,
):
    with pytest.raises(ValidationError) as refused:
        ArticleRead.model_validate(row(id="seven"))

    assert [error["loc"] for error in refused.value.errors()] == [("id",)]


def test_serializers_returns_the_annotated_serializers_and_nothing_else():
    class Invoice(Model):
        id: int | None = Field(default=None, primary_key=True)
        total: Annotated[
            Decimal, Gt(0), AfterValidator(lambda total: total), PlainSerializer(str)
        ]

    class InvoiceRead(BaseModel):
        total: Annotated[Decimal, serializers(Invoice, "total")]

    assert InvoiceRead(total=Decimal("-1")).model_dump() == {"total": "-1"}
    assert InvoiceRead.model_fields["total"].is_required()
