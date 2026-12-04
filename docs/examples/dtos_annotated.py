# ruff: noqa: E402 - the models come first, as the docs page shows them
"""Runnable companion to the DTOs guide (docs/pages/guide/dtos.md).

The models below are ``blog/models.py`` of a throwaway project. ``main()``
writes them there, runs ``ferro dto sync`` and ``ferro dto check``, and holds
the file sync wrote to ``GENERATED``, byte for byte, so the page shows the
file as sync writes it. The DTO classes are also written out in this script,
as sync writes them, and ``main()`` checks that their source is in that file.
``demo()`` then builds a write, a read and an update DTO from those classes,
patches a row and saves it, on SQLite in memory. It cannot import the
generated module instead: that module imports the models again as
``blog.models``, and Ferro refuses two models over one table.
"""

# --8<-- [start:models]
from typing import Annotated

from pydantic import BeforeValidator

from ferro import Field, Forward, Model, Read, Relation, Update, Write


class Author(Model):
    __ferro_dtos__ = {
        "AuthorRead": Read(lambda author: (author.id, author.name)),
    }

    id: Annotated[int | None, Field(primary_key=True)] = None
    name: str
    email: Annotated[str, Field(unique=True)]


# --8<-- [start:split-tags]
def split_tags(tags: str | list[str]) -> list[str]:
    return tags.split(",") if isinstance(tags, str) else tags


# --8<-- [end:split-tags]
class Article(Model):
    # --8<-- [start:declaration]
    __ferro_dtos__ = {
        "ArticleRead": Read(
            lambda article: (article.id, article.title, article.summary),
            nested={"author": "AuthorRead"},
        ),
        "ArticleWrite": Write(
            lambda article: (
                article.author_id,
                article.title,
                article.summary,
                article.tags,
            )
        ),
        "ArticleUpdate": Update(lambda article: (article.title, article.summary)),
    }
    # --8<-- [end:declaration]

    id: Annotated[int | None, Field(primary_key=True)] = None
    title: Annotated[str, Field(max_length=120)]
    summary: str | None = None
    author_id: Annotated[int, Field(foreign_key=Author)]
    # --8<-- [start:tags]
    tags: Annotated[
        list[str],
        BeforeValidator(split_tags, json_schema_input_type=str | list[str]),
        Field(max_length=5),
    ] = Field(default_factory=list)
    # --8<-- [end:tags]

    author: Relation[Author] = Forward("author_id")


# --8<-- [end:models]

import asyncio
import inspect
import subprocess
import sys
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from _migrations_project import project
from ferro import connect, engines
from ferro.dto import column, config, nested, read_column, update_column


# The classes `ferro dto sync` writes into blog/models_dtos.py, as it writes
# them; main() holds them to the file it wrote.
class AuthorRead(BaseModel):
    model_config = config(Author, kind="read")
    __ferro_dto__ = (Author, "AuthorRead")

    id: Annotated[int, read_column(Author, "id")]
    name: Annotated[str, read_column(Author, "name")]


class ArticleRead(BaseModel):
    model_config = config(Article, kind="read")
    __ferro_dto__ = (Article, "ArticleRead")

    id: Annotated[int, read_column(Article, "id")]
    title: Annotated[str, read_column(Article, "title")]
    summary: Annotated[str | None, read_column(Article, "summary")]
    author: Annotated["AuthorRead", nested(Article, "author")]


class ArticleWrite(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleWrite")

    author_id: Annotated[int, column(Article, "author_id")]
    title: Annotated[str, column(Article, "title")]
    summary: str | None = column(Article, "summary")
    tags: list[str] = column(Article, "tags")


class ArticleUpdate(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleUpdate")

    title: str | None = update_column(Article, "title")
    summary: str | None = update_column(Article, "summary")


GENERATED = """\
# --8<-- [start:generated]
# Written by `ferro dto sync` from the DTOs declared in blog.models. Do not edit
# this file: change __ferro_dtos__ there and run `ferro dto sync` again.
# fmt: off
# ruff: noqa

from ferro.dto import require_current

# Refuses this file, before it imports a model or builds a class, once sync
# would write any other line of it differently.
require_current("blog.models", "6e518c99c208c6b5")

from blog.models import Article, Author
from ferro.dto import column, config, nested, read_column, update_column
from pydantic import BaseModel
from typing import Annotated


class AuthorRead(BaseModel):
    model_config = config(Author, kind="read")
    __ferro_dto__ = (Author, "AuthorRead")

    id: Annotated[int, read_column(Author, "id")]
    name: Annotated[str, read_column(Author, "name")]


class ArticleRead(BaseModel):
    model_config = config(Article, kind="read")
    __ferro_dto__ = (Article, "ArticleRead")

    id: Annotated[int, read_column(Article, "id")]
    title: Annotated[str, read_column(Article, "title")]
    summary: Annotated[str | None, read_column(Article, "summary")]
    author: Annotated["AuthorRead", nested(Article, "author")]


class ArticleWrite(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleWrite")

    author_id: Annotated[int, column(Article, "author_id")]
    title: Annotated[str, column(Article, "title")]
    summary: str | None = column(Article, "summary")
    tags: list[str] = column(Article, "tags")


class ArticleUpdate(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleUpdate")

    title: str | None = update_column(Article, "title")
    summary: str | None = update_column(Article, "summary")
# --8<-- [end:generated]
"""
GENERATED = "".join(GENERATED.splitlines(keepends=True)[1:-1])


async def demo() -> None:
    await connect("sqlite::memory:", auto_migrate=True)

    async with engines.session():
        ada = await Author.create(name="Ada Lovelace", email="ada@example.com")

        # --8<-- [start:write]
        body = ArticleWrite.model_validate_json(
            '{"author_id": 1, "title": "Notes on the Engine"}'
        )
        article = Article.from_dto(body)
        await article.save()
        assert (article.id, article.summary) == (1, None)
        # --8<-- [end:write]

        # --8<-- [start:input-type]
        body = ArticleWrite.model_validate_json(
            '{"author_id": 1, "title": "On tags", "tags": "engines,history"}'
        )
        tagged = Article.from_dto(body)
        assert body.tags == ["engines", "history"]
        assert tagged.tags == ["engines", "history"]
        schema = ArticleWrite.model_json_schema()["properties"]["tags"]
        assert {"type": "string"} in schema["anyOf"]
        # --8<-- [end:input-type]

        # --8<-- [start:twice]
        def exclaim(text: str) -> str:
            return text + "!"

        class Note(Model):
            __ferro_dtos__ = {"NoteWrite": Write(lambda note: (note.text,))}

            id: Annotated[int | None, Field(primary_key=True)] = None
            text: Annotated[str, AfterValidator(exclaim)] = ""

        class NoteWrite(BaseModel):
            model_config = config(Note, extra="forbid")
            __ferro_dto__ = (Note, "NoteWrite")

            text: str = column(Note, "text")

        try:
            Note.from_dto(NoteWrite(text="hi"))
        except TypeError as error:
            print(f"TypeError: {error}")

        # Fix one: the validator returns its own output unchanged.
        def exclaim_once(text: str) -> str:
            return text if text.endswith("!") else text + "!"

        class Memo(Model):
            __ferro_dtos__ = {"MemoWrite": Write(lambda memo: (memo.text,))}

            id: Annotated[int | None, Field(primary_key=True)] = None
            text: Annotated[str, AfterValidator(exclaim_once)] = ""

        class MemoWrite(BaseModel):
            model_config = config(Memo, extra="forbid")
            __ferro_dto__ = (Memo, "MemoWrite")

            text: str = column(Memo, "text")

        print(Memo.from_dto(MemoWrite(text="hi")).text)

        # Fix two: the rule moves to the model, which no DTO runs.
        class Card(Model):
            __ferro_dtos__ = {"CardWrite": Write(lambda card: (card.text,))}

            id: Annotated[int | None, Field(primary_key=True)] = None
            text: str = ""

            @field_validator("text")
            @classmethod
            def exclaimed(cls, text: str) -> str:
                return exclaim(text)

        class CardWrite(BaseModel):
            model_config = config(Card, extra="forbid")
            __ferro_dto__ = (Card, "CardWrite")

            text: str = column(Card, "text")

        print(Card.from_dto(CardWrite(text="hi")).text)
        # --8<-- [end:twice]

        # --8<-- [start:decorator-refused]
        class Draft(Model):
            __ferro_dtos__ = {"DraftWrite": Write(lambda draft: (draft.tags,))}

            id: Annotated[int | None, Field(primary_key=True)] = None
            tags: list[str] = Field(default_factory=list)

            @field_validator("tags", mode="before", json_schema_input_type=str)
            @classmethod
            def split(cls, tags: str | list[str]) -> list[str]:
                return split_tags(tags)

        try:
            Draft.dtos()
        except TypeError as error:
            print(f"TypeError: {error}")
        # --8<-- [end:decorator-refused]

        # --8<-- [start:write-refused]
        try:
            ArticleWrite.model_validate({"author_id": 1, "title": "Draft", "id": 7})
        except ValidationError as error:
            for problem in error.errors():
                print(problem["loc"], problem["msg"])
        # --8<-- [end:write-refused]

        # --8<-- [start:read]
        article = await (
            Article.where(lambda article: article.id == 1)
            .include(lambda article: article.author)
            .first()
        )
        print(ArticleRead.model_validate(article).model_dump_json())
        # --8<-- [end:read]
        assert article is not None and article.author is ada

        # --8<-- [start:update]
        body = ArticleUpdate.model_validate({"summary": "A first look."})
        assert body.model_fields_set == {"summary"}
        assert body.title is None  # left out: unchanged, not cleared

        try:
            ArticleUpdate.model_validate({"title": None})
        except ValidationError as error:
            print(error)
        # --8<-- [end:update]

        # --8<-- [start:patch]
        sent = article.patch(body)
        assert sent == {"summary"}
        await article.save(only=sent)

        stored = await Article.get(1)
        assert (stored.title, stored.summary) == (
            "Notes on the Engine",
            "A first look.",
        )
        assert article.patch({}) == frozenset()  # nothing sent, nothing to save
        # --8<-- [end:patch]

        # --8<-- [start:cross-field]
        class TripByField(Model):
            id: Annotated[int | None, Field(primary_key=True)] = None
            starts: int = 0
            ends: int = 0

            @field_validator("ends")
            @classmethod
            def ends_after_starts(cls, ends: int, info: ValidationInfo) -> int:
                if ends <= info.data["starts"]:
                    raise ValueError("ends must be after starts")
                return ends

        class TripByModel(Model):
            id: Annotated[int | None, Field(primary_key=True)] = None
            starts: int = 0
            ends: int = 0

            @model_validator(mode="after")
            def ends_after_starts(self) -> "TripByModel":
                if self.ends <= self.starts:
                    raise ValueError("ends must be after starts")
                return self

        trip = TripByField(id=1, starts=3, ends=10)
        trip.patch({"starts": 50})
        print(f"by a field validator: starts={trip.starts}, ends={trip.ends}")
        try:
            TripByModel(id=1, starts=3, ends=10).patch({"starts": 50})
        except ValidationError as error:
            print(
                "by a model validator:",
                error.errors()[0]["msg"].removeprefix("Value error, "),
            )
        # --8<-- [end:cross-field]

        # --8<-- [start:patch-refused]
        try:
            article.patch({"id": 9})
        except TypeError as error:
            print(f"{type(error).__name__}: {error}")
        assert article.id == 1
        # --8<-- [end:patch-refused]

        # --8<-- [start:route]
        async def update_article(article_id: int, body: ArticleUpdate) -> ArticleRead:
            article = await (
                Article.where(lambda article: article.id == article_id)
                .include(lambda article: article.author)
                .first()
            )
            if article is None:
                raise LookupError(f"no article {article_id}")
            sent = article.patch(body)
            if sent:
                await article.save(only=sent)
            return ArticleRead.model_validate(article)

        body = ArticleUpdate.model_validate_json(
            '{"title": "Notes on the Analytical Engine"}'
        )
        updated = await update_article(1, body)
        print(updated.model_dump_json())
        # --8<-- [end:route]

        # --8<-- [start:frozen-refused]
        class Invoice(Model):
            __ferro_dtos__ = {
                "InvoiceUpdate": Update(lambda invoice: (invoice.number, invoice.memo)),
            }

            id: Annotated[int | None, Field(primary_key=True)] = None
            number: Annotated[str, Field(frozen=True)]
            memo: str | None = None

        try:
            Invoice.dtos()
        except TypeError as error:
            print(f"TypeError: {error}")
        # --8<-- [end:frozen-refused]


def main() -> None:
    with project(__file__) as app:
        app.models_after()
        # --8<-- [start:sync]
        print(app.ferro("dto", "sync"), end="")
        # --8<-- [end:sync]
        written = (app.root / "blog" / "models_dtos.py").read_text(encoding="utf-8")
        assert written == GENERATED, written
        classes = (AuthorRead, ArticleRead, ArticleWrite, ArticleUpdate)
        assert "\n\n".join(inspect.getsource(dto) for dto in classes) in GENERATED
        # --8<-- [start:check]
        print(app.ferro("dto", "check"), end="")
        # --8<-- [end:check]

        # summary leaves ArticleUpdate, and nobody runs sync
        models = app.root / "blog" / "models.py"
        listed = "(article.title, article.summary))"
        assert listed in app.region
        models.write_text(app.region.replace(listed, "(article.title,))"))
        # --8<-- [start:stale]
        print(app.ferro("dto", "check", exit_code=3), end="")
        # --8<-- [end:stale]
        # --8<-- [start:stale-import]
        imported = subprocess.run(
            [sys.executable, "-c", "import blog.models_dtos"],
            cwd=app.root,
            capture_output=True,
            text=True,
        )
        refusal = imported.stderr.splitlines()[-1]
        print(refusal.replace(f"{app.root.resolve()}/", ""))  # the project's path
        # --8<-- [end:stale-import]

    asyncio.run(demo())


if __name__ == "__main__":
    main()
