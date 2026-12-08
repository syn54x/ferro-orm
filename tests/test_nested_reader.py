"""A reader nests the reader of a forward-related model, loaded in the same statement.

Each nested row is checked against the related model as the oracle: the full
row the model fetches, dumped with `include=` the nested reader's columns.
"""

import enum
from typing import Any

import pytest
from pydantic import SecretStr, field_validator
from pydantic_core import to_json

import ferro
from ferro import (
    Field,
    Forward,
    ManyToMany,
    Model,
    ModelReader,
    Read,
    Relation,
    Reverse,
    Write,
    create_dto,
)
from ferro.reader import nested_reader_refusal
from ferro.registry import REGISTRY

pytestmark = pytest.mark.backend_matrix

VALIDATOR_RUNS: list[str] = []


class Role(enum.StrEnum):
    ADMIN = "admin"
    MEMBER = "member"


_NESTING = {
    "ArticleRead": Read(
        lambda article: (article.id, article.title), nested={"author": "AuthorRead"}
    )
}
_NO_DTOS: dict[str, Any] = {}


def _models(dtos: Any = _NESTING, *, nullable: bool = True) -> Any:
    """`Article` over `Author`, with every kind of relation a `nested=` can name.

    `dtos` becomes `Article.__ferro_dtos__`; `nullable` decides whether
    `Article.author_id` allows `None`.
    """
    Author, Tag = _related()
    return _article(Author, Tag, dtos, nullable=nullable), Author


def _related() -> Any:
    """`Author`, with read, write and nesting DTOs, and `Tag`."""

    class Publisher(Model):
        __ferro_dtos__ = {
            "PublisherCard": Read(lambda publisher: (publisher.id, publisher.name))
        }

        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Author(Model):
        __ferro_dtos__ = {
            "AuthorRead": Read(lambda author: (author.id, author.name, author.role)),
            "AuthorCard": Read(lambda author: (author.name,)),
            "AuthorWrite": Write(lambda author: (author.name, author.email)),
            "AuthorWithPublisher": Read(
                lambda author: (author.id,), nested={"publisher": "PublisherCard"}
            ),
        }

        id: int | None = Field(default=None, primary_key=True)
        name: str
        email: str = ""
        role: Role = Role.MEMBER
        publisher_id: int | None = Field(default=None, foreign_key=Publisher)

        publisher: Relation[Publisher | None] = Forward("publisher_id")

        @field_validator("name")
        @classmethod
        def count(cls, name: str) -> str:
            VALIDATOR_RUNS.append(name)
            return name

    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)
        label: str

        articles: Relation[list["Article"]] = Reverse("tags")  # noqa: F821

    return Author, Tag


def _article(Author: Any, Tag: Any, dtos: Any, *, nullable: bool = True) -> Any:
    """`Article` over `Author` and `Tag`, and `Comment` over it."""

    class Article(Model):
        __ferro_dtos__ = dtos

        id: int | None = Field(default=None, primary_key=True)
        title: str
        body: str = ""
        if nullable:
            author_id: int | None = Field(default=None, foreign_key=Author)
        else:
            author_id: int = Field(foreign_key=Author)

        if nullable:
            author: Relation[Author | None] = Forward("author_id")
        else:
            author: Relation[Author] = Forward("author_id")
        comments: Relation[list["Comment"]] = Reverse("article_id")
        tags: Relation[list[Tag]] = ManyToMany(through="article_tags")

    class Comment(Model):
        id: int | None = Field(default=None, primary_key=True)
        article_id: int = Field(foreign_key=Article)

        article: Relation[Article] = Forward("article_id")

    return Article


async def _articles(Article: Any, Author: Any, using: str | None = None) -> None:
    """Ada wrote "Hello" and "Again"; "Draft" has no author."""
    articles = Article if using is None else Article.using(using)
    authors = Author if using is None else Author.using(using)
    ada = await authors.create(name="Ada", email="ada@example.com", role=Role.ADMIN)
    await articles.create(title="Hello", body="first", author_id=ada.id)
    await articles.create(title="Draft", body="second")
    await articles.create(title="Again", body="third", author_id=ada.id)


def _oracle(article: Any, author: Any, mode: str) -> dict[str, Any]:
    """The full article's dump of the reader's columns, its author's of the nested ones."""
    nested = (
        None
        if author is None
        else author.model_dump(mode=mode, include={"id", "name", "role"})
    )
    return {**article.model_dump(mode=mode, include={"id", "title"}), "author": nested}


# -- one statement loads both -------------------------------------------------------


@pytest.mark.asyncio
async def test_one_statement_loads_each_article_with_its_author(
    db_url, statement_records
):
    Article, Author = _models()
    ArticleRead = Article.dtos()["ArticleRead"]
    AuthorRead = Author.dtos()["AuthorRead"]
    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    async with ferro.engines.session():
        await _articles(Article, Author)
        articles = await Article.select().order_by(lambda article: article.id).all()
        [ada] = await Author.all()
        VALIDATOR_RUNS.clear()
        statement_records.clear()
        rows = await (
            ArticleRead.where(lambda article: article.id > 0)
            .order_by(lambda article: article.id)
            .all()
        )

    [statement] = [record.sql for record in statement_records]
    hello, draft, _ = rows
    assert statement.count("LEFT JOIN") == 1
    assert "JOIN" not in statement.replace("LEFT JOIN", "")
    assert "email" not in statement and "publisher_id" not in statement
    assert "body" not in statement
    assert type(hello) is ArticleRead
    assert type(hello.author) is AuthorRead
    assert list(hello.__dict__) == ["id", "title", "author"]
    assert list(hello.author.__dict__) == ["id", "name", "role"]
    assert hello.author.__pydantic_extra__ is None
    assert hello.author.__pydantic_fields_set__ == {"id", "name", "role"}
    assert type(hello.author.role) is Role
    assert draft.author is None
    authors = [ada, None, ada]
    for row, article, author in zip(rows, articles, authors, strict=True):
        assert row.model_dump() == _oracle(article, author, "python")
        assert row.model_dump(mode="json") == _oracle(article, author, "json")
        assert (
            row.model_dump_json() == to_json(_oracle(article, author, "json")).decode()
        )
    assert VALIDATOR_RUNS == []


@pytest.mark.asyncio
async def test_each_entry_point_loads_the_nested_row_in_one_statement(
    db_url, tmp_path, statement_records
):
    Article, Author = _models()
    ArticleRead = Article.dtos()["ArticleRead"]
    AuthorRead = Author.dtos()["AuthorRead"]
    await ferro.connect(db_url, auto_migrate=True)
    await ferro.connect(
        f"sqlite:{tmp_path / 'archive.db'}?mode=rwc", name="archive", auto_migrate=True
    )
    fetched: dict[str, tuple[list[Any], int]] = {}

    async def counted(name: str, fetch: Any) -> None:
        statement_records.clear()
        got = await fetch
        rows = got if isinstance(got, list) else [got]
        fetched[name] = (rows, len(statement_records))

    async with ferro.engines.session():
        await _articles(Article, Author)
        await counted("get", ArticleRead.get(1))
        await counted("get_or_none", ArticleRead.get_or_none(1))
        await counted("all", ArticleRead.all())
        await counted(
            "first",
            ArticleRead.where(lambda article: article.title == "Hello").first(),
        )
    async with ferro.engines.session("archive"):
        await _articles(Article, Author, using="archive")
        await counted("using", ArticleRead.using("archive").all())

    for name, (rows, statements) in fetched.items():
        assert statements == 1, name
        assert [type(row.author) for row in rows if row.title != "Draft"] == [
            AuthorRead
        ] * len([row for row in rows if row.title != "Draft"]), name
        assert all(row.author.name == "Ada" for row in rows if row.title != "Draft")
    assert [row.author for row in fetched["all"][0]][1] is None


@pytest.mark.asyncio
async def test_count_and_paging_through_a_nesting_reader_count_article_rows(db_url):
    Article, Author = _models()
    ArticleRead = Article.dtos()["ArticleRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        ada = await Author.create(name="Ada")
        for title in ("One", "Two", "Three"):
            await Article.create(title=title, author_id=ada.id)
        counted = await ArticleRead.where(lambda article: article.id > 0).count()
        page = await (
            ArticleRead.where(lambda article: article.id > 0)
            .order_by(lambda article: article.id)
            .after((1,))
            .all()
        )

    assert counted == 3
    assert [(row.id, row.author.id) for row in page] == [(2, 1), (3, 1)]


@pytest.mark.asyncio
async def test_a_nesting_reader_pages_by_a_nested_column(db_url):
    Article, Author = _models()
    ArticleRead = Article.dtos()["ArticleRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        ada = await Author.create(name="Ada")
        bob = await Author.create(name="Bob")
        await Article.create(title="One", author_id=ada.id)
        await Article.create(title="Two", author_id=bob.id)
        await Article.create(title="Three")
        await Article.create(title="Four", author_id=ada.id)
        by_name = (
            ArticleRead.where(lambda article: article.id > 0)
            .order_by(lambda article: article.author.name, nulls="last")
            .order_by(lambda article: article.id)
        )
        first = await by_name.limit(2).all()
        rest = await by_name.after(first[-1]).all()
        earlier = await by_name.before(rest[-1]).all()
        by_key = (
            ArticleRead.where(lambda article: article.id > 0)
            .order_by(lambda article: article.author.id, nulls="last")
            .order_by(lambda article: article.id)
        )
        keyed = await by_key.limit(1).all()
        after_key = await by_key.after(keyed[-1]).all()

    assert [row.id for row in first] == [1, 4]
    assert [row.id for row in rest] == [2, 3]
    assert [row.id for row in earlier] == [1, 4, 2]
    assert by_name.position_of(first[0]) == ("Ada", 1)
    assert by_name.position_of(rest[-1]) == (None, 3)
    assert by_key.position_of(keyed[-1]) == (1, 1)
    assert [row.id for row in after_key] == [4, 2, 3]


@pytest.mark.parametrize(
    ("name", "fix"),
    [
        ("0", None),
        ("0.1", None),
        ("title.x", None),
        ("author.name", "order_by(lambda article: article.author.name)"),
        (
            "author.publisher.name",
            "order_by(lambda article: article.author.publisher.name)",
        ),
    ],
    ids=["nested-key-alias", "nested-column-alias", "column", "nested", "two-hops"],
)
def test_order_by_refuses_a_dotted_or_internal_name_and_lists_no_alias(name, fix):
    Article, _ = _models()
    ArticleRead = Article.dtos()["ArticleRead"]
    query = ArticleRead.where(lambda article: article.id > 0)

    with pytest.raises(AttributeError) as refused:
        query.order_by(name)

    message = str(refused.value)
    assert message.endswith(
        "On this projected query, output field names also sort: id, title."
        + (
            ""
            if fix is None
            else f" A related column sorts only through a lambda: {fix}."
        )
    )
    assert "0.0" not in message


def _keyless() -> Any:
    """`Essay` nesting `Writer` as `WriterCard`, which lists `name` and not the key."""

    class Writer(Model):
        __ferro_dtos__ = {"WriterCard": Read(lambda writer: (writer.name,))}

        id: int | None = Field(default=None, primary_key=True)
        name: str
        token: SecretStr

    class Essay(Model):
        __ferro_dtos__ = {
            "EssayRead": Read(
                lambda essay: (essay.title,), nested={"writer": "WriterCard"}
            )
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str
        writer_id: int | None = Field(default=None, foreign_key=Writer)

        writer: Relation[Writer | None] = Forward("writer_id")

    return Essay, Writer


@pytest.mark.asyncio
async def test_a_nested_reader_that_lists_no_key_never_selects_it(db_url):
    Essay, Writer = _keyless()
    EssayRead = Essay.dtos()["EssayRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        ada = await Writer.create(name="Ada", token=SecretStr("ada-token"))
        await Essay.create(title="Signed", writer_id=ada.id)
        await Essay.create(title="Unsigned")
        query = EssayRead.where(lambda essay: essay.id > 0).order_by(
            lambda essay: essay.id
        )
        sql = (await query.all.sql()).sql
        rows = await query.all()

    select_list = sql.partition(" FROM ")[0]
    assert '"j1_writer"."id"' in select_list
    assert '"j1_writer"."id" AS' not in select_list
    assert [row.model_dump() for row in rows] == [
        {"title": "Signed", "writer": {"name": "Ada"}},
        {"title": "Unsigned", "writer": None},
    ]


@pytest.mark.asyncio
async def test_a_lambda_filters_and_sorts_by_a_nested_column_no_reader_lists(db_url):
    Essay, Writer = _keyless()
    EssayRead = Essay.dtos()["EssayRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        ada = await Writer.create(name="Ada", token=SecretStr("b-token"))
        bob = await Writer.create(name="Bob", token=SecretStr("a-token"))
        await Essay.create(title="By Ada", writer_id=ada.id)
        await Essay.create(title="By Bob", writer_id=bob.id)
        query = EssayRead.where(
            lambda essay: essay.writer.token != SecretStr("none")
        ).order_by(lambda essay: essay.writer.token)
        sql = (await query.all.sql()).sql
        rows = await query.all()

    select_list, _, rest = sql.partition(" FROM ")
    assert '"token"' not in select_list and '"token"' in rest
    assert [row.model_dump() for row in rows] == [
        {"title": "By Bob", "writer": {"name": "Bob"}},
        {"title": "By Ada", "writer": {"name": "Ada"}},
    ]


def _long_names() -> Any:
    """`Invoice` nesting `Contact` under a relation and column 65 bytes long together."""

    class Contact(Model):
        __ferro_dtos__ = {
            "ContactRead": Read(
                lambda contact: (
                    contact.id,
                    contact.preferred_communication_channel_type,
                )
            )
        }

        id: int | None = Field(default=None, primary_key=True)
        preferred_communication_channel_type: str

    class Invoice(Model):
        __ferro_dtos__ = {
            "InvoiceRead": Read(
                lambda invoice: (invoice.id,),
                nested={"organization_billing_contact": "ContactRead"},
            )
        }

        id: int | None = Field(default=None, primary_key=True)
        organization_billing_contact_id: int | None = Field(
            default=None, foreign_key=Contact
        )

        organization_billing_contact: Relation[Contact | None] = Forward(
            "organization_billing_contact_id"
        )

    return Invoice, Contact


@pytest.mark.asyncio
async def test_a_nested_column_whose_relation_and_name_pass_63_bytes_reads_back(
    db_url,
):
    Invoice, Contact = _long_names()
    InvoiceRead = Invoice.dtos()["InvoiceRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        email = await Contact.create(preferred_communication_channel_type="email")
        phone = await Contact.create(preferred_communication_channel_type="phone")
        await Invoice.create(organization_billing_contact_id=phone.id)
        await Invoice.create(organization_billing_contact_id=email.id)
        await Invoice.create()
        got = await InvoiceRead.get(1)
        every = await InvoiceRead.all()
        by_channel = (
            InvoiceRead.where(lambda invoice: invoice.id > 0)
            .order_by(
                lambda invoice: (
                    invoice.organization_billing_contact.preferred_communication_channel_type
                ),
                nulls="last",
            )
            .order_by(lambda invoice: invoice.id)
        )
        page = await by_channel.limit(1).all()
        rest = await by_channel.after(page[-1]).all()

    def channel(row: Any) -> str | None:
        contact = row.organization_billing_contact
        return None if contact is None else contact.preferred_communication_channel_type

    assert channel(got) == "phone"
    assert [(row.id, channel(row)) for row in every] == [
        (1, "phone"),
        (2, "email"),
        (3, None),
    ]
    assert [row.id for row in page] == [2]
    assert [(row.id, channel(row)) for row in rest] == [(1, "phone"), (3, None)]


@pytest.mark.parametrize(
    ("order_key", "fix"),
    [
        (
            lambda article: article.author.email,
            "ArticleRead nests article.author as AuthorRead, which does not "
            "list email. Fix it: list author.email in AuthorRead's Read lambda",
        ),
        (
            lambda article: article.author.publisher.name,
            "ArticleRead does not nest article.author.publisher. Fix it: order "
            "by a column ArticleRead lists or nests",
        ),
    ],
    ids=["unlisted-nested-column", "unnested-path"],
)
def test_a_reader_row_that_cannot_reach_an_order_key_names_the_fix(order_key, fix):
    Article, Author = _models()
    ArticleRead = Article.dtos()["ArticleRead"]
    row = ArticleRead.model_construct(
        id=1, title="One", author=Author.dtos()["AuthorRead"].model_construct(id=1)
    )
    query = (
        ArticleRead.where(lambda article: article.id > 0)
        .order_by(order_key)
        .order_by(lambda article: article.id)
    )

    with pytest.raises(ValueError) as refused:
        query.position_of(row)

    assert fix in str(refused.value)
    assert "or pass the position tuple to after() or before()" in str(refused.value)


@pytest.mark.asyncio
async def test_a_nested_row_is_not_the_identity_maps_instance(db_url):
    Article, Author = _models()
    ArticleRead = Article.dtos()["ArticleRead"]
    await ferro.connect(db_url, auto_migrate=True, identity_map=True)
    async with ferro.engines.session():
        await _articles(Article, Author)
        ada = await Author.get(1)
        row = await ArticleRead.get(1)

    assert row.author is not ada
    assert type(row.author) is not Author
    assert (ada.id, ada.name, ada.email, ada.role) == (
        1,
        "Ada",
        "ada@example.com",
        Role.ADMIN,
    )


# -- the reader's fields ------------------------------------------------------------


@pytest.mark.parametrize("nullable", [True, False], ids=["nullable", "not-null"])
def test_the_nested_field_is_typed_by_the_foreign_key(nullable):
    Article, Author = _models(nullable=nullable)
    AuthorRead = Author.dtos()["AuthorRead"]
    made = create_dto(
        "ArticleMade",
        Article,
        Read(
            lambda article: (article.title, article.id), nested={"author": "AuthorRead"}
        ),
    )

    for reader in (Article.dtos()["ArticleRead"], made):
        schema = reader.model_json_schema()
        reference = {"$ref": "#/$defs/AuthorRead"}
        assert list(reader.model_fields) == ["id", "title", "author"]
        assert reader.model_fields["author"].is_required()
        assert "author" in schema["required"]
        if nullable:
            assert reader.model_fields["author"].annotation == AuthorRead | None
            assert schema["properties"]["author"]["anyOf"] == [
                reference,
                {"type": "null"},
            ]
        else:
            assert reader.model_fields["author"].annotation is AuthorRead
            assert schema["properties"]["author"] == reference
        assert reader.__ferro_nested__ == {"author": AuthorRead}
        assert reader.__ferro_dto__.nested == {"author": "AuthorRead"}
        assert reader.dto_columns == ("id", "title")
    assert issubclass(AuthorRead, ModelReader)
    assert AuthorRead.model_fields["id"].annotation is int
    assert Author.dtos()["AuthorCard"].__ferro_nested__ == {}


@pytest.mark.asyncio
async def test_a_reader_nests_an_earlier_reader_of_its_own_model(db_url):
    class Note(Model):
        __ferro_dtos__ = {
            "NoteCard": Read(lambda note: (note.id, note.text)),
            "NoteWithParent": Read(
                lambda note: (note.id, note.text), nested={"parent": "NoteCard"}
            ),
        }

        id: int | None = Field(default=None, primary_key=True)
        text: str
        parent_id: int | None = Field(default=None, foreign_key="Note")

        parent: Relation["Note | None"] = Forward("parent_id")

    NoteWithParent = Note.dtos()["NoteWithParent"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        first = await Note.create(text="first")
        await Note.create(text="reply", parent_id=first.id)
        rows = await NoteWithParent.where(lambda note: note.id > 0).all()

    assert NoteWithParent.__ferro_nested__ == {"parent": Note.dtos()["NoteCard"]}
    assert sorted((row.model_dump() for row in rows), key=lambda row: row["id"]) == [
        {"id": 1, "text": "first", "parent": None},
        {"id": 2, "text": "reply", "parent": {"id": 1, "text": "first"}},
    ]


# -- what nested= may hold ----------------------------------------------------------

_READS = "'AuthorRead' or 'AuthorCard'"
_REFUSED_NESTING = [
    ("unknown", {"editor": "AuthorRead"}, "article.editor", "key nested= by one of its forward relations, article.author"),
    ("reverse", {"comments": "CommentRead"}, "article.comments", "leave article.comments out of nested=: a list of related rows is not loaded beside its owner; read those rows through a reader of Comment"),
    ("many-to-many", {"tags": "TagRead"}, "article.tags", "leave article.tags out of nested=: a list of related rows is not loaded beside its owner; read those rows through a reader of Tag"),
    ("wrong-model", {"author": "ArticleRead"}, "article.author", f"name one of Author's read DTOs, {_READS}"),
    ("write", {"author": "AuthorWrite"}, "article.author", f"name one of Author's read DTOs, {_READS}"),
    ("nests", {"author": "AuthorWithPublisher"}, "article.author", f"nesting is one level deep: name a read DTO of Author without nested=, {_READS}"),
    ("class-value", {"author": "<AuthorRead class>"}, "article.author", 'nested={"author": "AuthorRead"}'),
    ("not-a-mapping", ["author"], "article.author", 'nested={"author": "AuthorRead"}'),
]  # fmt: skip


def _nesting(nested: Any, row: str = "article") -> Read:
    return Read(eval(f"lambda {row}: ({row}.id,)"), nested=nested)


@pytest.mark.parametrize(
    ("nested", "relation", "fix"),
    [case[1:] for case in _REFUSED_NESTING],
    ids=[case[0] for case in _REFUSED_NESTING],
)
def test_a_refused_nesting_names_where_the_relation_and_the_fix(nested, relation, fix):
    Author, Tag = _related()
    if nested == {"author": "<AuthorRead class>"}:
        nested = {"author": Author.dtos()["AuthorRead"]}

    before = REGISTRY.snapshot()
    with pytest.raises(TypeError) as declared:
        _article(Author, Tag, {"ArticleDto": _nesting(nested)})
    assert REGISTRY.snapshot() == before
    message = str(declared.value)
    assert message.startswith("Article.__ferro_dtos__['ArticleDto'] ")
    assert relation in message
    assert fix in message

    Article = _article(Author, Tag, _NO_DTOS)
    before = REGISTRY.snapshot()
    with pytest.raises(TypeError) as made:
        create_dto("ArticleMade", Article, _nesting(nested, row="post"))
    assert REGISTRY.snapshot() == before
    message = str(made.value)
    assert message.startswith("create_dto('ArticleMade', Article, ...) ")
    assert relation.replace("article.", "post.") in message
    assert fix.replace("article.", "post.") in message


def test_a_nesting_of_a_model_with_no_read_dto_names_the_line_to_add():
    class Author(Model):
        id: int | None = Field(default=None, primary_key=True)

    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        author_id: int | None = Field(default=None, foreign_key=Author)

        author: Relation[Author | None] = Forward("author_id")

    with pytest.raises(TypeError) as refused:
        create_dto("ArticleMade", Article, _nesting({"author": "AuthorRead"}))

    assert str(refused.value) == (
        "create_dto('ArticleMade', Article, ...) nests article.author as "
        "'AuthorRead', which is not a read DTO of Author, and Author declares "
        'none: add the line "AuthorRead": Read(lambda author: (author.id,)) to '
        "Author.__ferro_dtos__"
    )


def test_a_model_with_no_forward_relation_names_how_to_declare_one():
    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)

    with pytest.raises(TypeError) as refused:
        create_dto("ArticleMade", Article, _nesting({"author": "AuthorRead"}))

    assert str(refused.value).startswith(
        "create_dto('ArticleMade', Article, ...) nests article.author, which is "
        "not a relation of Article: Article declares no forward relation; declare "
        "one with Forward(), or leave nested= out"
    )


def test_a_nesting_of_a_model_not_defined_yet_names_the_import():
    class Article(Model):
        id: int | None = Field(default=None, primary_key=True)
        editor_id: int | None = Field(default=None, foreign_key="Editor")

        editor: Relation["Editor | None"] = Forward("editor_id")  # noqa: F821

    with pytest.raises(TypeError) as refused:
        create_dto("ArticleMade", Article, _nesting({"editor": "EditorRead"}))

    assert str(refused.value) == (
        "create_dto('ArticleMade', Article, ...) nests article.editor, which "
        "reaches Editor, a model that is not defined yet: import the module "
        "that defines Editor before the DTO is made"
    )

    before = REGISTRY.snapshot()
    with pytest.raises(TypeError) as declared:

        class Story(Model):
            __ferro_dtos__ = {"StoryRead": _nesting({"editor": "EditorRead"}, "story")}

            id: int | None = Field(default=None, primary_key=True)
            editor_id: int | None = Field(default=None, foreign_key="Editor")

            editor: Relation["Editor | None"] = Forward("editor_id")  # noqa: F821

    assert REGISTRY.snapshot() == before
    assert str(declared.value) == (
        "Story.__ferro_dtos__['StoryRead'] nests story.editor, which reaches "
        "Editor, a model that is not defined yet: import the module that "
        "defines Editor before the DTO is made"
    )


def test_listing_a_forward_relation_in_a_read_names_the_nesting():
    Article, _ = _models(_NO_DTOS)

    with pytest.raises(TypeError) as read:
        create_dto("ArticleMade", Article, Read(lambda article: (article.author,)))
    with pytest.raises(TypeError) as write:
        create_dto("ArticleMade", Article, Write(lambda article: (article.author,)))

    assert str(read.value) == (
        "create_dto('ArticleMade', Article, ...) lists article.author, a "
        "relation, not a column of Article: list article.author_id, or nest it "
        'with nested={"author": "AuthorRead"} (Author\'s read DTOs: '
        "'AuthorRead' or 'AuthorCard')"
    )
    assert str(write.value) == (
        "create_dto('ArticleMade', Article, ...) lists article.author, a "
        "relation, not a column of Article: list its foreign-key column "
        "article.author_id instead"
    )


# -- the one check of a nested reader field -----------------------------------------


def test_nested_reader_refusal_checks_the_model_and_the_optional_type():
    Article, Author = _models()
    AuthorRead = Author.dtos()["AuthorRead"]
    ArticleRead = Article.dtos()["ArticleRead"]

    wrong = nested_reader_refusal(
        Article, "author", ArticleRead, optional=True, where="ArticleCard.author"
    )
    required = nested_reader_refusal(
        Article, "author", AuthorRead, optional=False, where="ArticleCard.author"
    )
    matching = nested_reader_refusal(
        Article, "author", AuthorRead, optional=True, where="ArticleCard.author"
    )

    assert wrong is not None
    assert wrong.startswith("ArticleCard.author ")
    assert "article.author" in wrong
    assert "`author: <a reader of Author> | None`" in wrong
    assert required is not None
    assert required.startswith("ArticleCard.author ")
    assert "`author: AuthorRead | None`" in required
    assert matching is None


def test_nested_reader_refusal_reads_a_declared_readers_model_from_its_binding():
    Article, Author = _models()

    class AuthorDeclared(ModelReader[Author]):
        id: int
        name: str

    class ArticleDeclared(ModelReader[Article]):
        id: int

    def check(reader: Any) -> str | None:
        return nested_reader_refusal(
            Article, "author", reader, optional=True, where="ArticleCard.author"
        )

    assert check(AuthorDeclared) is None
    wrong = check(ArticleDeclared)
    assert wrong is not None and "`author: <a reader of Author> | None`" in wrong
    not_a_reader = check(Author)
    assert not_a_reader is not None and "<a reader of Author>" in not_a_reader
