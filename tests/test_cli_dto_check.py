"""A stale generated file is refused at import, and `ferro dto check` reports it.

```text
$ ferro dto check
articles_dtos.py is stale: the DTOs declared in articles changed since it was written
```

`ferro dto sync` writes `require_current("articles", "<fingerprint>")` after each
file's imports.
The fingerprint covers what the file holds (each DTO's name and kind, its
columns in order, their types, its nested targets and the validators it
carries), so a change to anything else on the model, a constraint or a
default, needs no new file.

Every test runs the commands in-process (`ferro.cli.main([...])`) inside a
throwaway project under `tmp_path` whose `ferro.toml` names `articles`. An
old file is imported in a fresh interpreter, as an application that starts
after the model changed would import it.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.test_cli_dto_sync import rewrite_articles, sync
from tests.conftest import write_source

pytestmark = pytest.mark.usefixtures("isolated_imports", "clean_registry")

ARTICLES = """
from pydantic import field_validator

from ferro import Field, Forward, Model, Read, Relation, Write


class Author(Model):
    __ferro_dtos__ = {
        "AuthorRead": Read(lambda author: (author.id, author.name)),
        "AuthorBrief": Read(lambda author: (author.id,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    name: str


class Article(Model):
    __ferro_dtos__ = {
        "ArticleWrite": Write(lambda article: (article.title, article.slug)),
        "ArticleRead": Read(
            lambda article: (article.id, article.title),
            nested={"author": "AuthorRead"},
        ),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=120)
    slug: str = "draft"
    views: int = 0
    author_id: int = Field(foreign_key=Author)

    author: Relation[Author] = Forward("author_id")
"""

TITLE_VALIDATOR = """
    @field_validator("title")
    @classmethod
    def title_is_not_shouted(cls, title: str) -> str:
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


def write_articles(project: Path, body: str = ARTICLES) -> None:
    write_source(project / "articles.py", textwrap.dedent(body))


def synced(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_articles(project)
    code, _, err = sync(capsys)
    assert code == 0, err


def check(capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    from ferro.cli import main

    capsys.readouterr()
    code = main(["dto", "check"])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def fresh_import(
    project: Path, code: str = "import articles_dtos"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )


def snapshot(project: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in project.iterdir()
        if path.is_file()
    }


# -- happy paths -------------------------------------------------------------------


def test_check_passes_right_after_sync_and_touches_nothing(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    synced(project, capsys)
    before = snapshot(project)

    code, out = check(capsys)

    assert code == 0, out
    assert snapshot(project) == before
    assert "articles_dtos" not in sys.modules


def test_the_file_just_written_imports_in_a_fresh_interpreter(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    synced(project, capsys)

    imported = fresh_import(project)

    assert imported.returncode == 0, imported.stderr


# -- edge cases --------------------------------------------------------------------


def test_a_changed_constraint_default_or_field_validator_needs_no_new_file(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    synced(project, capsys)
    rewrite_articles(
        project,
        ARTICLES.replace("max_length=120", "max_length=5")
        .replace('slug: str = "draft"', 'slug: str = "post"')
        .replace("    author: Relation", TITLE_VALIDATOR + "\n    author: Relation"),
    )

    imported = fresh_import(
        project,
        """
        from pydantic import ValidationError
        from articles_dtos import ArticleWrite

        assert ArticleWrite(title="short").slug == "post"
        try:
            ArticleWrite(title="longer")
        except ValidationError as refused:
            assert "at most 5 characters" in str(refused)
        else:
            raise AssertionError("the new max_length is not enforced")
        """,
    )

    assert imported.returncode == 0, imported.stderr
    assert check(capsys)[0] == 0


# -- error paths -------------------------------------------------------------------

RELATION = (
    "    author_id: int = Field(foreign_key=Author)\n\n    author: Relation[Author]"
)
NULLABLE_RELATION = (
    "    author_id: int | None = Field(default=None, foreign_key=Author)\n\n"
    "    author: Relation[Author | None]"
)
DTOS = """\
        "ArticleWrite": Write(lambda article: (article.title, article.slug)),
        "ArticleRead": Read(
            lambda article: (article.id, article.title),
            nested={"author": "AuthorRead"},
        ),
"""
READ_FIRST = """\
        "ArticleRead": Read(
            lambda article: (article.id, article.title),
            nested={"author": "AuthorRead"},
        ),
        "ArticleWrite": Write(lambda article: (article.title, article.slug)),
"""
BRIEF_ON_AUTHOR = '        "AuthorBrief": Read(lambda author: (author.id,)),\n'
BRIEF_ON_ARTICLE = '        "AuthorBrief": Read(lambda article: (article.id,)),\n'


@pytest.mark.parametrize(
    "edits",
    [
        [
            (
                "(article.title, article.slug)",
                "(article.title, article.slug, article.views)",
            )
        ],
        [("(article.title, article.slug)", "(article.slug, article.title)")],
        [('slug: str = "draft"', 'slug: str | None = "draft"')],
        [('"ArticleWrite": Write(', '"ArticleWrite": Update(')],
        [('nested={"author": "AuthorRead"}', 'nested={"author": "AuthorBrief"}')],
        [(RELATION, NULLABLE_RELATION)],
        [('slug: str = "draft"', "slug: str")],
        [(DTOS, READ_FIRST)],
        [(BRIEF_ON_AUTHOR, ""), (DTOS, DTOS + BRIEF_ON_ARTICLE)],
        [
            ("(article.title, article.slug)", "(article.title,)"),
            ('    slug: str = "draft"\n', ""),
        ],
        [
            ("article.title", "article.headline"),
            ("    title: str", "    headline: str"),
        ],
        [
            ('            nested={"author": "AuthorRead"},\n', ""),
            ('    author: Relation[Author] = Forward("author_id")\n', ""),
        ],
        [("class Article(Model):", "class Story(Model):")],
    ],
    ids=[
        "column-added",
        "columns-reordered",
        "type-changed",
        "kind-changed",
        "nested-target-changed",
        "relation-made-nullable",
        "default-removed",
        "dtos-reordered",
        "dto-moved-to-another-model",
        "column-removed",
        "column-renamed",
        "relation-removed",
        "model-renamed",
    ],
)
def test_a_file_the_model_moved_past_is_refused_at_import_and_reported_stale(
    project: Path, capsys: pytest.CaptureFixture[str], edits: list[tuple[str, str]]
):
    synced(project, capsys)
    changed = ARTICLES.replace(
        "import Field, Forward, Model, Read, Relation, Write",
        "import Field, Forward, Model, Read, Relation, Update, Write",
    )
    for old, new in edits:
        assert old in changed
        changed = changed.replace(old, new)
    rewrite_articles(project, changed)

    imported = fresh_import(project)
    code, out = check(capsys)

    assert imported.returncode == 1
    assert "ImportError" in imported.stderr
    assert "articles_dtos.py is stale" in imported.stderr
    assert "(on " in imported.stderr and "Author" in imported.stderr
    assert "ferro dto sync" in imported.stderr
    assert code == 3
    assert "articles_dtos.py is stale" in out and "ferro dto sync" in out
    assert "edited by hand" not in out


def test_importing_the_file_of_a_module_that_declares_no_dto_is_refused(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    synced(project, capsys)
    write_articles(project, ARTICLES.replace("__ferro_dtos__", "_was_dtos"))

    imported = fresh_import(project)

    assert imported.returncode == 1
    assert "ImportError" in imported.stderr
    assert "articles_dtos.py was written from the DTOs declared in articles" in (
        imported.stderr
    )
    assert "declares none any more" in imported.stderr
    assert "run `ferro dto sync`, which removes" in imported.stderr


def test_check_reports_a_missing_file(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    synced(project, capsys)
    (project / "articles_dtos.py").unlink()
    before = snapshot(project)

    code, out = check(capsys)

    assert code == 3
    assert "articles_dtos.py" in out and "missing" in out
    assert snapshot(project) == before


def test_check_reports_a_file_the_model_moved_past(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    synced(project, capsys)
    rewrite_articles(
        project, ARTICLES.replace("article.slug)", "article.slug, article.views)")
    )
    before = snapshot(project)

    code, out = check(capsys)

    assert code == 3
    assert "articles_dtos.py" in out and "stale" in out
    assert "ferro dto sync" in out
    assert snapshot(project) == before


def test_check_reports_a_file_edited_by_one_byte(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    synced(project, capsys)
    path = project / "articles_dtos.py"
    path.write_text(
        path.read_text().replace("class ArticleWrite", "class ArticleWritf")
    )
    before = snapshot(project)

    code, out = check(capsys)

    assert code == 3
    assert "articles_dtos.py" in out and "edited" in out
    assert snapshot(project) == before


@pytest.mark.parametrize(
    "line",
    ['require_current("articles")', "require_current()", 'require_current("articles",'],
    ids=["one-argument", "no-argument", "unclosed"],
)
def test_check_reports_a_hand_edited_check_line_as_edited(
    project: Path, capsys: pytest.CaptureFixture[str], line: str
):
    import re

    synced(project, capsys)
    path = project / "articles_dtos.py"
    path.write_text(
        re.sub(r"^require_current\(.*\)$", line, path.read_text(), flags=re.MULTILINE)
    )

    code, out = check(capsys)

    assert code == 3, out
    assert "articles_dtos.py was edited by hand" in out
    assert "Traceback" not in out


def test_check_reports_a_file_whose_module_declares_no_dto(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    synced(project, capsys)
    rewrite_articles(project, ARTICLES.replace("__ferro_dtos__", "_was_dtos"))
    before = snapshot(project)

    code, out = check(capsys)

    assert code == 3
    assert "articles_dtos.py" in out and "declares no DTO" in out
    assert snapshot(project) == before


def test_check_reports_a_refused_declaration_as_sync_does(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_articles(project, ARTICLES.replace("article.slug)", "article.slugg)"))

    code, out = check(capsys)

    assert code == 1
    assert "article.slugg" in out
    assert "Traceback" not in out


@pytest.mark.parametrize(
    "targets", [(), ("authors",), ("app.authors", "app.tags", "app.users")]
)
def test_the_staleness_check_line_reads_back_what_it_writes(targets):
    from ferro._dto_source import read_check_call, write_check_call

    line = write_check_call("app.articles", "0123456789abcdef", targets)

    assert read_check_call(f"# header\n\n{line}\n\nclass A: ...\n") == (
        "app.articles",
        "0123456789abcdef",
        targets,
    )
    assert read_check_call("class A: ...\n") is None
