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
from pydantic import ValidationError

from tests.test_cli_dto_sync import sync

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
    (project / "articles.py").write_text(textwrap.dedent(ARTICLES))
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


def test_the_models_settings_and_rules_hold_on_a_sent_field(ArticleUpdate: type):
    assert ArticleUpdate(title="  x ").title == "x"
    for value, message in (
        ("x" * 130, "at most 120 characters"),
        ("   ", "a title is not blank"),
    ):
        with pytest.raises(ValidationError) as refused:
            ArticleUpdate(title=value)
        assert refused.value.errors()[0]["loc"] == ("title",)
        assert message in str(refused.value)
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
    (project / "articles.py").write_text(
        textwrap.dedent(VALIDATES_DEFAULTS.format(config=config, field=field))
    )
    code, _, err = sync(capsys)
    assert code == 0, err
    ArticleUpdate = importlib.import_module("articles_dtos").ArticleUpdate
    checked = sys.modules["articles"].CHECKED

    assert ArticleUpdate().model_dump(exclude_unset=True) == {}
    assert ArticleUpdate(title="x").model_fields_set == {"title"}
    assert checked == ["x"]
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
    (project / "articles.py").write_text(textwrap.dedent(ALIASED))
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

from ferro import Field, Model, Read, Update, Write


class Account(Model):
    __ferro_dtos__ = {
        "AccountUpdate": Update(
            lambda account: (account.password, account.starts, account.ends)
        ),
        "AccountWrite": Write(
            lambda account: (account.password, account.starts, account.ends)
        ),
        "AccountRead": Read(lambda account: (account.id, account.starts)),
    }

    id: int | None = Field(default=None, primary_key=True)
    password: str = ""
    starts: int = Field(default=0, ge=0)
    ends: int = 10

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


class Ledger(Model):
    __ferro_dtos__ = {"LedgerWrite": Write(lambda ledger: (ledger.label,))}

    id: int | None = Field(default=None, primary_key=True)
    label: str = ""
"""


@pytest.fixture
def accounts(project: Path, capsys: pytest.CaptureFixture[str]) -> tuple[type, type]:
    (project / "articles.py").write_text(ACCOUNTS)
    code, _, err = sync(capsys)
    assert code == 0, err
    dtos = importlib.import_module("articles_dtos")
    return sys.modules["articles"].Account, dtos.AccountUpdate


def test_a_field_validator_that_takes_info_is_left_to_the_model(
    project: Path, accounts: tuple[type, type]
):
    _, AccountUpdate = accounts
    text = (project / "articles_dtos.py").read_text()

    assert AccountUpdate(ends=5).ends == 5
    assert "# Runs Account's field validators: hash_password on password\n" in text
    assert (
        "# Leaves to Account, which validates the whole row: ends_after_starts "
        "on ends\n"
    ) in text


def test_patch_runs_the_validator_left_to_the_model_on_the_whole_row(
    accounts: tuple[type, type],
):
    Account, AccountUpdate = accounts
    account = Account(id=1, starts=3, ends=10)

    with pytest.raises(ValidationError, match="an account ends after it starts"):
        account.patch(AccountUpdate(ends=2))
    assert account.patch(AccountUpdate(ends=4)) == {"ends"}
    assert account.ends == 4


def _changed_after_validation(AccountUpdate: type) -> object:
    update = AccountUpdate(starts=1)
    update.starts = "abc"
    return update


def _built_without_validation(AccountUpdate: type) -> object:
    return AccountUpdate.model_construct(starts=-1)


def _subclass_retyping_the_field(AccountUpdate: type) -> object:
    class Loose(AccountUpdate):
        starts: str | None = None

    return Loose(starts="abc")


@pytest.mark.parametrize(
    "build",
    [
        _changed_after_validation,
        _built_without_validation,
        _subclass_retyping_the_field,
    ],
    ids=["assigned-after-validation", "model-construct", "subclass"],
)
def test_patch_checks_the_type_and_constraints_of_a_value_a_dto_carries(
    accounts: tuple[type, type], build
):
    Account, AccountUpdate = accounts
    account = Account(id=1, starts=3)

    with pytest.raises(ValidationError) as refused:
        account.patch(build(AccountUpdate))

    assert [error["loc"] for error in refused.value.errors()] == [("starts",)]
    assert account.starts == 3


def test_a_carried_validator_runs_once_whether_patch_gets_a_dto_or_a_mapping(
    accounts: tuple[type, type],
):
    Account, AccountUpdate = accounts
    by_dto = Account(id=1, password="old")
    by_mapping = Account(id=2, password="old")

    by_dto.patch(AccountUpdate(password="new"))
    by_mapping.patch({"password": "new"})

    assert (by_dto.password, by_mapping.password) == ("hash(new)", "hash(new)")


def test_from_dto_builds_an_unsaved_instance_running_a_carried_validator_once(
    accounts: tuple[type, type],
):
    Account, _ = accounts
    AccountWrite = sys.modules["articles_dtos"].AccountWrite

    account = Account.from_dto(AccountWrite(password="pw", starts=1, ends=5))

    assert isinstance(account, Account)
    assert (account.id, account.password, account.starts) == (None, "hash(pw)", 1)


def test_from_dto_checks_types_and_runs_what_the_dto_left_to_the_model(
    accounts: tuple[type, type],
):
    Account, _ = accounts
    AccountWrite = sys.modules["articles_dtos"].AccountWrite

    with pytest.raises(ValidationError) as refused:
        Account.from_dto(AccountWrite.model_construct(password=123))
    assert [error["loc"] for error in refused.value.errors()] == [("password",)]
    with pytest.raises(ValidationError, match="an account ends after it starts"):
        Account.from_dto(AccountWrite(starts=5, ends=2))


@pytest.mark.parametrize(
    ("sent", "said"),
    [
        ("AccountUpdate", ["AccountUpdate", "update DTO", "patch("]),
        ("AccountRead", ["AccountRead", "read DTO", "Write("]),
        ("LedgerWrite", ["LedgerWrite", "Ledger", "Ledger.from_dto("]),
        ("plain", ["ferro dto sync", "Write("]),
    ],
)
def test_from_dto_refuses_anything_but_the_models_own_write_dto(
    accounts: tuple[type, type], sent: str, said: list[str]
):
    from pydantic import BaseModel

    Account, _ = accounts
    dtos = sys.modules["articles_dtos"]

    class Plain(BaseModel):
        password: str = ""

    body = {
        "AccountUpdate": lambda: dtos.AccountUpdate(starts=1),
        "AccountRead": lambda: dtos.AccountRead(id=1, starts=1),
        "LedgerWrite": lambda: dtos.LedgerWrite(label="x"),
        "plain": lambda: Plain(password="pw"),
    }[sent]()

    with pytest.raises(TypeError) as refused:
        Account.from_dto(body)

    for words in said:
        assert words in str(refused.value), refused.value
