"""`ferro dto sync` writes read DTOs: built from a fetched row, checking types only.

```python
class ArticleRead(BaseModel):
    model_config = config(Article, kind="read")
    __ferro_dto__ = (Article, "ArticleRead")

    title: Annotated[str, read_column(Article, "title")]
    id: Annotated[int, read_column(Article, "id")]
    price: Annotated[Decimal, read_column(Article, "price")]
    title_length: Annotated[int, read_column(Article, "title_length")]
```

Each field prints the column's type as the model spells it and checks the
type `read_column` takes from the model: no constraint or validator, the
key without `None`, each serializer kept.

Every test runs the command in-process inside a throwaway project under
`tmp_path` whose `ferro.toml` names `articles`, then imports the file it
wrote, as a developer's application would.
"""

from __future__ import annotations

import importlib
import json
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
from ferro.dto import DtoRefusal, read_column
from tests.test_cli_dto_sync import sync
from tests.conftest import write_source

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
    write_source(project / "articles.py", textwrap.dedent(ARTICLES))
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

    assert (
        '    title: Annotated[str, read_column(Article, "title")]\n'
        '    id: Annotated[int, read_column(Article, "id")]\n'
    ) in text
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

    assert '    price: Annotated[Decimal, read_column(Article, "price")]\n' in text
    assert (
        '    title_length: Annotated[int, read_column(Article, "title_length")]\n'
        in text
    )
    assert ArticleRead.model_validate(row()).model_dump()["price"] == "2.50"


FIELD_SERIALIZED = """
from pydantic import field_serializer

from ferro import Field, Model, Read


class Article(Model):
    __ferro_dtos__ = {
        "ArticleRead": Read(lambda article: (article.id, article.price, article.title)),
    }

    id: int | None = Field(default=None, primary_key=True)
    price: int
    title: str
"""

PLAIN_SERIALIZER = """
    @field_serializer("price")
    @staticmethod
    def show_price(price: int) -> str:
        return f"${price}"
"""

WRAP_SERIALIZER = """
    @field_serializer("price", mode="wrap")
    @staticmethod
    def show_price(price, handler, info):
        return f"{handler(price)} in {info.mode}"
"""

READS_THE_INSTANCE = """
    @field_serializer("price")
    def show_price(self, price: int) -> str:
        return f"${price} for {self.title}"
"""


@pytest.mark.parametrize(
    "serializer", [PLAIN_SERIALIZER, WRAP_SERIALIZER], ids=["plain", "wrap"]
)
def test_a_models_field_serializer_sends_the_value_as_the_model_does(
    project: Path, capsys: pytest.CaptureFixture[str], serializer: str
):
    write_source(project / "articles.py", FIELD_SERIALIZED + serializer)
    code, _, err = sync(capsys)
    assert code == 0, err
    Article = sys.modules["articles"].Article
    ArticleRead = importlib.import_module("articles_dtos").ArticleRead
    article = Article(id=1, price=3, title="Lamp")

    read = ArticleRead.model_validate(article)

    assert read.model_dump() == article.model_dump()
    assert read.model_dump_json() == article.model_dump_json()
    assert "show_price on price" in (project / "articles_dtos.py").read_text()


def test_a_field_serializer_that_reads_the_instance_is_refused_naming_the_fix(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    write_source(
        project / "articles.py",
        FIELD_SERIALIZED.replace("article.price, article.title", "article.price")
        + READS_THE_INSTANCE,
    )

    code, out, err = sync(capsys)
    Article = sys.modules["articles"].Article
    with pytest.raises(DtoRefusal) as refused:
        Article.dtos()

    assert code == 1, out
    for said in (err, str(refused.value)):
        assert "article.price" in said
        assert "show_price" in said
        assert "PlainSerializer" in said
    assert "Traceback" not in out + err
    assert not (project / "articles_dtos.py").exists()


def test_a_field_serializer_added_to_the_model_makes_the_file_stale(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_cli_dto_check import check
    from tests.test_cli_dto_sync import rewrite_articles

    write_source(project / "articles.py", textwrap.dedent(FIELD_SERIALIZED))
    assert sync(capsys)[0] == 0
    rewrite_articles(project, FIELD_SERIALIZED + PLAIN_SERIALIZER)

    code, out = check(capsys)

    assert code == 3
    assert "articles_dtos.py is stale" in out


# -- error paths -------------------------------------------------------------------


def test_a_value_of_the_wrong_type_is_refused_naming_the_field(
    ArticleRead: type,
):
    with pytest.raises(ValidationError) as refused:
        ArticleRead.model_validate(row(id="seven"))

    assert [error["loc"] for error in refused.value.errors()] == [("id",)]


def test_read_column_keeps_the_annotated_serializers_and_nothing_else():
    class Invoice(Model):
        id: int | None = Field(default=None, primary_key=True)
        total: Annotated[
            Decimal, Gt(0), AfterValidator(lambda total: total), PlainSerializer(str)
        ]

    class InvoiceRead(BaseModel):
        total: Annotated[Decimal, read_column(Invoice, "total")]

    assert InvoiceRead(total=Decimal("-1")).model_dump() == {"total": "-1"}
    assert InvoiceRead.model_fields["total"].is_required()


# -- a constraint from anywhere is left behind ---------------------------------


ALIASED = """
from decimal import Decimal
from typing import Annotated

from annotated_types import Gt, Len
from pydantic import ConfigDict, PlainSerializer, StringConstraints

from ferro import Field, Model, Read

type Title = Annotated[str, StringConstraints(max_length=120)]
type Money = Annotated[Decimal, Gt(0), PlainSerializer(str)]
type Tags = list[Title]
type Heading = Title
type Pair[T] = tuple[T, T]
type Short[T] = Annotated[list[T], Len(max_length=2)]


class Article(Model):
    __ferro_dtos__ = {{
        "ArticleRead": Read(
            lambda article: (
                article.id,
                article.title,
                article.tags,
                article.price,
                article.pair,
                article.pairs,
                article.heading,
                article.short,
                article.prices,
                article.tip,
            )
        ),
    }}
    model_config = ConfigDict(
        str_max_length={max_length},
        str_strip_whitespace=True,
        str_to_lower=True,
        ser_json_inf_nan="strings",
    )

    id: int | None = Field(default=None, primary_key=True)
    title: Title
    tags: Tags = Field(default_factory=list)
    price: Money
    pair: Pair[Title] = ("a", "b")
    pairs: Pair[list[Title]] = ([], [])
    heading: Heading = "h"
    short: Short[int] = Field(default_factory=list)
    prices: list[Money] = Field(default_factory=list)
    tip: Annotated[Decimal, PlainSerializer(str)] | None = None
"""


def article(**values: object) -> SimpleNamespace:
    """A stored row of ALIASED's article, every value within its rules but those given."""
    stored = {
        "id": 7,
        "title": "t",
        "tags": [],
        "price": Decimal("2"),
        "pair": ("a", "b"),
        "pairs": ([], []),
        "heading": "h",
        "short": [],
        "prices": [],
        "tip": None,
    }
    return SimpleNamespace(**{**stored, **values})


def printed(name: str, annotation: str, model: str = "Article") -> str:
    """The line a generated read class prints for a field."""
    return f'    {name}: Annotated[{annotation}, read_column({model}, "{name}")]\n'


def read_class(project: Path, capsys: pytest.CaptureFixture[str], body: str) -> type:
    write_source(project / "articles.py", textwrap.dedent(body))
    code, _, err = sync(capsys)
    assert code == 0, err
    return importlib.import_module("articles_dtos").ArticleRead


def assert_no_constraint(schema: object) -> None:
    """No constraint keyword anywhere in a JSON schema, nested ones included.

    `pattern` is not looked for: a `Decimal` field's string form carries one
    of its own, which is its type, not a rule from the model.
    """
    if isinstance(schema, dict):
        found = {"maxLength", "minLength", "exclusiveMinimum"} & set(schema)
        assert not found, schema
        for value in schema.values():
            assert_no_constraint(value)
    elif isinstance(schema, list):
        for value in schema:
            assert_no_constraint(value)


def test_a_constraint_inside_a_type_alias_is_left_behind(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleRead = read_class(project, capsys, ALIASED.format(max_length=500))
    old = "x" * 130

    read = ArticleRead.model_validate(
        article(
            title=old,
            tags=[old],
            price=Decimal("-1"),
            pair=(old, old),
            pairs=([old], [old]),
            heading=old,
            short=[1, 2, 3],
            prices=[Decimal("-1")],
            tip=Decimal("0.5"),
        )
    )

    assert (read.title, read.tags, read.pair, read.heading) == (
        old,
        [old],
        (old, old),
        old,
    )
    assert (read.pairs, read.short) == (([old], [old]), [1, 2, 3])
    dumped = read.model_dump()
    assert (dumped["price"], dumped["prices"], dumped["tip"]) == ("-1", ["-1"], "0.5")
    assert ArticleRead.model_validate(article()).model_dump()["tip"] is None
    assert_no_constraint(ArticleRead.model_json_schema())
    text = (project / "articles_dtos.py").read_text()
    for name, annotation in (
        ("title", "Title"),
        ("tags", "Tags"),
        ("price", "Money"),
        ("pair", "Pair[Title]"),
        ("pairs", "Pair[list[Title]]"),
        ("heading", "Heading"),
        ("short", "Short[int]"),
        ("prices", "list[Money]"),
        ("tip", "Decimal | None"),
    ):
        assert printed(name, annotation) in text


def test_a_setting_that_constrains_or_changes_a_value_is_left_behind(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleRead = read_class(project, capsys, ALIASED.format(max_length=120))
    old = " On Sorting " + "x" * 130

    read = ArticleRead.model_validate(article(title=old))

    assert read.title == old
    assert_no_constraint(ArticleRead.model_json_schema())
    assert ArticleRead.model_config["from_attributes"] is True
    assert ArticleRead.model_config["ser_json_inf_nan"] == "strings"
    for setting in ("str_max_length", "str_strip_whitespace", "str_to_lower"):
        assert setting not in ArticleRead.model_config


GENERIC = """
from typing import Annotated

from pydantic import StringConstraints

from ferro import Field, Model, Read

type Title = Annotated[str, StringConstraints(max_length=120)]
type Swap[K, V] = dict[V, K]
type First[T, U] = list[T]
type Const[T] = int


class Article(Model):
    __ferro_dtos__ = {
        "ArticleRead": Read(
            lambda article: (
                article.counts,
                article.plain,
                article.titled,
                article.kept,
                article.const,
            )
        ),
    }

    id: int | None = Field(default=None, primary_key=True)
    counts: Swap[int, Title] = Field(default_factory=dict)
    plain: First[int, str] = Field(default_factory=list)
    titled: First[Title, int] = Field(default_factory=list)
    kept: Const[int] = 0
    const: Const[Title] = 0
"""


@pytest.mark.asyncio
async def test_a_generic_aliass_arguments_fill_its_own_parameters(
    project: Path, capsys: pytest.CaptureFixture[str], db_url
):
    ArticleRead = read_class(project, capsys, GENERIC)
    Article = sys.modules["articles"].Article
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        saved = await Article.create(counts={"draft": 1}, plain=[1], titled=["t"])
    async with ferro.engines.session():
        article = await Article.get(saved.id)

    read = ArticleRead.model_validate(article)

    assert (read.counts, read.plain, read.titled) == ({"draft": 1}, [1], ["t"])
    old = "x" * 130
    assert ArticleRead.model_validate(
        SimpleNamespace(counts={old: 1}, plain=[], titled=[old], kept=0, const=0)
    ).titled == [old]
    text = (project / "articles_dtos.py").read_text()
    for name, annotation in (
        ("counts", "Swap[int, Title]"),
        ("plain", "First[int, str]"),
        ("titled", "First[Title, int]"),
        ("kept", "Const[int]"),
        ("const", "Const[Title]"),
    ):
        assert printed(name, annotation) in text


DEFAULTED = """
from typing import Annotated

from pydantic import StringConstraints

from ferro import Field, Model, Read

type Title = Annotated[str, StringConstraints(max_length=120)]
type Labels[K, V = Title] = dict[K, V]


class Article(Model):
    __ferro_dtos__ = {"ArticleRead": Read(lambda article: (article.labels,))}

    id: int | None = Field(default=None, primary_key=True)
    labels: Labels[str] = Field(default_factory=dict)
"""


KEY_ALIAS = """
from ferro import Field, Model, Read

type Key = int | None
type ArticleKey = Key


class Article(Model):
    __ferro_dtos__ = {"ArticleRead": Read(lambda article: (article.id,))}

    id: ArticleKey = Field(default=None, primary_key=True)
"""


def test_a_key_declared_through_a_type_alias_is_typed_without_none(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleRead = read_class(project, capsys, KEY_ALIAS)

    assert ArticleRead.model_fields["id"].annotation is int
    assert printed("id", "int") in (project / "articles_dtos.py").read_text()
    with pytest.raises(ValidationError):
        ArticleRead.model_validate(SimpleNamespace(id=None))


GENERIC_KEY = """
from ferro import Field, Model, Read

type Id[T] = T
type Key = Id[int | None]
type Maybe[T] = T | None


class Article(Model):
    __ferro_dtos__ = {"ArticleRead": Read(lambda article: (article.id,))}

    id: KEY_TYPE = Field(default=None, primary_key=True)
"""


@pytest.mark.parametrize(
    ("key_type", "field_type", "written"),
    [
        ("Id[int | None]", "int", "int"),
        ("Key", "int", "int"),
        ("Id[int] | None", "Id[int]", "Id[int]"),
        ("Id[Id[int | None]]", "int", "int"),
        ("Id[Id[int] | None]", "Id[int]", "Id[int]"),
        ("Maybe[Maybe[int]]", "int", "int"),
    ],
    ids=[
        "generic-alias-given-none",
        "alias-of-that-alias",
        "generic-alias-or-none",
        "alias-given-itself-given-none",
        "alias-given-itself-or-none",
        "optional-alias-given-itself",
    ],
)
def test_a_key_through_a_generic_alias_reads_without_none(
    project: Path,
    capsys: pytest.CaptureFixture[str],
    key_type: str,
    field_type: str,
    written: str,
):
    ArticleRead = read_class(project, capsys, GENERIC_KEY.replace("KEY_TYPE", key_type))
    models = sys.modules["articles"]

    (key,) = models.Article.dtos()["ArticleRead"].columns

    assert key.field_type == eval(field_type, vars(models))
    assert printed("id", written) in (project / "articles_dtos.py").read_text()
    assert '"null"' not in json.dumps(ArticleRead.model_json_schema())
    with pytest.raises(ValidationError):
        ArticleRead.model_validate(SimpleNamespace(id=None))


NESTED_ALIAS = """
from typing import Annotated

from annotated_types import Gt

from ferro import Field, Model, Read

type Id[T] = T


class Article(Model):
    __ferro_dtos__ = {"ArticleRead": Read(lambda article: (article.views,))}

    id: int | None = Field(default=None, primary_key=True)
    views: Id[Id[Annotated[int, Gt(0)]]] = 1
"""


def test_an_alias_given_itself_reads_without_the_constraint_its_argument_holds(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleRead = read_class(project, capsys, NESTED_ALIAS)
    models = sys.modules["articles"]

    (views,) = models.Article.dtos()["ArticleRead"].columns

    assert views.runtime_type is int
    assert printed("views", "Id[Id[int]]") in (project / "articles_dtos.py").read_text()
    assert ArticleRead.model_validate(SimpleNamespace(views=0)).views == 0


TWO_SERIALIZERS = """
from decimal import Decimal
from typing import Annotated

from pydantic import PlainSerializer

from ferro import Field, Model, Read


class Article(Model):
    __ferro_dtos__ = {"ArticleRead": Read(lambda article: (article.prices,))}

    id: int | None = Field(default=None, primary_key=True)
    prices: tuple[
        Annotated[Decimal, PlainSerializer(str)],
        Annotated[int, PlainSerializer(hex)],
    ] = (Decimal(0), 0)
"""


def test_two_serializers_in_one_type_each_send_their_value_as_the_model_does(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    ArticleRead = read_class(project, capsys, TWO_SERIALIZERS)
    Article = sys.modules["articles"].Article
    article = Article(id=1, prices=(Decimal("2.50"), 255))

    read = ArticleRead.model_validate(article)

    assert read.model_dump()["prices"] == ("2.50", "0xff")
    assert read.model_dump()["prices"] == article.model_dump()["prices"]
    assert (
        printed("prices", "tuple[Decimal, int]")
        in (project / "articles_dtos.py").read_text()
    )


RECURSIVE = """
from typing import Annotated

from pydantic import StringConstraints

from ferro import Field, Model, Read

type Tree = dict[Annotated[str, StringConstraints(max_length=8)], Tree]


class Article(Model):
    __ferro_dtos__ = {"ArticleRead": Read(lambda article: (article.outline,))}

    id: int | None = Field(default=None, primary_key=True)
    outline: Tree = Field(default_factory=dict)
"""

DEFAULTED_KEY = """
from ferro import Field, Model, Read

type Maybe[T = int] = T | None


class Article(Model):
    __ferro_dtos__ = {"ArticleRead": Read(lambda article: (article.id,))}

    id: Maybe = Field(default=None, primary_key=True)
"""


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (RECURSIVE, ["Article.outline", "Tree", "`type "]),
        (DEFAULTED, ["Article.labels", "Labels", "spell", "constraint or validator"]),
        (DEFAULTED_KEY, ["Article.id", "Maybe", "spell", "take None out of"]),
        (
            RECURSIVE.replace("StringConstraints(max_length=8)", "PlainSerializer(str)")
            .replace("import StringConstraints", "import PlainSerializer")
            .replace("Read(", "Write(")
            .replace("import Field, Model, Read", "import Field, Model, Write"),
            ["Article.outline", "Tree", "a write or update DTO", "a serializer"],
        ),
        (
            DEFAULTED.replace(
                "StringConstraints(max_length=120)", "PlainSerializer(str)"
            )
            .replace("import StringConstraints", "import PlainSerializer")
            .replace("Read(", "Write(")
            .replace("import Field, Model, Read", "import Field, Model, Write"),
            ["Article.labels", "Labels", "a write or update DTO", "spell"],
        ),
    ],
    ids=[
        "recursive-alias-with-a-constraint",
        "defaulted-parameter-with-a-constraint",
        "defaulted-parameter-on-the-key",
        "write-recursive-alias-with-a-serializer",
        "write-defaulted-parameter-with-a-serializer",
    ],
)
def test_a_type_sync_cannot_write_as_a_read_type_is_refused_naming_the_fix(
    project: Path, capsys: pytest.CaptureFixture[str], body: str, said: list[str]
):
    write_source(project / "articles.py", textwrap.dedent(body))

    code, out, err = sync(capsys)

    assert code == 1, out
    for words in said:
        assert words in err
    if "take None out of" in said:
        assert "constraint" not in err
    if "a write or update DTO" in said:
        assert "a read DTO" not in err
    assert "Traceback" not in err + out
    assert not (project / "articles_dtos.py").exists()
