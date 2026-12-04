"""A read DTO nests a forward relation as the target model's read DTO.

```python
class ArticleRead(BaseModel):
    model_config = config(Article, kind="read")
    __ferro_dto__ = (Article, "ArticleRead")

    id: int
    title: str
    author: Annotated["AuthorRead", nested(Article, "author")]
```

Every test runs `ferro dto sync` in-process inside a throwaway project under
`tmp_path`, with the two models in one module or in two, then imports the
file it wrote, as a developer's application would.
"""

from __future__ import annotations

import importlib
import sys
import textwrap
from pathlib import Path

import pytest

import ferro
from ferro.exceptions import InstanceNotLoaded
from tests.test_cli_dto_sync import sync
from tests.conftest import write_source

pytestmark = pytest.mark.usefixtures("isolated_imports", "clean_registry")

ONE_MODULE = """
from ferro import Field, Forward, Model, Read, Relation


class Author(Model):
    __ferro_dtos__ = {"AuthorRead": Read(lambda author: (author.id, author.name))}

    id: int | None = Field(default=None, primary_key=True)
    name: str
    email: str = ""


class Article(Model):
    __ferro_dtos__ = {
        "ArticleRead": Read(
            lambda article: (article.id, article.title),
            nested={"author": "AuthorRead", "editor": "AuthorRead"},
        ),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str
    author_id: int = Field(foreign_key=Author)
    editor_id: int | None = Field(default=None, foreign_key=Author)

    author: Relation[Author] = Forward("author_id")
    editor: Relation[Author | None] = Forward("editor_id")
"""

AUTHORS = """
from __future__ import annotations

from typing import TYPE_CHECKING

from ferro import Field, Forward, Model, Read, Relation

if TYPE_CHECKING:
    from articles import Article


class Author(Model):
    __ferro_dtos__ = {
        "AuthorRead": Read(
            lambda author: (author.id, author.name),
            nested={"featured": "ArticleBrief"},
        ),
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str
    featured_id: int | None = Field(default=None, foreign_key="Article")

    featured: Relation[Article | None] = Forward("featured_id")
"""

ARTICLES = """
from ferro import Field, Forward, Model, Read, Relation

from authors import Author


class Article(Model):
    __ferro_dtos__ = {
        "ArticleRead": Read(
            lambda article: (article.id, article.title),
            nested={"author": "AuthorRead"},
        ),
        "ArticleBrief": Read(lambda article: (article.id, article.title)),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str
    author_id: int = Field(foreign_key=Author)

    author: Relation[Author] = Forward("author_id")
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FERRO_CONFIG", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


def write_project(project: Path, **modules: str) -> None:
    listed = ", ".join(f'"{name}"' for name in modules)
    (project / "ferro.toml").write_text(f'models = [{listed}]\ndialects = ["sqlite"]\n')
    for name, body in modules.items():
        write_source(project / f"{name}.py", textwrap.dedent(body))


def synced(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = sync(capsys)
    assert code == 0, err


async def seed(db_url: str, Author: type, Article: type) -> int:
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        author = await Author.create(name="Ada")
        article = await Article.create(title="On sorting", author_id=author.id)
    return article.id


# -- happy paths -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_nested_read_dto_holds_the_included_authors_listed_columns(
    project: Path, capsys: pytest.CaptureFixture[str], db_url
):
    write_project(project, articles=ONE_MODULE)
    synced(capsys)
    models = sys.modules["articles"]
    ArticleRead = importlib.import_module("articles_dtos").ArticleRead
    AuthorRead = sys.modules["articles_dtos"].AuthorRead
    article_id = await seed(db_url, models.Author, models.Article)

    async with ferro.engines.session():
        article = await (
            models.Article.select()
            .include(lambda article: article.author)
            .where(lambda article: article.id == article_id)
            .first()
        )
    read = ArticleRead.model_validate(article)

    assert isinstance(read.author, AuthorRead)
    assert read.author.model_dump() == {"id": article.author_id, "name": "Ada"}
    assert list(read.model_dump()) == ["id", "title", "author", "editor"]


def test_the_nested_fields_follow_the_listed_columns_typed_as_the_targets_dto(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_project(project, articles=ONE_MODULE)
    synced(capsys)
    text = (project / "articles_dtos.py").read_text()
    dtos = importlib.import_module("articles_dtos")
    dtos.ArticleRead.model_rebuild()

    assert (
        '    title: Annotated[str, read_column(Article, "title")]\n'
        '    author: Annotated["AuthorRead", nested(Article, "author")]\n'
        '    editor: Annotated["AuthorRead | None", nested(Article, "editor")]\n'
    ) in text
    fields = dtos.ArticleRead.model_fields
    assert fields["author"].annotation is dtos.AuthorRead
    assert fields["editor"].annotation == dtos.AuthorRead | None


@pytest.mark.asyncio
async def test_with_the_models_in_two_modules_the_article_file_imports_the_authors(
    project: Path, capsys: pytest.CaptureFixture[str], db_url
):
    write_project(project, authors=AUTHORS, articles=ARTICLES)
    synced(capsys)
    text = (project / "articles_dtos.py").read_text()
    articles_dtos = importlib.import_module("articles_dtos")
    authors_dtos = importlib.import_module("authors_dtos")
    Author, Article = sys.modules["authors"].Author, sys.modules["articles"].Article
    article_id = await seed(db_url, Author, Article)

    async with ferro.engines.session():
        article = await (
            Article.select()
            .include(lambda article: article.author)
            .where(lambda article: article.id == article_id)
            .first()
        )
    read = articles_dtos.ArticleRead.model_validate(article)

    assert "from authors_dtos import AuthorRead\n" in text
    assert isinstance(read.author, authors_dtos.AuthorRead)
    assert read.author.name == "Ada"


# -- edge cases --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_nullable_relation_whose_key_is_null_holds_none(
    project: Path, capsys: pytest.CaptureFixture[str], db_url
):
    write_project(project, articles=ONE_MODULE)
    synced(capsys)
    models = sys.modules["articles"]
    ArticleRead = importlib.import_module("articles_dtos").ArticleRead
    article_id = await seed(db_url, models.Author, models.Article)

    async with ferro.engines.session():
        article = await (
            models.Article.select()
            .include(lambda article: article.author)
            .include(lambda article: article.editor)
            .where(lambda article: article.id == article_id)
            .first()
        )
    read = ArticleRead.model_validate(article)

    assert read.editor is None


@pytest.mark.parametrize("first", ["articles_dtos", "authors_dtos"])
def test_two_modules_whose_read_dtos_nest_each_other_both_import(
    project: Path, capsys: pytest.CaptureFixture[str], first: str
):
    write_project(project, authors=AUTHORS, articles=ARTICLES)
    synced(capsys)

    importlib.import_module(first)
    articles_dtos = importlib.import_module("articles_dtos")
    authors_dtos = importlib.import_module("authors_dtos")
    read = articles_dtos.ArticleRead.model_validate(
        {
            "id": 1,
            "title": "On sorting",
            "author": {
                "id": 2,
                "name": "Ada",
                "featured": {"id": 1, "title": "On sorting"},
            },
        }
    )

    assert (
        "from articles_dtos import ArticleBrief\n"
        in (project / "authors_dtos.py").read_text()
    )
    assert isinstance(read.author, authors_dtos.AuthorRead)
    assert isinstance(read.author.featured, articles_dtos.ArticleBrief)


@pytest.mark.parametrize(
    "imports",
    [
        "import authors_dtos",
        "import articles_dtos",
        "import authors_dtos, articles_dtos",
        "import articles_dtos, authors_dtos",
    ],
)
def test_each_file_of_two_nesting_modules_imports_first_in_a_fresh_interpreter(
    project: Path, capsys: pytest.CaptureFixture[str], imports: str
):
    import subprocess

    write_project(project, authors=AUTHORS, articles=ARTICLES)
    synced(capsys)

    imported = subprocess.run(
        [sys.executable, "-c", imports],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )

    assert imported.returncode == 0, imported.stderr


def test_a_file_whose_nested_targets_module_is_gone_is_refused_as_stale(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    import subprocess

    write_project(project, authors=AUTHORS, articles=ARTICLES)
    synced(capsys)
    (project / "articles.py").unlink()

    imported = subprocess.run(
        [sys.executable, "-c", "import authors_dtos"],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )

    assert imported.returncode == 1
    assert "authors_dtos is stale" in imported.stderr
    assert "articles, which no longer imports" in imported.stderr
    assert "ferro dto sync" in imported.stderr


def test_a_file_whose_own_models_module_is_gone_names_deleting_it(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    import subprocess

    write_project(project, authors=AUTHORS, articles=ARTICLES)
    synced(capsys)
    (project / "articles.py").unlink()

    imported = subprocess.run(
        [sys.executable, "-c", "import articles_dtos"],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )

    assert imported.returncode == 1
    assert "articles_dtos" in imported.stderr
    assert "delete articles_dtos.py and stop importing it" in imported.stderr
    assert "ferro dto sync" not in imported.stderr


def _next_process(project: Path, **modules: str) -> None:
    """Rewrite models modules after a sync, as the next process would read them."""
    from ferro import clear_registry
    from ferro.registry import REGISTRY

    for name in ("authors", "articles", "authors_dtos", "articles_dtos"):
        sys.modules.pop(name, None)
    clear_registry()
    REGISTRY.reset_for_test()
    for name, body in modules.items():
        write_source(project / f"{name}.py", textwrap.dedent(body))


def test_check_calls_a_file_that_nests_another_module_stale_after_its_model_changed(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_cli_dto_check import check

    write_project(project, authors=AUTHORS, articles=ARTICLES)
    synced(capsys)
    _next_process(
        project,
        authors=AUTHORS.replace("(author.id, author.name)", "(author.name, author.id)"),
    )

    code, out = check(capsys)

    assert code == 3, out
    assert "authors_dtos.py is stale" in out
    assert "edited by hand" not in out


def test_check_calls_a_hand_edit_of_a_file_that_nests_another_module_an_edit(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_cli_dto_check import check

    write_project(project, authors=AUTHORS, articles=ARTICLES)
    synced(capsys)
    path = project / "authors_dtos.py"
    path.write_text(path.read_text().replace("class AuthorRead", "class AuthorReed"))
    _next_process(project)

    code, out = check(capsys)

    assert code == 3, out
    assert "authors_dtos.py was edited by hand" in out


def test_a_missing_module_a_models_module_imports_is_its_own_error(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    import subprocess

    write_project(project, authors=AUTHORS, articles=ARTICLES)
    synced(capsys)
    write_source(project / "articles.py", "import art\n" + textwrap.dedent(ARTICLES))

    imported = subprocess.run(
        [sys.executable, "-c", "import authors_dtos"],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )

    assert imported.returncode == 1
    assert "ModuleNotFoundError: No module named 'art'" in imported.stderr
    assert "is stale" not in imported.stderr


# -- error paths -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_article_fetched_without_the_include_is_refused(
    project: Path, capsys: pytest.CaptureFixture[str], db_url
):
    write_project(project, articles=ONE_MODULE)
    synced(capsys)
    models = sys.modules["articles"]
    ArticleRead = importlib.import_module("articles_dtos").ArticleRead
    article_id = await seed(db_url, models.Author, models.Article)

    async with ferro.engines.session():
        article = await models.Article.get(article_id)

    with pytest.raises(InstanceNotLoaded, match="include"):
        ArticleRead.model_validate(article)


def test_sync_refuses_a_nested_target_that_is_a_write_dto(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_project(
        project,
        articles=ONE_MODULE.replace(
            '"AuthorRead": Read(lambda author: (author.id, author.name))',
            '"AuthorRead": Write(lambda author: (author.name,))',
        ).replace("Model, Read,", "Model, Read, Write,"),
    )

    code, out, err = sync(capsys)

    assert code != 0
    assert "AuthorRead" in err and "write DTO" in err, err
    assert not (project / "articles_dtos.py").exists()
