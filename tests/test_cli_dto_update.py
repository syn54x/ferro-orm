"""`ferro dto sync` writes update DTOs: every field optional, a null refused where the column is not nullable.

```python
class ArticleUpdate(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleUpdate")

    title: str | None = update_column(Article, "title")
    summary: str | None = update_column(Article, "summary")
```

Every test runs the command in-process inside a throwaway project under
`tmp_path` whose `ferro.toml` names `articles`, then imports the file it
wrote, as a developer's application would.
"""

from __future__ import annotations

import importlib
import sys
import textwrap
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from tests.test_cli_dto_sync import sync
from tests.conftest import write_source

pytestmark = pytest.mark.usefixtures("isolated_imports", "clean_registry")

ARTICLES = """
from pydantic import ConfigDict, field_validator

from ferro import Field, Model, Update

CHECKED: list[object] = []


class Article(Model):
    __ferro_dtos__ = {
        "ArticleUpdate": Update(lambda article: (article.title, article.summary)),
    }
    model_config = ConfigDict(str_strip_whitespace=True)

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=120)
    summary: str | None = None
    featured: bool = False

    @field_validator("title")
    @classmethod
    def title_is_not_blank(cls, title: str) -> str:
        CHECKED.append(title)
        if not title.strip():
            raise ValueError("a title is not blank")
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
def ArticleUpdate(project: Path, capsys: pytest.CaptureFixture[str]) -> type:
    write_source(project / "articles.py", textwrap.dedent(ARTICLES))
    code, _, err = sync(capsys)
    assert code == 0, err
    return importlib.import_module("articles_dtos").ArticleUpdate


# -- happy paths -------------------------------------------------------------------


def test_every_field_is_written_nullable_and_none_is_required(
    project: Path, ArticleUpdate: type
):
    text = (project / "articles_dtos.py").read_text()

    assert '    title: str | None = update_column(Article, "title")\n' in text
    assert '    summary: str | None = update_column(Article, "summary")\n' in text
    assert list(ArticleUpdate.model_fields) == ["title", "summary"]
    assert not any(field.is_required() for field in ArticleUpdate.model_fields.values())


def test_an_omitted_field_is_unset(ArticleUpdate: type):
    assert ArticleUpdate().model_dump(exclude_unset=True) == {}
    assert ArticleUpdate(title="x").model_fields_set == {"title"}


def test_a_null_for_a_nullable_column_is_sent(ArticleUpdate: type):
    update = ArticleUpdate(summary=None)

    assert update.model_fields_set == {"summary"}
    assert update.model_dump(exclude_unset=True) == {"summary": None}


def test_the_models_settings_and_constraints_hold_and_no_validator_runs(
    ArticleUpdate: type,
):
    checked = sys.modules["articles"].CHECKED

    assert ArticleUpdate(title="  x ").title == "x"
    assert ArticleUpdate(title="   ").title == ""
    with pytest.raises(ValidationError) as refused:
        ArticleUpdate(title="x" * 130)
    assert refused.value.errors()[0]["loc"] == ("title",)
    assert "at most 120 characters" in str(refused.value)
    assert checked == []
    assert ArticleUpdate.model_config["extra"] == "forbid"
    assert ArticleUpdate.model_config["str_strip_whitespace"] is True


# -- error paths -------------------------------------------------------------------


def test_a_null_for_a_non_nullable_column_is_refused_before_any_validator(
    ArticleUpdate: type,
):
    checked = sys.modules["articles"].CHECKED

    with pytest.raises(ValidationError) as refused:
        ArticleUpdate(title=None)

    assert [error["loc"] for error in refused.value.errors()] == [("title",)]
    assert "title" in str(refused.value)
    assert checked == []


def test_a_field_the_class_does_not_list_is_refused_by_name(ArticleUpdate: type):
    with pytest.raises(ValidationError) as refused:
        ArticleUpdate(featured=True)

    assert refused.value.errors()[0]["loc"] == ("featured",)
    assert refused.value.errors()[0]["type"] == "extra_forbidden"


# -- edge cases --------------------------------------------------------------------


def test_the_json_schema_types_a_non_nullable_field_without_null(ArticleUpdate: type):
    schema = ArticleUpdate.model_json_schema()

    assert schema["properties"]["title"] == {
        "maxLength": 120,
        "title": "Title",
        "type": "string",
    }
    assert {"type": "null"} in schema["properties"]["summary"]["anyOf"]
    assert "required" not in schema


VALIDATES_DEFAULTS = """
from pydantic import ConfigDict, field_validator

from ferro import Field, Model, Update

CHECKED: list[object] = []


class Article(Model):
    __ferro_dtos__ = {{
        "ArticleUpdate": Update(lambda article: (article.title, article.summary)),
    }}
    model_config = ConfigDict({config})

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field({field})
    summary: str | None = Field(default=None, {field})

    @field_validator("title", "summary")
    @classmethod
    def checked(cls, value: str | None) -> str | None:
        CHECKED.append(value)
        return value
"""


@pytest.mark.parametrize(
    ("config", "field"),
    [("validate_default=True", ""), ("", "validate_default=True")],
    ids=["model-config", "field"],
)
def test_an_omitted_field_is_never_validated_when_the_model_validates_defaults(
    project: Path, capsys: pytest.CaptureFixture[str], config: str, field: str
):
    write_source(
        project / "articles.py",
        textwrap.dedent(VALIDATES_DEFAULTS.format(config=config, field=field)),
    )
    code, _, err = sync(capsys)
    assert code == 0, err
    ArticleUpdate = importlib.import_module("articles_dtos").ArticleUpdate
    checked = sys.modules["articles"].CHECKED

    assert ArticleUpdate().model_dump(exclude_unset=True) == {}
    assert ArticleUpdate(title="x").model_fields_set == {"title"}
    assert checked == []
    with pytest.raises(ValidationError) as refused:
        ArticleUpdate(title=None)
    assert [error["loc"] for error in refused.value.errors()] == [("title",)]


def test_a_non_nullable_union_keeps_its_members_and_loses_null():
    from pydantic import BaseModel

    from ferro import Field, Model
    from ferro.dto import update_column

    class Ticket(Model):
        id: int | None = Field(default=None, primary_key=True)
        code: int | str

    class TicketUpdate(BaseModel):
        code: int | str | None = update_column(Ticket, "code")

    assert TicketUpdate.model_json_schema()["properties"]["code"] == {
        "anyOf": [{"type": "integer"}, {"type": "string"}],
        "title": "Code",
    }


ALIASED = """
from ferro import Field, Model, Update


class Article(Model):
    __ferro_dtos__ = {"ArticleUpdate": Update(lambda article: (article.title,))}

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(alias="headline", max_length=12)
"""


def test_an_update_over_a_field_declared_with_an_alias_imports_and_validates(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_source(project / "articles.py", textwrap.dedent(ALIASED))
    code, _, err = sync(capsys)
    assert code == 0, err

    ArticleUpdate = importlib.import_module("articles_dtos").ArticleUpdate

    assert ArticleUpdate(headline="On sorting").title == "On sorting"
    assert ArticleUpdate().model_fields_set == set()
    for value, kind in ((None, "null_refused"), ("x" * 13, "string_too_long")):
        with pytest.raises(ValidationError) as refused:
            ArticleUpdate(headline=value)
        assert [error["loc"] for error in refused.value.errors()] == [("headline",)]
        assert refused.value.errors()[0]["type"] == kind


ACCOUNTS = """
from pydantic import ValidationInfo, field_validator

from ferro import Field, Model, Update, Write


class Account(Model):
    __ferro_dtos__ = {
        "AccountUpdate": Update(
            lambda account: (account.password, account.starts, account.ends)
        ),
        "AccountWrite": Write(
            lambda account: (account.password, account.starts, account.ends)
        ),
    }

    id: int | None = Field(default=None, primary_key=True)
    password: str = ""
    starts: int = Field(default=0, ge=0)
    ends: int = Field(default=10, ge=0)

    @field_validator("password")
    @classmethod
    def hash_password(cls, password: str) -> str:
        return f"hash({password})"

    @field_validator("ends")
    @classmethod
    def ends_after_starts(cls, ends: int, info: ValidationInfo) -> int:
        if ends < info.data["starts"]:
            raise ValueError("an account ends after it starts")
        return ends
"""


@pytest.fixture
def accounts(project: Path, capsys: pytest.CaptureFixture[str]) -> tuple[type, type]:
    write_source(project / "articles.py", ACCOUNTS)
    code, _, err = sync(capsys)
    assert code == 0, err
    dtos = importlib.import_module("articles_dtos")
    return sys.modules["articles"].Account, dtos.AccountUpdate


def test_a_transforming_validator_runs_once_on_create_and_on_patch(
    accounts: tuple[type, type],
):
    Account, AccountUpdate = accounts
    AccountWrite = sys.modules["articles_dtos"].AccountWrite
    by_dto = Account(id=1, password="old")
    by_mapping = Account(id=2, password="old")

    created = Account(**AccountWrite(password="pw").model_dump())
    by_dto.patch(AccountUpdate(password="new"))
    by_mapping.patch({"password": "new"})

    assert created.password == "hash(pw)"
    assert (by_dto.password, by_mapping.password) == ("hash(new)", "hash(new)")


@pytest.mark.parametrize("as_dto", [True, False], ids=["dto", "mapping"])
def test_a_cross_field_field_validator_on_an_unsent_column_does_not_run(
    accounts: tuple[type, type], as_dto: bool
):
    """`ends_after_starts` sits on `ends`; a patch that sends only `starts` skips it.

    Pydantic's own validated assignment has the same gap; a rule over two
    columns belongs in a `@model_validator`, which every patch runs.
    """
    Account, AccountUpdate = accounts
    account = Account(id=1, starts=3, ends=10)

    sent = account.patch(AccountUpdate(starts=50) if as_dto else {"starts": 50})

    assert sent == {"starts"}
    assert (account.starts, account.ends) == (50, 10)
    with pytest.raises(ValidationError, match="an account ends after it starts"):
        account.patch({"ends": 20})


def test_an_unsent_column_keeps_the_value_its_validator_stored(
    accounts: tuple[type, type],
):
    Account, _ = accounts
    account = Account(id=1, password="old", starts=3)

    account.patch({"starts": 4})

    assert (account.password, account.starts) == ("hash(old)", 4)


def _changed_after_validation(AccountUpdate: type) -> object:
    update = AccountUpdate(ends=11)
    update.ends = "abc"
    return update


def _built_without_validation(AccountUpdate: type) -> object:
    return AccountUpdate.model_construct(ends=-1)


def _subclass_retyping_the_field(AccountUpdate: type) -> object:
    class Loose(AccountUpdate):
        ends: str | None = None

    return Loose(ends="abc")


@pytest.mark.parametrize(
    "build",
    [
        _changed_after_validation,
        _built_without_validation,
        _subclass_retyping_the_field,
    ],
    ids=["assigned-after-validation", "model-construct", "subclass"],
)
@pytest.mark.filterwarnings("ignore::UserWarning")
def test_patch_checks_the_type_and_constraints_of_a_value_a_dto_carries(
    accounts: tuple[type, type], build
):
    Account, AccountUpdate = accounts
    account = Account(id=1, starts=3)
    body = build(AccountUpdate)

    # A body that does not validate its own values again is refused before
    # the model sees them; one whose class takes them reaches the model.
    refused_by = TypeError if type(body) is AccountUpdate else ValidationError
    with pytest.raises(refused_by) as refused:
        account.patch(body)

    if refused_by is TypeError:
        assert "its own type refuses the value it holds when it validates it again" in (
            str(refused.value)
        )
        assert "build it by validating its input instead" in str(refused.value)
    else:
        assert [error["loc"] for error in refused.value.errors()] == [("ends",)]
    assert account.ends == 10


INVOICES = """
from typing import Annotated

from pydantic import AfterValidator, PlainSerializer

from ferro import Field, Model, Read, Update, Write

CALLS: list[str] = []


def slugify(slug: str) -> str:
    CALLS.append(slug)
    return slug.lower().replace(" ", "-")


type Slug = Annotated[str, AfterValidator(slugify)]


class Invoice(Model):
    __ferro_dtos__ = {
        "InvoiceWrite": Write(lambda invoice: (invoice.cents, invoice.watts, invoice.slug)),
        "InvoiceUpdate": Update(lambda invoice: (invoice.cents, invoice.watts)),
        "InvoiceRead": Read(lambda invoice: (invoice.cents, invoice.watts)),
    }

    id: int | None = Field(default=None, primary_key=True)
    cents: Annotated[int, PlainSerializer(lambda cents: cents // 100)] = 0
    watts: Annotated[int, PlainSerializer(lambda watts: f"{watts} W")] = 0
    slug: Slug = "draft"
"""


@pytest.fixture
def invoices(project: Path, capsys: pytest.CaptureFixture[str]):
    write_source(project / "articles.py", INVOICES)
    code, _, err = sync(capsys)
    assert code == 0, err
    return sys.modules["articles"], importlib.import_module("articles_dtos")


@pytest.mark.parametrize("as_dto", [True, False], ids=["dto", "mapping"])
def test_a_column_with_a_serializer_is_patched_with_the_value_sent(invoices, as_dto):
    models, dtos = invoices
    invoice = models.Invoice(id=1)
    sent = {"cents": 1999, "watts": 60}

    invoice.patch(dtos.InvoiceUpdate(**sent) if as_dto else sent)

    assert (invoice.cents, invoice.watts) == (1999, 60)


def test_a_write_dto_dump_builds_the_row_the_client_sent(invoices):
    models, dtos = invoices

    invoice = models.Invoice(**dtos.InvoiceWrite(cents=1999, watts=60).model_dump())

    assert (invoice.cents, invoice.watts) == (1999, 60)


def test_a_write_dto_builds_the_row_the_client_sent_whatever_its_serializers(invoices):
    models, dtos = invoices

    invoice = models.Invoice.from_dto(dtos.InvoiceWrite(cents=1999, watts=60))

    assert (invoice.cents, invoice.watts) == (1999, 60)


def test_a_read_dto_still_sends_the_column_through_its_serializer(invoices):
    models, dtos = invoices

    read = dtos.InvoiceRead.model_validate(models.Invoice(id=1, cents=1999, watts=60))

    assert read.model_dump() == {"cents": 19, "watts": "60 W"}


def test_a_validator_in_the_columns_type_runs_on_the_dto_its_check_and_the_model(
    project: Path, invoices
):
    models, dtos = invoices
    text = (project / "articles_dtos.py").read_text()

    body = dtos.InvoiceWrite(slug="On Sorting")
    assert (body.slug, models.CALLS) == ("on-sorting", ["On Sorting"])
    invoice = models.Invoice.from_dto(body)

    # Once on the DTO, once as from_dto checks the body reads back, once on the model.
    assert invoice.slug == "on-sorting"
    assert models.CALLS == ["On Sorting", "on-sorting", "on-sorting"]
    assert '    slug: Slug = column(Invoice, "slug")\n' in text


TITLED = """
from typing import Annotated

from pydantic import AfterValidator, StringConstraints

from ferro import Field, Model, Write

type Title = Annotated[str, StringConstraints(max_length=5), AfterValidator(str.strip)]


class Article(Model):
    __ferro_dtos__ = {"ArticleWrite": Write(lambda article: (article.title,))}

    id: int | None = Field(default=None, primary_key=True)
    title: Title = ""
"""


def test_an_alias_holding_a_validator_beside_a_constraint_checks_both_on_the_dto(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_source(project / "articles.py", TITLED)
    assert sync(capsys)[0] == 0
    ArticleWrite = importlib.import_module("articles_dtos").ArticleWrite

    assert ArticleWrite(title=" ab ").title == "ab"
    with pytest.raises(ValidationError, match="at most 5 characters"):
        ArticleWrite(title="abcdef")
    assert (
        '    title: Title = column(Article, "title")\n'
        in (project / "articles_dtos.py").read_text()
    )


TAGGED = """
from typing import Annotated

from pydantic import BeforeValidator

from ferro import Field, Model, Update, Write

CALLS: list[object] = []


def split(value):
    CALLS.append(value)
    return value.split(",") if isinstance(value, str) else value


class Article(Model):
    __ferro_dtos__ = {
        "ArticleWrite": Write(lambda article: (article.tags, article.labels)),
        "ArticleUpdate": Update(lambda article: (article.tags, article.labels)),
    }

    id: int | None = Field(default=None, primary_key=True)
    tags: Annotated[list[str], BeforeValidator(split)] = Field(default_factory=list)
    labels: Annotated[
        list[str], BeforeValidator(split, json_schema_input_type=INPUT_TYPE)
    ] = Field(default_factory=list, max_length=2)
"""


@pytest.fixture
def tagged(project: Path, capsys: pytest.CaptureFixture[str]):
    write_source(
        project / "articles.py", TAGGED.replace("INPUT_TYPE", "str | list[str]")
    )
    code, _, err = sync(capsys)
    assert code == 0, err
    return sys.modules["articles"], importlib.import_module("articles_dtos")


def test_a_before_validator_in_the_columns_type_runs_on_the_dto(project: Path, tagged):
    models, dtos = tagged
    text = (project / "articles_dtos.py").read_text()

    assert '    tags: list[str] = column(Article, "tags")\n' in text
    assert '    tags: list[str] | None = update_column(Article, "tags")\n' in text
    assert dtos.ArticleWrite(tags="a,b").tags == ["a", "b"]
    models.CALLS.clear()
    article = models.Article(**dtos.ArticleWrite(tags="a,b").model_dump())
    assert article.tags == ["a", "b"]
    assert models.CALLS[:2] == ["a,b", ["a", "b"]]


def test_a_declared_input_type_is_taken_and_the_constraints_check_the_result(
    project: Path, tagged
):
    models, dtos = tagged
    text = (project / "articles_dtos.py").read_text()

    assert '    labels: list[str] = column(Article, "labels")\n' in text
    assert '    labels: list[str] | None = update_column(Article, "labels")\n' in text
    assert dtos.ArticleWrite(labels="a,b").labels == ["a", "b"]
    for refused in ("a,b,c", 7):
        with pytest.raises(ValidationError):
            dtos.ArticleWrite(labels=refused)
    article = models.Article(id=1)
    article.patch(dtos.ArticleUpdate(labels="c,d"))
    assert article.labels == ["c", "d"]


def test_field_type_is_what_the_file_prints_and_runtime_type_what_the_field_checks(
    tagged,
):
    models, dtos = tagged

    write, update = (
        models.Article.dtos()["ArticleWrite"],
        models.Article.dtos()["ArticleUpdate"],
    )

    assert [column.field_type for column in write.columns] == [list[str], list[str]]
    assert [column.field_type for column in update.columns] == [
        list[str] | None,
        list[str] | None,
    ]
    for dto in (write, update):
        for column in dto.columns:
            assert TypeAdapter(column.runtime_type).validate_python("a,b") == ["a", "b"]
    with pytest.raises(ValidationError):
        TypeAdapter(update.columns[0].runtime_type).validate_python(None)
    assert dtos.ArticleWrite(labels="a,b").labels == ["a", "b"]


def test_an_input_type_added_inside_the_columns_type_needs_no_new_file(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_cli_dto_check import check
    from tests.test_cli_dto_sync import rewrite_articles

    plain = TAGGED.replace(", json_schema_input_type=INPUT_TYPE", "")
    write_source(project / "articles.py", plain)
    assert sync(capsys)[0] == 0
    rewrite_articles(project, TAGGED.replace("INPUT_TYPE", "str | list[str]"))

    code, out = check(capsys)
    ArticleWrite = importlib.import_module("articles_dtos").ArticleWrite

    assert code == 0, out
    labels = ArticleWrite.model_json_schema()["properties"]["labels"]
    assert {"type": "string"} in labels["anyOf"]


DECORATED = """
from pydantic import field_validator

from ferro import Field, Model, Write

CALLS: list[object] = []


class Article(Model):
    __ferro_dtos__ = {"ArticleWrite": Write(lambda article: (article.tags,))}

    id: int | None = Field(default=None, primary_key=True)
    tags: list[str] = Field(default_factory=list)

    @field_validator("tags", mode="before"OPTIONS)
    @classmethod
    def split(cls, value):
        CALLS.append(value)
        return value.split(",") if isinstance(value, str) else value
"""


def test_a_field_validator_on_the_model_class_runs_on_the_model_alone(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_source(project / "articles.py", DECORATED.replace("OPTIONS", ""))
    assert sync(capsys)[0] == 0
    models = sys.modules["articles"]
    ArticleWrite = importlib.import_module("articles_dtos").ArticleWrite

    body = ArticleWrite(tags=["a", "b"])
    assert models.CALLS == []
    with pytest.raises(ValidationError):
        ArticleWrite(tags="a,b")

    assert models.Article(**body.model_dump()).tags == ["a", "b"]
    assert models.CALLS == [["a", "b"]]


def test_a_decorators_input_type_is_refused_naming_the_fix(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_source(
        project / "articles.py",
        DECORATED.replace("OPTIONS", ", json_schema_input_type=str | list[str]"),
    )

    code, out, err = sync(capsys)

    assert code == 1, out
    assert "Article.tags: Article.split declares the input it takes" in err
    assert (
        "move the validator into the column's type, as `tags: Annotated[<type>, "
        "BeforeValidator(<function>, json_schema_input_type=<input type>)]`" in err
    )
    assert "Traceback" not in out + err
    assert not (project / "articles_dtos.py").exists()


AT_DEPTH = """
from typing import Annotated

from pydantic import BeforeValidator

from ferro import Field, Model, Update, Write


def cents(value):
    return round(float(value) * 100) if isinstance(value, str) else value


def split(value):
    return value.split(",") if isinstance(value, str) else value


type Tags = Annotated[
    list[str], BeforeValidator(split, json_schema_input_type=str | list[str])
]

type TagsOf[T] = Annotated[
    list[T], BeforeValidator(split, json_schema_input_type=str | list[str])
]


class Article(Model):
    __ferro_dtos__ = {
        "ArticleWrite": Write(
            lambda article: (
                article.price,
                article.tags,
                article.labels,
                article.sizes,
                article.topics,
                article.keywords,
                article.mixed,
                article.pair,
            )
        ),
        "ArticleUpdate": Update(
            lambda article: (
                article.price,
                article.tags,
                article.labels,
                article.sizes,
                article.topics,
                article.keywords,
                article.mixed,
                article.pair,
            )
        ),
    }

    id: int | None = Field(default=None, primary_key=True)
    price: Annotated[int, BeforeValidator(cents, json_schema_input_type=str | int)] | None = None
    tags: Tags = Field(default_factory=list)
    labels: Tags | None = None
    sizes: list[Annotated[int, BeforeValidator(int, json_schema_input_type=str)]] = Field(
        default_factory=list
    )
    topics: TagsOf[str] = Field(default_factory=list, max_length=3)
    keywords: TagsOf[str] | None = Field(default=None, max_length=3)
    mixed: Annotated[
        list[str], BeforeValidator(split, json_schema_input_type=str | list[str])
    ] | int | None = Field(default=None, max_length=3)
    pair: Annotated[
        list[str], BeforeValidator(split, json_schema_input_type=str | list[str])
    ] | Annotated[
        tuple[str, ...],
        BeforeValidator(split, json_schema_input_type=str | tuple[str, ...]),
    ] | None = Field(default=None, max_length=3)
"""


@pytest.fixture
def at_depth(project: Path, capsys: pytest.CaptureFixture[str]):
    write_source(project / "articles.py", AT_DEPTH)
    code, _, err = sync(capsys)
    assert code == 0, err
    return sys.modules["articles"], importlib.import_module("articles_dtos")


def test_a_validator_anywhere_in_the_columns_type_leaves_the_printed_type_alone(
    project: Path, at_depth
):
    models, _ = at_depth
    text = (project / "articles_dtos.py").read_text()

    dtos = models.Article.dtos()

    declared = [field.annotation for field in models.Article.model_fields.values()][1:]
    assert [column.field_type for column in dtos["ArticleWrite"].columns] == declared
    for line in (
        '    price: int | None = column(Article, "price")\n',
        '    tags: Tags = column(Article, "tags")\n',
        '    labels: Tags | None = column(Article, "labels")\n',
        '    sizes: list[int] = column(Article, "sizes")\n',
        '    topics: TagsOf[str] = column(Article, "topics")\n',
        '    keywords: TagsOf[str] | None = update_column(Article, "keywords")\n',
        '    pair: list[str] | tuple[str, ...] | None = update_column(Article, "pair")\n',
    ):
        assert line in text


def test_a_body_the_model_accepts_passes_the_dto_and_the_model_transforms_it(at_depth):
    models, dtos = at_depth
    sent = {
        "price": "2.50",
        "tags": "a,b",
        "labels": "c,d",
        "sizes": ["1", "2"],
        "topics": "engines,history",
        "keywords": "e,f",
        "mixed": "aaaa,bbbb",
        "pair": "cccc,dddd",
    }

    created = models.Article(**dtos.ArticleWrite(**sent).model_dump())
    patched = models.Article(id=1)
    patched.patch(dtos.ArticleUpdate(**sent))

    for article in (created, patched):
        assert (article.price, article.tags, article.labels, article.sizes) == (
            250,
            ["a", "b"],
            ["c", "d"],
            [1, 2],
        )
        assert (article.topics, article.keywords) == (
            ["engines", "history"],
            ["e", "f"],
        )
        assert (article.mixed, list(article.pair)) == (
            ["aaaa", "bbbb"],
            ["cccc", "dddd"],
        )


SIZED = """
from typing import Annotated

from ferro import Field, Model, Update, Write


class Item(Model):
    __ferro_dtos__ = {"ItemDto": KIND(lambda item: (item.sizes,))}

    id: int | None = Field(default=None, primary_key=True)
    sizes: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list)
"""


@pytest.mark.parametrize("kind", ["Write", "Update"])
def test_a_constraint_on_a_containers_item_checks_on_the_dto(
    project: Path, capsys: pytest.CaptureFixture[str], kind: str
):
    write_source(project / "articles.py", SIZED.replace("KIND", kind))
    assert sync(capsys)[0] == 0
    ItemDto = importlib.import_module("articles_dtos").ItemDto

    assert ItemDto(sizes=[1, 2]).sizes == [1, 2]
    with pytest.raises(ValidationError, match="greater than 0"):
        ItemDto(sizes=[0])
    assert "    sizes: list[int]" in (project / "articles_dtos.py").read_text()


UNWRITABLE = """
from typing import Literal

from ferro import Field, Model, Update, Write


class Item(Model):
    __ferro_dtos__ = {"ItemDto": KIND(lambda item: (item.sizes,))}

    id: int | None = Field(default=None, primary_key=True)
    sizes: list[Literal[1.5]] = Field(default_factory=list)
"""


@pytest.mark.parametrize("kind", ["Write", "Update"])
def test_an_update_fields_refusal_quotes_the_type_as_the_model_declares_it(
    project: Path, capsys: pytest.CaptureFixture[str], kind: str
):
    write_source(project / "articles.py", UNWRITABLE.replace("KIND", kind))

    code, out, err = sync(capsys)

    assert code == 1, out
    assert (
        "Item.sizes: ferro dto sync cannot write the field's type "
        "list[Literal[1.5]] as source" in err
    )
    assert "| None as source" not in err
