"""`ferro dto sync`: a module's write DTOs written as source beside it.

```text
$ ferro dto sync
Wrote articles_dtos.py
```

Every test runs the command in-process (`ferro.cli.main([...])`) inside a
throwaway project under `tmp_path` whose `ferro.toml` names `articles`, then
imports the file it wrote, as a developer's application would.
"""

from __future__ import annotations

import datetime as dt
import importlib
import sys
import textwrap
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from ferro import Write
from ferro.dto import DtoRefusal
from tests.conftest import imports_isolated_under, write_source

pytestmark = pytest.mark.usefixtures("isolated_imports", "clean_registry")

FIXTURE_PROJECT = Path(__file__).parent / "static_fixtures" / "dto_project"

ARTICLES = """
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, SecretStr
from pydantic import field_validator, model_validator

from ferro import Field, Model, Write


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
    }
    model_config = ConfigDict(str_strip_whitespace=True)

    id: int | None = Field(default=None, primary_key=True)
    slug: Annotated[str, AfterValidator(lambda slug: slug.lower())] = "draft"
    title: str = Field(unique=True, max_length=120)
    tags: list[str] = Field(default_factory=list)
    token: SecretStr
    featured: bool = False

    @field_validator("slug")
    @classmethod
    def slug_is_not_reserved(cls, slug: str) -> str:
        if slug == "admin":
            raise ValueError("the slug admin is reserved")
        return slug

    @model_validator(mode="after")
    def slug_differs_from_title(self) -> "Article":
        if self.slug == self.title:
            raise ValueError("the slug repeats the title")
        return self
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FERRO_CONFIG", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.chdir(root)
    (root / "ferro.toml").write_text('models = ["articles"]\ndialects = ["sqlite"]\n')
    return root


def sync(capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    from ferro.cli import main

    capsys.readouterr()
    code = main(["dto", "sync"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def write_articles(project: Path, body: str = ARTICLES) -> None:
    write_source(project / "articles.py", textwrap.dedent(body))


def rewrite_articles(project: Path, body: str) -> None:
    """Change the models module after a sync, as the next process would read it."""
    from ferro import clear_registry
    from ferro.registry import REGISTRY

    for module in ("articles", "articles_dtos"):
        sys.modules.pop(module, None)
    clear_registry()
    REGISTRY.reset_for_test()
    write_articles(project, body)


def article_write(project: Path, capsys: pytest.CaptureFixture[str]) -> type:
    write_articles(project)
    code, _, err = sync(capsys)
    assert code == 0, err
    return importlib.import_module("articles_dtos").ArticleWrite


# -- happy paths -------------------------------------------------------------------


def test_sync_writes_the_dtos_module_beside_the_models_module(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_articles(project)

    code, out, err = sync(capsys)

    assert code == 0, err
    assert (project / "articles_dtos.py").is_file()
    assert "articles_dtos.py" in out


def test_the_written_class_lists_the_lambdas_fields_with_the_models_defaults(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleWrite = article_write(project, capsys)

    write = ArticleWrite(title="On sorting", token=SecretStr("t"))

    assert list(ArticleWrite.model_fields) == ["title", "token", "tags", "slug"]
    assert ArticleWrite.model_fields["title"].is_required()
    assert ArticleWrite.model_fields["token"].is_required()
    assert write.tags == [] and write.slug == "draft"
    assert ArticleWrite(title="b", token="t").tags is not write.tags


def test_the_written_class_checks_the_type_and_runs_no_validator_of_the_model_class(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleWrite = article_write(project, capsys)
    body = {"title": "On sorting", "token": "t"}

    with pytest.raises(ValidationError) as refused:
        ArticleWrite(**{**body, "title": "x" * 121})
    assert refused.value.errors()[0]["loc"] == ("title",)
    assert "at most 120 characters" in str(refused.value)
    # The validator written in the slug's type is part of the type; the
    # model's @field_validator and @model_validator run on the model alone.
    assert ArticleWrite(**body, slug="On-Sorting").slug == "on-sorting"
    assert ArticleWrite(**body, slug="admin").slug == "admin"
    assert ArticleWrite(**{**body, "title": "SHOUTED"}).title == "SHOUTED"
    assert ArticleWrite(title="same", token="t", slug="same").slug == "same"


def test_the_model_runs_its_class_validators_and_the_types_on_the_written_body(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleWrite = article_write(project, capsys)
    Article = sys.modules["articles"].Article

    article = Article(
        **ArticleWrite(title="On sorting", token="t", slug="On-Sorting").model_dump()
    )

    assert article.slug == "on-sorting"
    for field, value, message in (
        ("slug", "admin", "the slug admin is reserved"),
        ("title", "SHOUTED", "a title is not written in capitals"),
        ("slug", "same", "the slug repeats the title"),
    ):
        body = {"title": "same" if value == "same" else "On sorting", "token": "t"}
        with pytest.raises(ValidationError, match=message):
            Article(**ArticleWrite(**{**body, field: value}).model_dump())


def test_a_secret_column_is_a_secret_field(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleWrite = article_write(project, capsys)

    write = ArticleWrite(title="On sorting", token="sk_live")

    assert isinstance(write.token, SecretStr)
    assert write.token.get_secret_value() == "sk_live"


# -- edge cases --------------------------------------------------------------------


def test_a_second_sync_leaves_the_file_byte_for_byte_the_same(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_articles(project)
    assert sync(capsys)[0] == 0
    first = (project / "articles_dtos.py").read_bytes()

    assert sync(capsys)[0] == 0

    assert (project / "articles_dtos.py").read_bytes() == first


def test_the_file_is_marked_as_written_by_sync_and_left_alone_by_tools(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleWrite = article_write(project, capsys)
    text = (project / "articles_dtos.py").read_text()

    lines = text.splitlines()
    assert lines[0].startswith("# Written by `ferro dto sync`")
    assert "Do not edit" in text.split("# fmt: off")[0]
    assert "\n# fmt: off\n# ruff: noqa\n" in text
    assert "\nimport articles\n" not in text
    assert ArticleWrite.__ferro_dto__ == (
        sys.modules["articles"].Article,
        "ArticleWrite",
    )


def test_the_users_own_settings_are_copied_and_the_models_four_are_not(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleWrite = article_write(project, capsys)

    assert ArticleWrite(title="  x ", token="t").title == "x"
    config = ArticleWrite.model_config
    assert config["extra"] == "forbid"
    assert config["str_strip_whitespace"] is True
    for key in (
        "from_attributes",
        "use_attribute_docstrings",
        "arbitrary_types_allowed",
    ):
        assert key not in config


def test_the_json_schema_carries_the_constraint_and_no_ferro_option(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleWrite = article_write(project, capsys)

    title = ArticleWrite.model_json_schema()["properties"]["title"]

    assert title == {"maxLength": 120, "title": "Title", "type": "string"}


def test_a_models_package_gets_its_dtos_module_beside_the_package(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    (project / "ferro.toml").write_text('models = ["models"]\ndialects = ["sqlite"]\n')
    (project / "models").mkdir()
    write_source(project / "models" / "__init__.py", textwrap.dedent(ARTICLES))

    code, out, err = sync(capsys)

    assert code == 0, err
    assert (project / "models_dtos.py").is_file()
    assert "models_dtos.py" in out
    ArticleWrite = importlib.import_module("models_dtos").ArticleWrite
    assert ArticleWrite(title="On sorting", token="t").slug == "draft"


def test_sync_removes_the_file_of_a_module_that_declares_no_dto_any_more(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_articles(project)
    assert sync(capsys)[0] == 0
    rewrite_articles(project, ARTICLES.replace("__ferro_dtos__", "_was_dtos"))

    code, out, err = sync(capsys)

    assert code == 0, err
    assert not (project / "articles_dtos.py").exists()
    assert "Removed articles_dtos.py" in out


def test_sync_and_check_leave_a_hand_written_dtos_module_alone(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from ferro.cli import main

    (project / "ferro.toml").write_text(
        'models = ["articles", "notes"]\ndialects = ["sqlite"]\n'
    )
    write_articles(project)
    write_source(
        project / "notes.py",
        textwrap.dedent(
            """
            from ferro import Field, Model


            class Note(Model):
                id: int | None = Field(default=None, primary_key=True)
                body: str
            """
        ),
    )
    hand_written = (
        "from pydantic import BaseModel\n\n\nclass NoteIn(BaseModel):\n    body: str\n"
    )
    write_source(project / "notes_dtos.py", hand_written)

    code, out, err = sync(capsys)

    assert code == 0, err
    assert (project / "notes_dtos.py").read_text() == hand_written
    assert "notes_dtos.py" not in out
    assert main(["dto", "check"]) == 0


# -- error paths -------------------------------------------------------------------


APP_MODELS = """
from ferro import Field, Model, Update


class Article(Model):
    __ferro_dtos__ = {{"ArticleUpdate": Update(lambda article: ({columns}))}}

    id: int | None = Field(default=None, primary_key=True)
    title: str = ""
    views: int = 0
"""

APP_ROUTES = """
from app.models_dtos import ArticleUpdate

UPDATE_FIELDS = list(ArticleUpdate.model_fields)
"""


def _app_project(project: Path, columns: str) -> None:
    """A package whose __init__ imports routes, which import the generated file."""
    from ferro import clear_registry
    from ferro.registry import REGISTRY

    for module in [name for name in sys.modules if name.split(".")[0] == "app"]:
        del sys.modules[module]
    clear_registry()
    REGISTRY.reset_for_test()
    (project / "ferro.toml").write_text(
        'models = ["app.models"]\ndialects = ["sqlite"]\n'
    )
    app = project / "app"
    app.mkdir(exist_ok=True)
    write_source(app / "__init__.py", "from app import routes\n")
    write_source(app / "routes.py", APP_ROUTES)
    write_source(app / "models.py", APP_MODELS.format(columns=columns))


def test_sync_and_check_run_when_the_models_package_imports_the_generated_file(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_cli_dto_check import check

    generated = project / "app" / "models_dtos.py"
    _app_project(project, "article.title,")

    first = sync(capsys)
    _app_project(project, "article.title, article.views")
    stale = check(capsys)
    _app_project(project, "article.title, article.views")
    again = sync(capsys)
    _app_project(project, "article.title, article.views")
    current = check(capsys)

    assert first[0] == 0, first[2]
    assert stale[0] == 3, stale[1]
    assert "app/models_dtos.py is stale" in stale[1]
    assert again[0] == 0, again[2]
    assert "views: int | None" in generated.read_text()
    assert current[0] == 0, current[1]
    assert sys.modules["app.routes"].UPDATE_FIELDS == ["title", "views"]
    for output in (first[1] + first[2], stale[1], again[1] + again[2]):
        assert "Traceback" not in output


APP_AUTHORS = """
from __future__ import annotations

from typing import TYPE_CHECKING

from ferro import Field, Forward, Model, Read, Relation

if TYPE_CHECKING:
    from app.articles import Article


class Author(Model):
    {declared} = {{
        "AuthorRead": Read(
            lambda author: (author.id, author.name),
            nested={{"featured": "ArticleBrief"}},
        ),
    }}

    id: int | None = Field(default=None, primary_key=True)
    name: str
    featured_id: int | None = Field(default=None, foreign_key="Article")

    featured: Relation[Article | None] = Forward("featured_id")
"""

APP_ARTICLES = """
from ferro import Field, Forward, Model, Read, Relation

from app.authors import Author


class Article(Model):
    __ferro_dtos__ = {
        "ArticleBrief": Read(lambda article: (article.id, article.title)),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str
    author_id: int = Field(foreign_key=Author)

    author: Relation[Author] = Forward("author_id")
"""


def _nesting_app(project: Path, declared: str = "__ferro_dtos__") -> None:
    """Two models modules whose DTOs nest across them; the package imports one file."""
    from ferro import clear_registry
    from ferro.registry import REGISTRY

    for module in [name for name in sys.modules if name.split(".")[0] == "app"]:
        del sys.modules[module]
    clear_registry()
    REGISTRY.reset_for_test()
    (project / "ferro.toml").write_text(
        'models = ["app.authors", "app.articles"]\ndialects = ["sqlite"]\n'
    )
    app = project / "app"
    app.mkdir(exist_ok=True)
    write_source(app / "__init__.py", "from app import routes\n")
    write_source(app / "routes.py", "from app.authors_dtos import AuthorRead\n")
    write_source(app / "authors.py", APP_AUTHORS.format(declared=declared))
    write_source(app / "articles.py", APP_ARTICLES)


def test_sync_and_check_run_when_the_package_imports_a_file_that_nests_another_module(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_cli_dto_check import check

    _nesting_app(project)
    first = sync(capsys)
    _nesting_app(project)
    again = sync(capsys)
    _nesting_app(project)
    checked = check(capsys)

    assert first[0] == 0, first[2]
    assert again[0] == 0, again[2]
    assert checked[0] == 0, checked[1]
    assert (project / "app" / "authors_dtos.py").is_file()
    assert (project / "app" / "articles_dtos.py").is_file()


def test_sync_refuses_an_app_that_imports_the_file_of_a_module_with_no_dto(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    _nesting_app(project)
    assert sync(capsys)[0] == 0
    _nesting_app(project, declared="_was_dtos")
    write_source(
        project / "app" / "articles.py",
        APP_ARTICLES.replace("__ferro_dtos__", "_was_dtos"),
    )

    code, out, err = sync(capsys)

    assert code == 1, out
    assert "stop importing app.authors_dtos" in err
    assert "Traceback" not in out + err


def test_another_command_still_refuses_the_stale_generated_file(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from ferro.cli import main

    _app_project(project, "article.title,")
    assert sync(capsys)[0] == 0
    _app_project(project, "article.title, article.views")

    with pytest.raises(ImportError, match="run `ferro dto sync`"):
        main(["migrate", "check"])


def test_sync_and_check_refuse_a_hand_written_file_where_sync_would_write(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_cli_dto_check import check

    write_articles(project)
    hand_written = "class MyHandWritten:\n    pass\n"
    write_source(project / "articles_dtos.py", hand_written)

    code, out, err = sync(capsys)
    checked, said = check(capsys)

    assert code == 1
    assert "articles_dtos.py" in err
    assert "not written by `ferro dto sync`" in err
    assert "move or rename it" in err
    assert "Traceback" not in out + err
    assert (project / "articles_dtos.py").read_text() == hand_written
    assert checked == 1
    assert "not written by `ferro dto sync`" in said
    assert "stale" not in said and "edited" not in said


def test_a_field_the_class_does_not_list_is_refused_by_name(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleWrite = article_write(project, capsys)

    with pytest.raises(ValidationError) as refused:
        ArticleWrite(title="On sorting", token="t", featured=True)

    assert refused.value.errors()[0]["loc"] == ("featured",)
    assert refused.value.errors()[0]["type"] == "extra_forbidden"


TWO_MODELS = """
from ferro import Field, Model, Write


class Article(Model):
    __ferro_dtos__ = {{"{first}": Write(lambda article: (article.title,))}}

    id: int | None = Field(default=None, primary_key=True)
    title: str


class Draft(Model):
    __ferro_dtos__ = {{"{second}": Write(lambda draft: (draft.title,))}}

    id: int | None = Field(default=None, primary_key=True)
    title: str
"""


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (
            TWO_MODELS.format(first="TitleWrite", second="TitleWrite"),
            ["'TitleWrite'", "Article", "Draft"],
        ),
        (
            TWO_MODELS.format(first="ArticleWrite", second="Article"),
            ["'Article'", "Article", "Draft", "rename"],
        ),
        (
            TWO_MODELS.format(first="ArticleWrite", second="DraftWrite").replace(
                "draft.title,", "draft.titel,"
            ),
            ["draft.titel", "Did you mean draft.title?"],
        ),
    ],
    ids=["name-used-twice", "name-of-a-model", "resolver-refusal"],
)
def test_sync_refuses_naming_the_fix_and_writes_nothing(
    project: Path, capsys: pytest.CaptureFixture[str], body: str, said: list[str]
):
    write_articles(project, body)

    code, out, err = sync(capsys)

    assert code == 1
    for words in said:
        assert words in err
    assert "Traceback" not in err + out
    assert not (project / "articles_dtos.py").exists()


def test_sync_writes_a_read_dto_beside_a_write_dto(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_articles(
        project,
        TWO_MODELS.format(first="ArticleWrite", second="DraftRead")
        .replace("Write(lambda draft", "Read(lambda draft")
        .replace("import Field, Model, Write", "import Field, Model, Read, Write"),
    )

    code, _, err = sync(capsys)

    assert code == 0, err
    dtos = importlib.import_module("articles_dtos")
    assert dtos.DraftRead.model_config["from_attributes"] is True
    assert dtos.ArticleWrite.model_config["extra"] == "forbid"


TYPES = """
import datetime
import enum
from typing import Annotated, Literal

from annotated_types import Gt

from pydantic import BaseModel

from ferro import Field, Model, Write


class Status(enum.StrEnum):
    DRAFT = "draft"
    LIVE = "live"


class date(BaseModel):
    day: int


type Scores = list[Annotated[int, Gt(0)]]


class Article(Model):
    __ferro_dtos__ = {{"ArticleWrite": Write(lambda article: ({listed}))}}

    id: int | None = Field(default=None, primary_key=True)
    status: Status = Status.DRAFT
    stage: Literal[Status.LIVE, "draft", 3, None] = None
    published: datetime.date | None = None
    alias: date | None = None
    meta: dict[str, list[int | None]] = Field(default_factory=dict)
    scores: Scores = Field(default_factory=list)
    ranks: list[Annotated[int, Gt(0)]] = Field(default_factory=list)
"""


def test_each_kind_of_type_is_written_as_source_that_imports(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    columns = "status, stage, published, alias, meta, scores"
    listed = ", ".join(f"article.{name}" for name in columns.split(", "))
    write_articles(project, TYPES.format(listed=listed))

    code, _, err = sync(capsys)

    assert code == 0, err
    text = (project / "articles_dtos.py").read_text()
    assert '    status: Status = column(Article, "status")' in text
    assert "    stage: Literal[Status.LIVE, 'draft', 3, None] = " in text
    assert "    published: date | None = " in text
    assert "    alias: articles.date | None = " in text
    assert "\nimport articles\n" in text
    assert "    meta: dict[str, list[int | None]] = " in text
    assert "    scores: Scores = " in text
    ArticleWrite = importlib.import_module("articles_dtos").ArticleWrite
    assert ArticleWrite(scores=[1], meta={"a": [None]}).scores == [1]
    with pytest.raises(ValidationError):
        ArticleWrite(scores=[0])


def test_annotated_metadata_inside_a_type_is_left_unprinted_and_still_checks(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_articles(project, TYPES.format(listed="article.ranks,"))

    code, _, err = sync(capsys)

    assert code == 0, err
    text = (project / "articles_dtos.py").read_text()
    assert '    ranks: list[int] = column(Article, "ranks")\n' in text
    ArticleWrite = importlib.import_module("articles_dtos").ArticleWrite
    assert ArticleWrite(ranks=[1]).ranks == [1]
    with pytest.raises(ValidationError, match="greater than 0"):
        ArticleWrite(ranks=[0])


SHADOWS = """
import builtins
import datetime as dt
import enum

from ferro import Field, Model, Write


class Status(enum.StrEnum):
    DRAFT = "draft"
    LIVE = "live"


class Event(Model):
    __ferro_dtos__ = {{
        {dtos}
    }}

    id: int | None = Field(default=None, primary_key=True)
    title: builtins.str = ""
    date: dt.date | None = None
    ends: dt.date | None = None
    datetime: dt.datetime | None = None
    status: Status = Status.DRAFT
    column: builtins.str = ""
    Event: int = 0
    Annotated: int = 0
    str: int = 0
    config: int = 0
    BaseModel: int = 0
    Literal: int = 0
    required: builtins.str
"""


@pytest.mark.parametrize(
    ("dtos", "check"),
    [
        (
            '"EventWrite": Write(lambda event: (event.date, event.ends))',
            lambda dtos: (
                dtos.EventWrite(date="2026-01-02", ends="2026-01-03").ends
                == dt.date(2026, 1, 3)
            ),
        ),
        (
            '"EventWrite": Write(lambda event: '
            "(event.date, event.datetime, event.ends))",
            lambda dtos: (
                dtos.EventWrite(datetime="2026-01-02T10:00:00").datetime
                == dt.datetime(2026, 1, 2, 10)
            ),
        ),
        (
            '"EventWrite": Write(lambda event: (event.column, event.title))',
            lambda dtos: dtos.EventWrite(title="t").title == "t",
        ),
        (
            '"EventWrite": Write(lambda event: (event.Event, event.status))',
            lambda dtos: dtos.EventWrite(status="live").status == "live",
        ),
        (
            '"EventWrite": Write(lambda event: '
            "(event.Annotated, event.Literal, event.required))",
            lambda dtos: dtos.EventWrite(required="r").required == "r",
        ),
        (
            '"EventWrite": Write(lambda event: (event.str, event.title))',
            lambda dtos: dtos.EventWrite(str=3, title="t").title == "t",
        ),
        (
            '"EventWrite": Write(lambda event: '
            "(event.config, event.BaseModel, event.title))",
            lambda dtos: dtos.EventWrite(title="  t").model_config["extra"] == "forbid",
        ),
        (
            '"BaseModel": Write(lambda event: (event.title,)),\n'
            '        "EventWrite": Write(lambda event: (event.status,))',
            lambda dtos: list(dtos.EventWrite.model_fields) == ["status"],
        ),
        (
            '"Status": Write(lambda event: (event.title,)),\n'
            '        "EventWrite": Write(lambda event: (event.status,))',
            lambda dtos: dtos.EventWrite(status="live").status == "live",
        ),
        (
            '"column": Write(lambda event: (event.title,)),\n'
            '        "config": Write(lambda event: (event.title,)),\n'
            '        "EventWrite": Write(lambda event: (event.required,))',
            lambda dtos: dtos.EventWrite(required="r").required == "r",
        ),
    ],
    ids=[
        "field-named-after-a-type",
        "field-named-after-the-types-module",
        "field-named-column",
        "field-named-after-its-model",
        "fields-named-annotated-and-literal",
        "field-named-after-a-builtin",
        "fields-named-config-and-basemodel",
        "dto-named-basemodel",
        "dto-named-after-a-type-a-later-class-reads",
        "dtos-named-column-and-config",
    ],
)
def test_a_name_the_file_binds_never_shadows_a_name_it_reads(
    project: Path, capsys: pytest.CaptureFixture[str], dtos: str, check
):
    write_articles(project, SHADOWS.format(dtos=dtos))

    code, _, err = sync(capsys)

    assert code == 0, err
    assert check(importlib.import_module("articles_dtos"))


def test_a_bug_in_a_models_module_surfaces_with_its_traceback(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_articles(project, ARTICLES + "\nLIMIT = None + 1\n")

    with pytest.raises(TypeError, match="unsupported operand") as raised:
        sync(capsys)

    assert not isinstance(raised.value, DtoRefusal)
    assert not (project / "articles_dtos.py").exists()


def test_a_bug_in_a_column_lambda_surfaces_with_its_traceback(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_articles(
        project,
        ARTICLES.replace(
            "(article.title, article.token,", "(article.title, len(None),"
        ),
    )

    with pytest.raises(TypeError, match="NoneType") as raised:
        sync(capsys)

    assert not isinstance(raised.value, DtoRefusal)


def test_every_dto_refusal_is_a_dto_refusal(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from ferro._dto_source import render_module
    from ferro.dto import resolve

    write_articles(project, TWO_MODELS.format(first="TitleWrite", second="TitleWrite"))
    sys.path.insert(0, str(project))
    articles = importlib.import_module("articles")

    with pytest.raises(DtoRefusal):
        render_module(
            "articles",
            [*resolve(articles.Article).values(), *resolve(articles.Draft).values()],
        )
    articles.Draft.__ferro_dtos__ = {"DraftWrite": Write(lambda draft: (draft.titel,))}
    with pytest.raises(DtoRefusal):
        resolve(articles.Draft)
    with pytest.raises(DtoRefusal):
        Write(("title",))  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    assert issubclass(DtoRefusal, TypeError)


# -- the checked-in fixture --------------------------------------------------------


def test_the_checked_in_generated_fixture_is_what_sync_writes():
    from ferro._dto_source import render_module
    from ferro.dto import resolve

    with imports_isolated_under(FIXTURE_PROJECT):
        sys.path.insert(0, str(FIXTURE_PROJECT))
        articles = importlib.import_module("articles")
        dtos = [dto for dto in resolve(articles.Article).values()]
        rendered = render_module("articles", dtos)

    assert rendered == (FIXTURE_PROJECT / "articles_dtos.py").read_text()
