"""`Article.dtos()`: a model's declared DTOs, resolved and read back as data."""

import re
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import BeforeValidator, ConfigDict, SecretBytes, SecretStr

import ferro
from ferro import (
    Field,
    Forward,
    ManyToMany,
    Model,
    Read,
    Relation,
    Reverse,
    Update,
    Write,
    fn,
)
from ferro.dto import Dto, DtoColumn, DtoRefusal

_REPO = Path(__file__).resolve().parents[1]
_CITATION = re.compile(r"ADR-\d+|#\d+")


def _article(dtos: dict) -> type[Model]:
    class Author(Model):
        __ferro_dtos__ = {
            "AuthorRead": Read(lambda author: (author.id, author.name)),
            "AuthorBrief": Read(lambda author: (author.name,)),
            "AuthorWrite": Write(lambda author: (author.name,)),
        }

        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)
        label: str

    class Article(Model):
        __ferro_dtos__ = dtos

        id: int | None = Field(default=None, primary_key=True)
        title: str
        body: str = ""
        title_length: int = Field(generated=lambda article: fn.length(article.title))
        token: SecretStr = SecretStr("")
        signature: SecretBytes = SecretBytes(b"")
        summary: str | None = Field(default=None, retired=True)
        author_id: int = Field(foreign_key=Author)

        author: Relation[Author] = Forward("author_id")
        comments: Relation[list["Comment"]] = Reverse("article_id")
        tags: Relation[list[Tag]] = ManyToMany(through="article_tags")

    class Comment(Model):
        id: int | None = Field(default=None, primary_key=True)
        article_id: int = Field(foreign_key=Article)

        article: Relation[Article] = Forward("article_id")

    return Article


def test_from_ferro_import_read_write_and_update():
    assert {"Read", "Write", "Update"} <= set(ferro.__all__)
    assert ferro.Read is Read and ferro.Write is Write and ferro.Update is Update


def test_dtos_resolves_each_declaration_in_order_with_the_models_fields():
    Article = _article(
        {
            "ArticleRead": Read(lambda article: (article.title, article.id)),
            "ArticleWrite": Write(lambda article: (article.author_id, article.title)),
            "ArticleUpdate": Update(lambda article: (article.body, article.title)),
        }
    )

    dtos = Article.dtos()

    assert list(dtos) == ["ArticleRead", "ArticleWrite", "ArticleUpdate"]
    expected = {
        "ArticleRead": ("read", ("title", "id")),
        "ArticleWrite": ("write", ("author_id", "title")),
        "ArticleUpdate": ("update", ("body", "title")),
    }
    for name, (kind, columns) in expected.items():
        dto = dtos[name]
        assert isinstance(dto, Dto)
        assert (dto.name, dto.kind, dto.model) == (name, kind, Article)
        assert dto.nested == {}
        assert all(isinstance(column, DtoColumn) for column in dto.columns)
        assert [
            (column.name, column.annotation, column.field) for column in dto.columns
        ] == [
            (
                column,
                Article.model_fields[column].annotation,
                Article.model_fields[column],
            )
            for column in columns
        ]


def test_two_read_dtos_with_different_columns_are_both_returned():
    Article = _article(
        {
            "ArticlePublic": Read(lambda article: (article.id, article.title)),
            "ArticleAdmin": Read(lambda article: (article.id, article.body)),
        }
    )

    dtos = Article.dtos()

    assert [column.name for column in dtos["ArticlePublic"].columns] == ["id", "title"]
    assert [column.name for column in dtos["ArticleAdmin"].columns] == ["id", "body"]


def test_a_model_with_no_declaration_and_a_subclass_of_one_have_no_dtos():
    class Note(Model):
        __ferro_dtos__ = {"NoteRead": Read(lambda note: (note.id, note.text))}

        id: int | None = Field(default=None, primary_key=True)
        text: str

    class Plain(Model):
        id: int | None = Field(default=None, primary_key=True)

    class PinnedNote(Note):
        __ferro_table__ = "pinned_note"

    assert list(Note.dtos()) == ["NoteRead"]
    assert Plain.dtos() == {}
    assert PinnedNote.dtos() == {}


def test_a_read_may_list_the_key_and_a_generated_column_and_a_write_the_key_and_a_secret():
    Article = _article(
        {
            "ArticleRead": Read(lambda article: (article.id, article.title_length)),
            "ArticleWrite": Write(lambda article: (article.id, article.token)),
        }
    )

    dtos = Article.dtos()

    assert [c.name for c in dtos["ArticleRead"].columns] == ["id", "title_length"]
    assert [c.name for c in dtos["ArticleWrite"].columns] == ["id", "token"]


@pytest.mark.parametrize(
    "dto_name, wrapper, column, says",
    [
        ("ArticleRead", Read(lambda article: (article.titel,)), "titel", "title"),
        ("ArticleRead", Read(lambda article: (article.summary,)), "summary", "retired"),
        (
            "ArticleWrite",
            Write(lambda article: (article.title_length,)),
            "title_length",
            "generated",
        ),
        (
            "ArticleUpdate",
            Update(lambda article: (article.title_length,)),
            "title_length",
            "generated",
        ),
        ("ArticleUpdate", Update(lambda article: (article.id,)), "id", "primary key"),
        ("ArticleRead", Read(lambda article: (article.token,)), "token", "SecretStr"),
        (
            "ArticleRead",
            Read(lambda article: (article.signature,)),
            "signature",
            "SecretBytes",
        ),
        ("ArticleRead", Read(lambda article: (article.author,)), "author", "nested="),
        (
            "ArticleWrite",
            Write(lambda article: (article.author,)),
            "author",
            "author_id",
        ),
    ],
)
def test_each_bad_declaration_is_refused_naming_model_dto_column_and_fix(
    dto_name, wrapper, column, says
):
    Article = _article({dto_name: wrapper})

    with pytest.raises(TypeError) as caught:
        Article.dtos()

    message = str(caught.value)
    assert f"Article.__ferro_dtos__['{dto_name}']" in message
    assert f"article.{column}" in message
    assert says in message
    assert not _CITATION.search(message), message


@pytest.mark.parametrize(
    "wrapper, says, never",
    [
        (Read(lambda article: (article.author,)), 'nested={"author"', None),
        (Read(lambda article: (article.author,)), "article.author_id", None),
        (Update(lambda article: (article.author,)), "article.author_id", "nested="),
        (
            Read(lambda article: (article.comments,)),
            "forward relations only",
            "nested=",
        ),
        (
            Write(lambda article: (article.comments,)),
            "remove article.comments",
            "nested=",
        ),
        (Read(lambda article: (article.tags,)), "forward relations only", "nested="),
        (Update(lambda article: (article.tags,)), "remove article.tags", "nested="),
    ],
)
def test_a_listed_relation_is_refused_with_the_fix_its_kind_allows(
    wrapper, says, never
):
    Article = _article({"ArticleDto": wrapper})

    with pytest.raises(TypeError) as caught:
        Article.dtos()

    message = str(caught.value)
    assert "a relation, not a column" in message
    assert says in message
    assert never is None or never not in message, message


@pytest.mark.parametrize(
    "dtos, says",
    [
        ([Read(lambda article: (article.id,))], "dict"),
        (
            {"ArticleRead": lambda article: (article.id,)},
            "Read(lambda article: (article.id,))",
        ),
        ({"ArticleRead": Read(lambda article: article.id)}, "tuple"),
        ({"ArticleRead": Read(lambda article: (article.id.upper(),))}, "column"),
        (
            {"ArticleRead": Read(lambda article: (article.author.name,))},
            "reads 'name' on the column 'author'",
        ),
        (
            {
                "ArticleRead": Read(
                    lambda article: (article.id, article.title, article.id)
                )
            },
            "lists article.id twice",
        ),
        ({"class": Read(lambda article: (article.id,))}, "'class'"),
    ],
)
def test_a_malformed_declaration_is_refused_when_read(dtos, says):
    Article = _article(dtos)

    with pytest.raises(TypeError, match=re.escape(says)):
        Article.dtos()


_MISUSES = [
    (lambda article: (article.id, article.title + 1), "applies + to"),
    (lambda article: (article.id, 1 + article.title), "applies + to"),
    (lambda article: (article.id, article.title == 1), "applies == to"),
    (lambda article: (article.id, article.title < 1), "applies < to"),
    (lambda article: (article.id, -article.title), "applies - to"),
    (lambda article: (article.id, article.title[0]), "indexes"),
    (lambda article: (article.id, not article.title), "tests"),
    (lambda article: (article.id, *article.title), "iterates over"),
    (lambda article: (article.id, article.title()), "calls"),
]
_MISUSE_SAYS = {
    "applies + to": "applies + to the column 'title'",
    "applies == to": "applies == to the column 'title'",
    "applies < to": "applies < to the column 'title'",
    "applies - to": "applies - to the column 'title'",
    "indexes": "indexes the column 'title'",
    "tests": "tests the column 'title' as a condition",
    "iterates over": "iterates over the column 'title'",
    "calls": "calls the column 'title'",
}


@pytest.mark.parametrize("wrapper", [Read, Write, Update])
@pytest.mark.parametrize("columns, says", _MISUSES)
def test_an_operator_on_a_column_is_refused_naming_the_column_and_fix(
    wrapper, columns, says
):
    dto_name = f"Article{wrapper.__name__}"
    Article = _article({dto_name: wrapper(columns)})

    with pytest.raises(TypeError) as caught:
        Article.dtos()

    message = str(caught.value)
    assert message.startswith(f"Article.__ferro_dtos__['{dto_name}']: the lambda")
    assert _MISUSE_SAYS[says] in message
    assert message.endswith(
        "list each column bare, as lambda article: (article.id, article.title)"
    )
    assert "_Listed" not in message


@pytest.mark.parametrize(
    "columns",
    [
        lambda article: (article.id, article.title in "abc"),
        lambda article: (article.id, len(article.title)),
    ],
)
def test_pythons_own_type_error_on_a_column_is_refused_naming_the_fix(columns):
    Article = _article({"ArticleRead": Read(columns)})

    with pytest.raises(DtoRefusal) as caught:
        Article.dtos()

    message = str(caught.value)
    assert message.startswith("Article.__ferro_dtos__['ArticleRead']: the lambda")
    assert message.endswith(
        "list each column bare, as lambda article: (article.id, article.title)"
    )
    assert "_Listed" not in message
    assert isinstance(caught.value.__cause__, TypeError)


def test_a_bug_in_the_lambda_keeps_pythons_own_error():
    Article = _article({"ArticleRead": Read(lambda article: (article.id, len(None)))})

    with pytest.raises(TypeError, match="NoneType") as caught:
        Article.dtos()

    assert not isinstance(caught.value, DtoRefusal)


def test_a_column_prints_as_written_in_the_lambda():
    Article = _article(
        {"ArticleRead": Read(lambda article: (article.id, f"{article.title}"))}
    )

    with pytest.raises(TypeError) as caught:
        Article.dtos()

    assert "lists 'article.title', which is no column" in str(caught.value)


def _frozen_article(dtos: dict, *, model_frozen: bool) -> type[Model]:
    class Article(Model):
        model_config = ConfigDict(frozen=model_frozen)
        __ferro_dtos__ = dtos

        id: int | None = Field(default=None, primary_key=True)
        slug: str = Field(frozen=True)
        title: str = ""

    return Article


@pytest.mark.parametrize(
    "model_frozen, columns, message",
    [
        (
            False,
            lambda article: (article.slug,),
            "Article.__ferro_dtos__['ArticleUpdate'] lists article.slug, a frozen "
            "field, which an update never changes: remove article.slug from the "
            "Update lambda, and list it in a Write DTO to set it on a new row",
        ),
        (
            True,
            lambda article: (article.title,),
            "Article.__ferro_dtos__['ArticleUpdate'] lists article.title, a column "
            "of the frozen model Article, whose rows an update never changes: "
            "remove article.title from the Update lambda, or drop frozen=True "
            "from Article's model_config to update its rows",
        ),
    ],
)
def test_an_update_refuses_a_frozen_field_and_any_column_of_a_frozen_model(
    model_frozen, columns, message
):
    Article = _frozen_article(
        {"ArticleUpdate": Update(columns)},
        model_frozen=model_frozen,
    )

    with pytest.raises(TypeError) as caught:
        Article.dtos()

    assert str(caught.value) == message


def test_a_frozen_field_on_a_frozen_model_is_refused_as_a_frozen_field():
    Article = _frozen_article(
        {"ArticleUpdate": Update(lambda article: (article.slug,))},
        model_frozen=True,
    )

    with pytest.raises(TypeError, match="lists article.slug, a frozen field,"):
        Article.dtos()


@pytest.mark.parametrize("model_frozen", [False, True])
def test_a_read_and_a_write_may_list_a_frozen_column(model_frozen):
    Article = _frozen_article(
        {
            "ArticleRead": Read(lambda article: (article.id, article.slug)),
            "ArticleWrite": Write(lambda article: (article.slug, article.title)),
        },
        model_frozen=model_frozen,
    )

    dtos = Article.dtos()

    assert [c.name for c in dtos["ArticleRead"].columns] == ["id", "slug"]
    assert [c.name for c in dtos["ArticleWrite"].columns] == ["slug", "title"]


@pytest.mark.parametrize(
    "wrapper, column, says",
    [
        (Read(lambda account: (account.token,)), "token", "SecretStr"),
        (Update(lambda account: (account.id,)), "id", "primary key"),
    ],
    ids=["secret-in-read", "key-in-update"],
)
def test_a_column_rule_holds_for_a_field_declared_with_an_alias(wrapper, column, says):
    class Account(Model):
        __ferro_dtos__ = {"AccountDto": wrapper}

        id: int | None = Field(default=None, primary_key=True, alias="ident")
        token: SecretStr = Field(alias="tok")

    with pytest.raises(DtoRefusal) as caught:
        Account.dtos()

    assert f"account.{column}" in str(caught.value)
    assert says in str(caught.value)


def test_dtos_carry_what_the_resolver_decided_for_each_field():
    from typing import Annotated

    from pydantic import PlainSerializer, field_validator

    class Writer(Model):
        __ferro_dtos__ = {"WriterRead": Read(lambda writer: (writer.id,))}

        id: int | None = Field(default=None, primary_key=True)

    as_text = PlainSerializer(str)

    class Article(Model):
        __ferro_dtos__ = {
            "ArticleRead": Read(
                lambda article: (article.id, article.title, article.price),
                nested={"writer": "WriterRead", "editor": "WriterRead"},
            ),
            "ArticleWrite": Write(lambda article: (article.title, article.price)),
            "ArticleUpdate": Update(lambda article: (article.title, article.editor_id)),
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str = Field(max_length=120)
        price: Annotated[int, as_text] = 0
        writer_id: int = Field(foreign_key=Writer)
        editor_id: int | None = Field(default=None, foreign_key=Writer)

        writer: Relation[Writer] = Forward("writer_id")
        editor: Relation[Writer | None] = Forward("editor_id")

        @field_validator("title")
        @classmethod
        def title_is_trimmed(cls, title: str) -> str:
            return title.strip()

    read, write = Article.dtos()["ArticleRead"], Article.dtos()["ArticleWrite"]

    assert [column.field_type for column in read.columns] == [
        int,
        str,
        Annotated[int, as_text],
    ]
    assert read.columns[0].annotation == int | None
    assert [column.serializers for column in read.columns] == [(), (), (as_text,)]
    assert [(n.name, n.target, n.model, n.nullable) for n in read.nested_fields] == [
        ("writer", "WriterRead", Writer, False),
        ("editor", "WriterRead", Writer, True),
    ]
    assert [(column.field_type, column.serializers) for column in write.columns] == [
        (str, ()),
        (int, ()),
    ]
    update = Article.dtos()["ArticleUpdate"]
    assert [column.field_type for column in update.columns] == [str | None, int | None]
    assert read.nested == {"writer": "WriterRead", "editor": "WriterRead"}


@pytest.mark.parametrize(
    "first, second, refused, said",
    [
        ("TitleWrite", "TitleWrite", "Article", ["'TitleWrite'", "Article", "Draft"]),
        ("ArticleWrite", "Article", "Draft", ["'Article'", "the name of the model"]),
    ],
    ids=["name-used-twice", "name-of-a-model"],
)
def test_a_dto_name_another_class_of_the_module_takes_is_refused(
    first, second, refused, said
):
    class Article(Model):
        __ferro_dtos__ = {first: Write(lambda article: (article.title,))}

        id: int | None = Field(default=None, primary_key=True)
        title: str

    class Draft(Model):
        __ferro_dtos__ = {second: Write(lambda draft: (draft.title,))}

        id: int | None = Field(default=None, primary_key=True)
        title: str

    model = {"Article": Article, "Draft": Draft}[refused]
    with pytest.raises(DtoRefusal) as caught:
        model.dtos()

    for words in said:
        assert words in str(caught.value), caught.value


def test_a_read_dto_nests_a_forward_relation_by_the_targets_read_dto_name():
    Article = _article(
        {
            "ArticleRead": Read(
                lambda article: (article.id, article.title),
                nested={"author": "AuthorRead"},
            ),
        }
    )

    read = Article.dtos()["ArticleRead"]

    assert read.nested == {"author": "AuthorRead"}
    assert [column.name for column in read.columns] == ["id", "title"]


@pytest.mark.parametrize(
    "nested, says",
    [
        ({"writer": "AuthorRead"}, ["'writer'", "AuthorRead", "author"]),
        ({"title": "AuthorRead"}, ["'title'", "AuthorRead", "author"]),
        ({"comments": "CommentRead"}, ["'comments'", "CommentRead", "query per"]),
        ({"tags": "TagRead"}, ["'tags'", "TagRead", "query per"]),
        (
            {"author": "AuthorView"},
            ["'author'", "AuthorView", "AuthorRead, AuthorBrief"],
        ),
        (
            {"author": "AuthorWrite"},
            ["'author'", "AuthorWrite", "write DTO", "AuthorRead, AuthorBrief"],
        ),
        ({"author": 3}, ["'author'", "nested="]),
    ],
)
def test_a_bad_nested_target_is_refused_naming_the_relation_target_and_fix(
    nested, says
):
    Article = _article(
        {"ArticleRead": Read(lambda article: (article.id,), nested=nested)}
    )

    with pytest.raises(DtoRefusal) as caught:
        Article.dtos()

    message = str(caught.value)
    assert "Article.__ferro_dtos__['ArticleRead']" in message
    for said in says:
        assert said in message, message
    assert not _CITATION.search(message), message


@pytest.mark.parametrize("wrapper", [Write, Update])
def test_a_write_or_update_dto_takes_no_nested(wrapper):
    with pytest.raises(TypeError, match="nested"):
        wrapper(lambda article: (article.title,), nested={"author": "AuthorRead"})  # type: ignore[call-arg]  # ty: ignore[unknown-argument]


def test_a_wrapper_refuses_a_columns_argument_that_is_not_callable():
    with pytest.raises(TypeError, match="lambda"):
        Read(("id", "title"))  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


def test_defining_a_model_that_lists_a_missing_name_succeeds():
    Article = _article({"ArticleRead": Read(lambda article: (article.nope,))})

    assert Article.model_fields["title"].annotation is str


def test_the_api_page_lists_the_three_wrappers_and_is_in_the_nav_once():
    page = (_REPO / "docs/pages/api/dtos.md").read_text(encoding="utf-8")
    nav = (_REPO / "zensical.toml").read_text(encoding="utf-8")

    for name in ("Read", "Write", "Update"):
        assert re.search(rf"^::: ferro\.{name}$", page, re.MULTILINE)
    assert nav.count('"api/dtos.md"') == 1
    assert nav.index('"api/relationships.md"') < nav.index('"api/dtos.md"')


def test_the_dto_rules_and_the_compile_read_one_derivation_of_a_columns_facts():
    from pydantic import ValidationError, create_model

    from ferro.columns import field_facts
    from ferro.dto import update_column

    class Account(Model):
        __ferro_dtos__ = {
            "AccountUpdate": Update(lambda account: (account.legacy, account.email)),
            "AccountRead": Read(lambda account: (account.id,)),
        }

        id: int | None = Field(default=None, primary_key=True)
        email: str
        nickname: str | None = None
        legacy: str = Field(default="", nullable=True)
        token: SecretStr = SecretStr("")

    specs = Account.__ferro_columns__
    dtos = Account.dtos()
    legacy, email = dtos["AccountUpdate"].columns
    AccountUpdate = create_model(
        "AccountUpdate",
        legacy=(legacy.field_type, update_column(Account, "legacy")),
        email=(email.field_type, update_column(Account, "email")),
    )

    for name in Account.model_fields:
        facts = field_facts(Account, name)
        assert (facts.primary_key, facts.nullable, facts.secret_class) == (
            specs[name].primary_key,
            specs[name].nullable,
            specs[name].secret_class,
        ), name
    assert [name for name in specs if specs[name].nullable] == ["nickname", "legacy"]
    # The DTO side reads the same facts: the explicit nullable=True column
    # takes a null, the non-nullable one refuses it.
    assert specs["legacy"].nullable and AccountUpdate(legacy=None).legacy is None
    assert not specs["email"].nullable
    with pytest.raises(ValidationError):
        AccountUpdate(email=None)
    # The key reads without None.
    assert specs["id"].primary_key and dtos["AccountRead"].columns[0].field_type is int
    # The secret is refused in a read DTO.
    assert specs["token"].secret_class is SecretStr
    Account.__ferro_dtos__ = {"AccountRead": Read(lambda account: (account.token,))}
    with pytest.raises(DtoRefusal, match="SecretStr"):
        Account.dtos()


@pytest.mark.parametrize(
    ("validators", "expected"),
    [
        ("plain-without-input", list[str]),
        ("outer-before-wins", str | list[str]),
        ("undeclared-outer-passes-inward", int | list[str]),
        ("input-type-constraint-left-behind", str),
    ],
)
def test_the_outermost_declared_input_type_types_the_write_field(validators, expected):
    from typing import Annotated

    from annotated_types import MaxLen
    from pydantic import BeforeValidator, PlainValidator, WrapValidator

    def keep(value):
        return value

    def wrap(value, handler):
        return handler(value)

    chosen = {
        "plain-without-input": [PlainValidator(keep)],
        "outer-before-wins": [
            BeforeValidator(keep, json_schema_input_type=int | list[str]),
            BeforeValidator(keep, json_schema_input_type=str | list[str]),
        ],
        "undeclared-outer-passes-inward": [
            BeforeValidator(keep, json_schema_input_type=int | list[str]),
            WrapValidator(wrap),
        ],
        "input-type-constraint-left-behind": [
            BeforeValidator(keep, json_schema_input_type=Annotated[str, MaxLen(9)])
        ],
    }[validators]

    class Article(Model):
        __ferro_dtos__ = {"ArticleWrite": Write(lambda article: (article.tags,))}

        id: int | None = Field(default=None, primary_key=True)
        tags: Annotated[list[str], *chosen] = Field(default_factory=list)

    (column,) = Article.dtos()["ArticleWrite"].columns
    assert column.field_type == expected


def _keep(value):
    return value


def _wrap(value, handler):
    return handler(value)


def _decorator(mode: str, input_type=None, fields=("tags",)):
    """A `@field_validator` over `fields`, as a class body would declare it."""
    from pydantic import field_validator

    if mode == "wrap":

        def method(cls, value, handler):
            return handler(value)

    else:

        def method(cls, value):
            return value

    options = {} if input_type is None else {"json_schema_input_type": input_type}
    return field_validator(*fields, mode=mode, **options)(classmethod(method))


def _annotated(kind: str, input_type=None):
    from pydantic import BeforeValidator, PlainValidator, WrapValidator

    cls = {"before": BeforeValidator, "wrap": WrapValidator, "plain": PlainValidator}[
        kind
    ]
    options = {} if input_type is None else {"json_schema_input_type": input_type}
    return cls(_wrap if kind == "wrap" else _keep, **options)


_TEXT_OR_LIST = str | list[str]

type _Tags = Annotated[
    list[str], BeforeValidator(_keep, json_schema_input_type=str | list[str])
]
"""A `type` alias whose validator declares the input it accepts."""

type _TagsOf[T] = Annotated[
    list[T], BeforeValidator(_keep, json_schema_input_type=str | list[str])
]
"""The same, generic, so a field gives it its argument."""

_DEPTH_CASES = {
    "input-type-under-none": Annotated[
        list[str], BeforeValidator(_keep, json_schema_input_type=_TEXT_OR_LIST)
    ]
    | None,
    "input-type-in-an-alias": _Tags,
    "input-type-in-an-alias-under-none": _Tags | None,
    "input-type-on-a-containers-item": list[
        Annotated[str, BeforeValidator(_keep, json_schema_input_type=int)]
    ],
    "input-type-in-a-generic-alias": _TagsOf[str],
    "input-type-in-a-generic-alias-under-none": _TagsOf[str] | None,
    "input-type-on-one-member-of-a-wider-union": Annotated[
        list[str], BeforeValidator(_keep, json_schema_input_type=_TEXT_OR_LIST)
    ]
    | int
    | None,
    "input-types-on-two-members": Annotated[
        list[str], BeforeValidator(_keep, json_schema_input_type=_TEXT_OR_LIST)
    ]
    | Annotated[
        tuple[str, ...],
        BeforeValidator(_keep, json_schema_input_type=str | tuple[str, ...]),
    ]
    | None,
}
"""Columns whose input type is declared inside the column's type, not on the field."""

_FIELD_CONSTRAINTS_DROPPED = {
    "input-type-under-none",
    "input-type-in-an-alias",
    "input-type-in-an-alias-under-none",
    "input-type-in-a-generic-alias",
    "input-type-in-a-generic-alias-under-none",
    "input-type-on-one-member-of-a-wider-union",
    "input-types-on-two-members",
}
"""Depth cases where the field's own constraint applies to the node whose input is taken."""

_INPUT_CASES = {
    "no-validator": ([], {}),
    "annotated-before": ([_annotated("before")], {}),
    "annotated-before-with-input": ([_annotated("before", _TEXT_OR_LIST)], {}),
    "annotated-wrap": ([_annotated("wrap")], {}),
    "annotated-wrap-with-input": ([_annotated("wrap", _TEXT_OR_LIST)], {}),
    "annotated-plain": ([_annotated("plain")], {}),
    "annotated-plain-with-input": ([_annotated("plain", _TEXT_OR_LIST)], {}),
    "decorator-before": ([], {"v": ("before", None)}),
    "decorator-before-with-input": ([], {"v": ("before", _TEXT_OR_LIST)}),
    "decorator-wrap": ([], {"v": ("wrap", None)}),
    "decorator-wrap-with-input": ([], {"v": ("wrap", _TEXT_OR_LIST)}),
    "decorator-plain": ([], {"v": ("plain", None)}),
    "decorator-plain-with-input": ([], {"v": ("plain", _TEXT_OR_LIST)}),
    "decorator-over-annotated": (
        [_annotated("before", int)],
        {"v": ("before", _TEXT_OR_LIST)},
    ),
    "two-stacked-decorators": (
        [],
        {"first": ("before", int), "second": ("before", _TEXT_OR_LIST)},
    ),
    "star-decorator": ([], {"v": ("before", _TEXT_OR_LIST, ("*",))}),
}


@pytest.mark.parametrize("case", [*_INPUT_CASES, *_DEPTH_CASES])
def test_a_write_fields_input_matches_what_pydantic_shows_for_the_models_field(case):
    """Pin the input-type rule against pydantic's own JSON schema of the model's input."""
    from typing import Annotated

    from pydantic import create_model

    from ferro.dto import column, config

    if case in _DEPTH_CASES:
        annotation, decorators = _DEPTH_CASES[case], {}
    else:
        annotated, decorators = _INPUT_CASES[case]
        annotation = Annotated[list[str], *annotated] if annotated else list[str]
    namespace = {
        "__module__": __name__,
        "__annotations__": {"id": int | None, "tags": annotation},
        "__ferro_dtos__": {"ArticleWrite": Write(lambda article: (article.tags,))},
        "id": Field(default=None, primary_key=True),
        "tags": Field(default_factory=list, max_length=3),
    }
    for name, spec in decorators.items():
        namespace[name] = _decorator(*spec)
    Article = type("Article", (Model,), namespace)

    (tags,) = Article.dtos()["ArticleWrite"].columns
    ArticleWrite = create_model(
        "ArticleWrite",
        __config__=config(Article, extra="forbid"),
        tags=(tags.field_type, column(Article, "tags")),
    )

    def inline(node, definitions):
        if isinstance(node, dict):
            if "$ref" in node:
                target = definitions[node["$ref"].rsplit("/", 1)[1]]
                rest = {key: value for key, value in node.items() if key != "$ref"}
                return inline({**target, **rest}, definitions)
            return {key: inline(value, definitions) for key, value in node.items()}
        if isinstance(node, list):
            return [inline(item, definitions) for item in node]
        return node

    def flat(node):
        # `anyOf: [anyOf: [a, b], c]` and `anyOf: [a, b, c]` are one type.
        if isinstance(node, list):
            return [flat(item) for item in node]
        if not isinstance(node, dict):
            return node
        node = {key: flat(value) for key, value in node.items()}
        if "anyOf" in node:
            members = []
            for member in node["anyOf"]:
                nested = member.get("anyOf") if set(member) == {"anyOf"} else None
                members.extend(nested or [member])
            node["anyOf"] = members
        return node

    def shown(model):
        whole = model.model_json_schema(mode="validation")
        schema = flat(inline(whole["properties"]["tags"], whole.get("$defs", {})))
        schema.pop("title", None)
        schema.pop("default", None)
        return schema

    def without_max_items(node):
        if isinstance(node, dict):
            return {
                key: without_max_items(value)
                for key, value in node.items()
                if key not in ("maxItems", "maxLength")
            }
        if isinstance(node, list):
            return [without_max_items(item) for item in node]
        return node

    model_input, dto_input = shown(Article), shown(ArticleWrite)
    if case in ("annotated-plain", "decorator-plain"):
        # Pydantic shows any input for a plain validator that declares none;
        # a DTO keeps the declared type, with its constraint.
        assert model_input == {}
        assert dto_input == {
            "items": {"type": "string"},
            "maxItems": 3,
            "type": "array",
        }
    elif case in _FIELD_CONSTRAINTS_DROPPED:
        # Pydantic shows the field's max_length on the input it accepts, but
        # checks it after the validator; a DTO takes the input without it.
        assert "maxItems" in str(model_input) or "maxLength" in str(model_input)
        assert dto_input == flat(without_max_items(model_input))
    else:
        assert dto_input == model_input
