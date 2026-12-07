"""PROTOTYPE proof (#1100): a declared reader class is the reader the one builder makes.

Claim: `class ArticleRead(ModelReader[Article])` with annotated fields is,
at run time, the reader `make_reader` builds for the same columns (same
metaclass, same field definitions, same schema, same rows), and to the
repo's pinned `ty` a fetch through it returns it and a list fetch a list of it.
"""

import subprocess
from pathlib import Path

import pytest

import ferro
from ferro import Field, Model, clear_registry, reset_engine
from ferro.reader import ModelReader, make_reader

pytestmark = pytest.mark.backend_matrix


@pytest.fixture(autouse=True)
def cleanup():
    from ferro.registry import REGISTRY

    REGISTRY.reset_for_test()
    reset_engine()
    clear_registry()
    yield
    REGISTRY.reset_for_test()


def _declare(model):
    try:

        class ArticleRead(ModelReader[model]):
            id: int
            title: str

    except TypeError as error:
        pytest.fail(f"the declared reader class was refused: {error}")
    return ArticleRead


@pytest.mark.asyncio
async def test_a_declared_reader_is_the_reader_the_builder_makes(db_url):
    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = Field(max_length=80)
        body: str

    ArticleRead = _declare(Article)
    built = make_reader("ArticleRead", Article, ("id", "title"))

    assert issubclass(ArticleRead, ModelReader)
    assert ArticleRead.dto_model is Article and ArticleRead.dto_columns == ("id", "title")
    assert ArticleRead.__name__ == "ArticleRead"
    assert type(ArticleRead) is type(built)
    assert ArticleRead.__ferro_reader_columns__ == built.__ferro_reader_columns__
    assert {n: repr(f) for n, f in ArticleRead.model_fields.items()} == {
        n: repr(f) for n, f in built.model_fields.items()
    }
    assert ArticleRead.model_json_schema() == built.model_json_schema()

    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    async with ferro.engines.session():
        await Article(title="Hello", body="x").save()
        [row] = await ArticleRead.where(lambda article: article.body == "x").all()
        [twin] = await built.where(lambda article: article.body == "x").all()
    assert type(row) is ArticleRead
    assert row.model_dump() == twin.model_dump() == {"id": 1, "title": "Hello"}


def test_a_field_declared_differently_is_refused_with_the_line_to_write():
    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str

    with pytest.raises(TypeError, match="write `id: int`"):

        class ArticleRead(ModelReader[Article]):
            id: int | None
            title: str


def test_a_declared_reader_is_a_real_type_to_ty():
    fixture = Path(__file__).parent / "static_fixtures" / "good_declared_readers.py"
    result = subprocess.run(
        ["uv", "run", "--no-sync", "ty", "check", "--output-format", "concise", str(fixture)],
        capture_output=True,
        text=True,
        cwd=Path(__file__).parent.parent,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
