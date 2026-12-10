"""A nesting reader refuses a set foreign key whose row this connection cannot see.

A nested field reads `None` only when the key itself is null. A key that is
set but finds no row, because the row was deleted or row security hides it,
fails the whole fetch with a `DataError` that names the field, the outer row's
key when the reader lists it, both causes and the three fixes, and never the
hidden row's key.
"""

import sqlite3
from typing import Any, ClassVar
from urllib.parse import quote, urlparse, urlunparse

import pytest

import ferro
from ferro import (
    DataError,
    Field,
    Forward,
    Model,
    ModelReader,
    Read,
    Relation,
    RowPolicy,
    RowSecurity,
)
from ferro.raw import execute, fetch_one

# The hidden row's key: distinctive, so a message that leaks it is caught.
HIDDEN = 7340

UNSEEN = (
    "CommentRead.author: comment 2 sets author_id, but this connection found no "
    "User row with that key: the row was deleted, or row security hides it from "
    "this connection. Restore the row or this connection's access to it, or stop "
    "nesting author in CommentRead."
)


def _models(*, policed: bool = False) -> Any:
    """`Comment` over a non-null `author_id`, nesting `author` as `UserCard`.

    `policed` gives `User` a row policy: a session sees only its own user row.
    """
    class User(Model):
        __ferro_dtos__ = {"UserCard": Read(lambda user: (user.id, user.name))}

        id: int | None = Field(default=None, primary_key=True)
        name: str

        if policed:
            __ferro_rls__: ClassVar = RowSecurity(
                RowPolicy(column="id", setting="app.user_id")
            )

    class Comment(Model):
        __ferro_dtos__ = {
            "CommentRead": Read(
                lambda comment: (comment.id, comment.body),
                nested={"author": "UserCard"},
            )
        }

        id: int | None = Field(default=None, primary_key=True)
        body: str
        author_id: int = Field(foreign_key=User)

        author: Relation[User] = Forward("author_id")

    return Comment, User


def _sqlite_path(db_url: str) -> str:
    return db_url.removeprefix("sqlite:").split("?", 1)[0]


def _insert(db_url: str, statement: str, *values: Any) -> None:
    """Write a row through stdlib `sqlite3`, whose foreign keys are off."""
    with sqlite3.connect(_sqlite_path(db_url)) as raw:
        raw.execute(statement, values)


async def _ghost_comment(db_url: str, User: Any) -> None:
    """Ada is user 5; comment 1 is hers and comment 2 names a user nobody saved."""
    async with ferro.engines.session():
        await User.create(id=5, name="ada")
    _insert(db_url, "INSERT INTO comment (id, body, author_id) VALUES (1, 'by ada', 5)")
    _insert(
        db_url,
        "INSERT INTO comment (id, body, author_id) VALUES (2, 'by ghost', ?)",
        HIDDEN,
    )


# -- every reader read refuses ------------------------------------------------------


@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_every_reader_read_refuses_a_key_whose_row_is_missing(db_url, tmp_path):
    Comment, User = _models()
    CommentRead = Comment.dtos()["CommentRead"]
    await ferro.connect(db_url, auto_migrate=True)
    archive = f"sqlite:{tmp_path / 'archive.db'}?mode=rwc"
    await ferro.connect(archive, name="archive", auto_migrate=True)
    await _ghost_comment(db_url, User)
    _insert(
        archive,
        "INSERT INTO comment (id, body, author_id) VALUES (2, 'by ghost', ?)",
        HIDDEN,
    )

    reads = {
        "get": lambda: CommentRead.get(2),
        "get_or_none": lambda: CommentRead.get_or_none(2),
        "all": lambda: CommentRead.all(),
        "where().all": lambda: CommentRead.where(lambda comment: comment.id >= 1).all(),
        "where().first": lambda: (
            CommentRead.where(lambda comment: comment.id == 2).first()
        ),
    }
    async with ferro.engines.session():
        for name, read in reads.items():
            with pytest.raises(DataError) as refused:
                await read()
            assert str(refused.value) == UNSEEN, name
        assert (await CommentRead.get(1)).author.name == "ada"
    async with ferro.engines.session("archive"):
        with pytest.raises(DataError) as refused:
            await CommentRead.using("archive").all()
        assert str(refused.value) == UNSEEN


# -- a nullable key -----------------------------------------------------------------


@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_a_set_nullable_key_with_no_row_refuses_and_a_null_one_reads_none(
    db_url,
):
    class Author(Model):
        __ferro_dtos__ = {"AuthorCard": Read(lambda author: (author.id, author.name))}

        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Article(Model):
        __ferro_dtos__ = {
            "ArticleRead": Read(
                lambda article: (article.id, article.title),
                nested={"author": "AuthorCard"},
            )
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str
        author_id: int | None = Field(default=None, foreign_key=Author)

        author: Relation[Author | None] = Forward("author_id")

    ArticleRead = Article.dtos()["ArticleRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await Article.create(id=1, title="Unsigned")
    _insert(
        db_url,
        "INSERT INTO article (id, title, author_id) VALUES (2, 'Lost', ?)",
        HIDDEN,
    )

    async with ferro.engines.session():
        assert (await ArticleRead.get(1)).author is None
        with pytest.raises(DataError) as refused:
            await ArticleRead.all()

    assert str(refused.value) == (
        "ArticleRead.author: article 2 sets author_id, but this connection found "
        "no Author row with that key: the row was deleted, or row security hides "
        "it from this connection. Restore the row or this connection's access to "
        "it, or stop nesting author in ArticleRead."
    )


# -- a reader that lists no key of its own ------------------------------------------


@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_a_reader_that_lists_no_key_names_no_key_for_the_outer_row(db_url):
    class Writer(Model):
        __ferro_dtos__ = {"WriterCard": Read(lambda writer: (writer.name,))}

        id: int | None = Field(default=None, primary_key=True)
        name: str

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

    EssayRead = Essay.dtos()["EssayRead"]
    await ferro.connect(db_url, auto_migrate=True)
    _insert(
        db_url,
        "INSERT INTO essay (id, title, writer_id) VALUES (2, 'Lost', ?)",
        HIDDEN,
    )

    async with ferro.engines.session():
        with pytest.raises(DataError) as refused:
            await EssayRead.all()

    assert str(refused.value) == (
        "EssayRead.writer: a fetched essay sets writer_id, but this connection "
        "found no Writer row with that key: the row was deleted, or row security "
        "hides it from this connection. Restore the row or this connection's "
        "access to it, or stop nesting writer in EssayRead."
    )


# -- a declared reader --------------------------------------------------------------


@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_a_declared_reader_refuses_as_the_made_reader_does(db_url):
    Comment, User = _models()
    UserCard = User.dtos()["UserCard"]

    class CommentCard(ModelReader[Comment]):
        id: int
        body: str
        author: UserCard  # ty: ignore[invalid-type-form]

    await ferro.connect(db_url, auto_migrate=True)
    await _ghost_comment(db_url, User)

    async with ferro.engines.session():
        with pytest.raises(DataError) as refused:
            await CommentCard.where(lambda comment: comment.id >= 1).all()

    assert str(refused.value) == UNSEEN.replace("CommentRead", "CommentCard")


# -- the statement ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("nullable", [True, False])
async def test_only_a_nullable_key_selects_whether_it_is_set(db_url, nullable):
    class Author(Model):
        __ferro_dtos__ = {"AuthorCard": Read(lambda author: (author.name,))}

        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Article(Model):
        __ferro_dtos__ = {
            "ArticleRead": Read(
                lambda article: (article.title,), nested={"author": "AuthorCard"}
            )
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str
        if nullable:
            author_id: int | None = Field(default=None, foreign_key=Author)

            author: Relation[Author | None] = Forward("author_id")
        else:
            author_id: int = Field(foreign_key=Author)

            author: Relation[Author] = Forward("author_id")

    ArticleRead = Article.dtos()["ArticleRead"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        sql = (await ArticleRead.where(lambda article: article.id > 0).all.sql()).sql

    select_list = sql.partition(" FROM ")[0]
    assert '"article"."author_id" AS' not in select_list
    if nullable:
        assert '"article"."author_id" IS NOT NULL' in select_list
    else:
        assert '"article"."author_id"' not in select_list


# -- Postgres row security ----------------------------------------------------------

PASSWORD = "ferro-unseen-row-pw"


def _role_url(db_url: str, role: str) -> str:
    parsed = urlparse(db_url)
    netloc = f"{quote(role, safe='')}:{quote(PASSWORD, safe='')}@{parsed.hostname}"
    if parsed.port:
        netloc += f":{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_row_security_hiding_the_related_row_refuses_the_fetch(db_url, pg_role):
    Comment, User = _models(policed=True)
    CommentRead = Comment.dtos()["CommentRead"]
    role = pg_role("unseen")
    await ferro.connect(db_url, auto_migrate=True)
    try:
        async with ferro.engines.session():
            await User.create(id=5, name="ada")
            await User.create(id=HIDDEN, name="grace")
            await Comment.create(id=1, body="by ada", author_id=5)
            await Comment.create(id=2, body="by grace", author_id=HIDDEN)
            schema = (await fetch_one("SELECT current_schema() AS s"))["s"]
            await execute(
                f"CREATE ROLE \"{role}\" LOGIN NOSUPERUSER PASSWORD '{PASSWORD}'"
            )
            await execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
            await execute(f'GRANT SELECT ON "user", "comment" TO "{role}"')
        await ferro.connect(_role_url(db_url, role), name="app")

        async with ferro.engines.session("app", settings={"app.user_id": "5"}):
            assert [user.id for user in await User.all()] == [5]
            with pytest.raises(DataError) as refused:
                await (
                    CommentRead.where(lambda comment: comment.id >= 1)
                    .order_by(lambda comment: comment.id)
                    .all()
                )
    finally:
        async with ferro.engines.session():
            await execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE usename = $1 AND pid <> pg_backend_pid()",
                role,
            )
            await execute(f'DROP OWNED BY "{role}"')
            await execute(f'DROP ROLE IF EXISTS "{role}"')

    assert str(refused.value) == UNSEEN
    assert str(HIDDEN) not in str(refused.value)
