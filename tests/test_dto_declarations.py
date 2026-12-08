"""A model's DTOs: declared in `__ferro_dtos__`, made by `create_dto`, listed by `Model.dtos()`.

Each refusal is checked twice, once declared in a class and once through
`create_dto`, since both run the one resolver and say where they were made.
"""

from types import MappingProxyType
from typing import Any

import pytest
from pydantic import ConfigDict, computed_field

import ferro
from ferro import (
    Dto,
    Field,
    Forward,
    ManyToMany,
    Model,
    ModelInput,
    ModelReader,
    ModelUpdate,
    Read,
    Relation,
    Reverse,
    Update,
    Write,
    create_dto,
    fn,
)
from ferro.registry import REGISTRY

_NO_DTOS = object()


def _article(dtos: Any = _NO_DTOS) -> type[Model]:
    """`Article`, with every kind of name a column lambda can reach.

    `dtos` becomes its `__ferro_dtos__`; left out, the class declares none.
    """

    class Author(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)
        label: str

        articles: Relation[list["Article"]] = Reverse("tags")

    class Article(Model):
        if dtos is not _NO_DTOS:
            __ferro_dtos__ = dtos

        id: int | None = Field(default=None, primary_key=True)
        slug: str = Field(frozen=True)
        title: str
        body: str
        word_count: int = Field(generated=lambda article: fn.length(article.body))
        legacy: str | None = Field(default=None, retired=True)
        author_id: int = Field(foreign_key=Author)

        author: Relation[Author] = Forward("author_id")
        comments: Relation[list["Comment"]] = Reverse("article_id")
        tags: Relation[list[Tag]] = ManyToMany(through="article_tags")

        @computed_field
        @property
        def excerpt(self) -> str:
            return self.body[:20]

        @property
        def headline(self) -> str:
            return self.title.upper()

    class Comment(Model):
        id: int | None = Field(default=None, primary_key=True)
        article_id: int = Field(foreign_key=Article)

        article: Relation[Article] = Forward("article_id")

    return Article


def _frozen_article(dtos: Any = _NO_DTOS) -> type[Model]:
    """`Article` whose `model_config` sets `frozen=True`."""

    class Article(Model):
        if dtos is not _NO_DTOS:
            __ferro_dtos__ = dtos
        model_config = ConfigDict(frozen=True)

        id: int | None = Field(default=None, primary_key=True)
        title: str

    return Article


_DECLARED = {
    "ArticlePublicRead": Read(lambda article: (article.id, article.title)),
    "ArticleAdminRead": Read(
        lambda article: (article.word_count, article.title, article.id)
    ),
    "ArticleWrite": Write(lambda article: (article.id, article.title, article.body)),
    "ArticleUpdate": Update(lambda article: (article.body, article.title)),
}


def test_declared_dtos_resolve_in_declaration_order_with_model_ordered_columns():
    Article = _article(dict(_DECLARED))

    dtos = Article.dtos()
    write = dtos["ArticleWrite"]
    update = dtos["ArticleUpdate"]

    assert isinstance(dtos, MappingProxyType)
    assert list(dtos) == list(_DECLARED)
    assert issubclass(write, ModelInput)
    assert (
        write.dto_name,
        write.dto_kind,
        write.dto_model,
        write.dto_columns,
    ) == ("ArticleWrite", "write", Article, ("id", "title", "body"))
    assert issubclass(update, ModelUpdate)
    assert not issubclass(update, ModelInput)
    assert (
        update.dto_name,
        update.dto_kind,
        update.dto_model,
        update.dto_columns,
    ) == ("ArticleUpdate", "update", Article, ("title", "body"))
    assert [
        (name, dto.dto_name, dto.dto_kind, dto.dto_model, dto.dto_columns)
        for name, dto in dtos.items()
        if issubclass(dto, ModelReader)
    ] == [
        ("ArticlePublicRead", "ArticlePublicRead", "read", Article, ("id", "title")),
        (
            "ArticleAdminRead",
            "ArticleAdminRead",
            "read",
            Article,
            ("id", "title", "word_count"),
        ),
    ]


def test_create_dto_orders_columns_as_the_model_declares_them():
    Article = _article(dict(_DECLARED))

    made = create_dto(
        "ArticleOrdered",
        Article,
        Read(lambda article: (article.word_count, article.title, article.id)),
    )

    assert made.dto_columns == ("id", "title", "word_count")


def test_create_dto_makes_a_dto_the_model_does_not_list():
    Article = _article(dict(_DECLARED))

    made = create_dto("ArticleSummary", Article, Read(lambda article: (article.id,)))

    assert issubclass(made, ModelReader)
    assert (made.dto_name, made.dto_kind, made.dto_model, made.dto_columns) == (
        "ArticleSummary",
        "read",
        Article,
        ("id",),
    )
    assert list(Article.dtos()) == list(_DECLARED)


@pytest.mark.parametrize(
    ("make", "wrapper", "columns"),
    [
        (_article, Read(lambda article: (article.id, article.slug, article.word_count)), ("id", "slug", "word_count")),
        (_article, Write(lambda article: (article.id, article.slug, article.author_id)), ("id", "slug", "author_id")),
        (_article, Update(lambda article: (article.title, article.author_id)), ("title", "author_id")),
        (_frozen_article, Read(lambda article: (article.id, article.title)), ("id", "title")),
        (_frozen_article, Write(lambda article: (article.id, article.title)), ("id", "title")),
    ],
    ids=["read-key-frozen-generated", "write-key-frozen", "update-columns", "read-frozen-model", "write-frozen-model"],
)  # fmt: skip
def test_each_kind_lists_what_the_table_allows(make, wrapper, columns):
    declared = make({"ArticleDto": wrapper})
    assert declared.dtos()["ArticleDto"].dto_columns == columns
    assert create_dto("ArticleMade", make(), wrapper).dto_columns == columns


def _simple_article(dtos: Any) -> Any:
    class Article(Model):
        __ferro_dtos__ = dtos

        id: int | None = Field(default=None, primary_key=True)
        title: str

    return Article


def test_a_model_without_a_declaration_and_a_subclass_list_no_dtos():
    Article = _simple_article({"ArticleRead": Read(lambda article: (article.id,))})

    class Plain(Model):
        id: int | None = Field(default=None, primary_key=True)

    class Featured(Article):
        featured: bool = False

    assert Plain.dtos() == {}
    assert Featured.dtos() == {}
    assert Model.dtos() == {}
    assert list(Article.dtos()) == ["ArticleRead"]


_REMOVE_UPDATE = "remove {row}.{name} from the Update lambda"
_WRITE_YOURSELF = "write that class yourself"
_FOREIGN_KEY = "list its foreign-key column {row}.author_id"
_NEST = 'list {row}.author_id, or nest it with nested={{"author": "<a read DTO of Author>"}}'
_RETIRED = "Article.legacy is retired in this release"

_REFUSED = [
    (_article, "Update", "id", _REMOVE_UPDATE + ", and list it in a Write DTO to set it on a new row"),
    (_article, "Update", "slug", _REMOVE_UPDATE),
    (_frozen_article, "Update", "title", _REMOVE_UPDATE),
    (_article, "Update", "word_count", _REMOVE_UPDATE + ", and list it in a Read DTO"),
    (_article, "Write", "word_count", "remove {row}.word_count from the Write lambda, and list it in a Read DTO"),
    *[
        (_article, kind, name, _WRITE_YOURSELF)
        for name in ("excerpt", "headline", "comments", "tags", "summary")
        for kind in ("Read", "Write", "Update")
    ],
    (_article, "Read", "author", _NEST),
    *[(_article, kind, "author", _FOREIGN_KEY) for kind in ("Write", "Update")],
    *[(_article, kind, "legacy", _RETIRED) for kind in ("Read", "Write", "Update")],
]  # fmt: skip
_WRAPPERS = {"Read": Read, "Write": Write, "Update": Update}


def _listing(kind: str, name: str, row: str = "article") -> Any:
    lister = eval(f"lambda {row}: ({row}.{name},)")
    return _WRAPPERS[kind](lister)


@pytest.mark.parametrize(
    ("make", "kind", "name", "fix"),
    _REFUSED,
    ids=[f"{make.__name__}-{kind}-{name}" for make, kind, name, _ in _REFUSED],
)
def test_a_refused_listing_names_where_the_column_and_the_fix(make, kind, name, fix):
    with pytest.raises(TypeError) as declared:
        make({"ArticleDto": _listing(kind, name)})
    message = str(declared.value)
    assert message.startswith("Article.__ferro_dtos__['ArticleDto'] ")
    assert f"article.{name}" in message
    assert fix.format(row="article", name=name) in message

    Article = make()
    with pytest.raises(TypeError) as made:
        create_dto("ArticleMade", Article, _listing(kind, name, row="post"))
    message = str(made.value)
    assert message.startswith("create_dto('ArticleMade', Article, ...) ")
    assert f"post.{name}" in message
    assert "article." not in message
    assert fix.format(row="post", name=name) in message


@pytest.mark.parametrize(
    ("declared", "where", "fix"),
    [
        ([Read(lambda article: (article.id,))], "Article.__ferro_dtos__ ", "make it a dict from each DTO's name to Read, Write or Update"),
        ({"not a name": Read(lambda article: (article.id,))}, "Article.__ferro_dtos__['not a name'] ", "name each DTO with a Python identifier that is not a keyword"),
        ({"class": Read(lambda article: (article.id,))}, "Article.__ferro_dtos__['class'] ", "name each DTO with a Python identifier that is not a keyword"),
        ({"ArticleRead": lambda article: (article.id,)}, "Article.__ferro_dtos__['ArticleRead'] ", "wrap the lambda in Read, Write or Update, as Read(lambda article: (article.id,))"),
        ({"ArticleRead": Read(lambda article: article.id)}, "Article.__ferro_dtos__['ArticleRead'] ", "return a tuple of columns, as (article.id, article.title), or (article.id,) for one"),
        ({"ArticleRead": Read(lambda article: ())}, "Article.__ferro_dtos__['ArticleRead'] ", "list at least one column"),
        ({"ArticleRead": Read(lambda article: (article.id, article.id))}, "Article.__ferro_dtos__['ArticleRead'] ", "list each column once"),
        ({"ArticleRead": Read(lambda article: (article.title + "x",))}, "Article.__ferro_dtos__['ArticleRead'] ", "list each column bare"),
        ({"ArticleRead": Read(lambda article: (article.title.upper(),))}, "Article.__ferro_dtos__['ArticleRead'] ", "list each column bare"),
    ],
    ids=["list", "not-a-name", "keyword", "bare-lambda", "no-tuple", "no-column", "twice", "operator", "attribute"],
)  # fmt: skip
def test_a_malformed_declaration_names_where_and_the_fix(declared, where, fix):
    with pytest.raises(TypeError) as refusal:
        _article(declared)
    assert str(refusal.value).startswith(where)
    assert fix in str(refusal.value)


@pytest.mark.parametrize("value", [3, "article.id"], ids=["int", "str"])
def test_a_wrapper_refuses_what_is_not_a_lambda_when_built(value):
    with pytest.raises(TypeError) as refusal:
        Read(value)
    assert str(refusal.value) == (
        f"Read({value!r}) needs a lambda that lists columns: pass one, as "
        "Read(lambda article: (article.id, article.title))"
    )


def test_create_dto_refuses_a_name_the_model_declares():
    Article = _article(dict(_DECLARED))

    with pytest.raises(TypeError) as refusal:
        create_dto("ArticleUpdate", Article, Read(lambda article: (article.id,)))

    assert str(refusal.value) == (
        "create_dto('ArticleUpdate', Article, ...) takes the name ArticleUpdate, "
        "which Article.__ferro_dtos__ already declares: give this DTO another name"
    )


def test_create_dto_checks_its_name_and_declaration():
    Article = _article()

    with pytest.raises(
        TypeError, match=r"^create_dto\('not a name', Article, \.\.\.\) "
    ):
        create_dto("not a name", Article, Read(lambda article: (article.id,)))
    with pytest.raises(TypeError, match=r"wrap the lambda in Read, Write or Update"):
        create_dto("ArticleRead", Article, lambda article: (article.id,))  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


def test_a_field_named_dtos_is_refused():
    with pytest.raises(TypeError) as refusal:

        class Article(Model):
            id: int | None = Field(default=None, primary_key=True)
            dtos: str = ""

    assert str(refusal.value) == (
        "Article.dtos: dtos is the method that returns the model's DTOs and "
        "cannot be a field. "
        'Rename the field and declare renamed_from="dtos" on it, so your next '
        "migration renames the column and keeps its data."
    )


def test_a_refused_declaration_leaves_the_registry_and_a_corrected_class_defines():
    before = REGISTRY.snapshot()

    with pytest.raises(TypeError):
        _simple_article({"ArticleUpdate": Update(lambda article: (article.id,))})

    assert REGISTRY.snapshot() == before
    Article = _simple_article(
        {"ArticleUpdate": Update(lambda article: (article.title,))}
    )
    assert Article.dtos()["ArticleUpdate"].dto_columns == ("title",)
    assert REGISTRY.models()[Article.__ferro_identity__] is Article


def test_a_dto_record_nests_nothing_unless_its_read_says_so():
    Article = _article()

    plain = Dto(name="ArticleCard", kind="read", model=Article, columns=("id",))

    assert plain.nested == {}
    assert repr(plain) == (
        "Dto(name='ArticleCard', kind='read', model=Article, columns=('id',))"
    )
    assert Read(lambda article: (article.id,)).nested is None


def test_the_dto_names_are_exported():
    assert {
        "Read",
        "Write",
        "Update",
        "create_dto",
        "Dto",
        "ModelReader",
        "ModelUpdate",
    } <= set(ferro.__all__)
