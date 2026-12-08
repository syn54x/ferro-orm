"""Runnable companion to the DTOs guide (docs/pages/guide/dtos.md).

Authors write articles. Each model lists its DTOs, three more are declared as
classes, and every section's block is a range of ``main()``, in page order, so
later sections read the rows earlier ones added. The route scripts
``dtos_fastapi.py`` and ``dtos_litestar.py`` import the models and classes from
here, so importing this module only declares them.
"""

import asyncio
import hashlib
import json
import secrets
from typing import Annotated

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from ferro import connect, engines

# --8<-- [start:models]
from ferro import (
    Field,
    Forward,
    Model,
    ModelInput,
    ModelReader,
    ModelUpdate,
    Read,
    Relation,
    Update,
    Write,
)


class Author(Model):
    __ferro_dtos__ = {
        "AuthorCard": Read(lambda author: (author.id, author.name)),
        "AuthorCreate": Write(lambda author: (author.name, author.email)),
    }

    id: Annotated[int | None, Field(primary_key=True)] = None
    name: str
    email: Annotated[str, Field(unique=True)]
    password_hash: str = ""


class Article(Model):
    __ferro_dtos__ = {
        "ArticleRead": Read(lambda article: (article.id, article.title, article.body)),
        "ArticleWithAuthor": Read(
            lambda article: (article.id, article.title), nested={"author": "AuthorCard"}
        ),
        "ArticleUpdate": Update(
            lambda article: (article.title, article.summary, article.is_draft)
        ),
    }

    id: Annotated[int | None, Field(primary_key=True)] = None
    title: Annotated[str, Field(max_length=120)]
    summary: str | None = None
    body: str
    is_draft: bool = True
    author_id: Annotated[int | None, Field(foreign_key=Author)] = None

    author: Relation[Author | None] = Forward("author_id")


# --8<-- [end:models]


# --8<-- [start:declared]
class ArticleCard(ModelReader[Article]):
    id: int
    title: str


class ArticleCreate(ModelInput[Article]):
    title: str
    body: str


class ArticleEdit(ModelUpdate[Article]):
    title: str
    is_draft: bool


# --8<-- [end:declared]


def refused(error: Exception) -> None:
    """Print an error as a traceback's last line shows it, its notes below."""
    print(f"{type(error).__name__}: {error}")
    for note in getattr(error, "__notes__", ()):
        print(note)


async def main() -> None:
    # --8<-- [start:session]
    await connect("sqlite::memory:", auto_migrate=True)

    async with engines.session():
        ada = await Author.create(name="Ada Lovelace", email="ada@example.com")
        grace = await Author.create(name="Grace Hopper", email="grace@example.com")
        await Article.bulk_create(
            [
                Article(
                    title="Notes on the Analytical Engine",
                    body="The engine weaves algebraic patterns.",
                    is_draft=False,
                    author_id=ada.id,
                ),
                Article(
                    title="The Education of a Computer",
                    body="A computer can be taught to write its own programs.",
                    is_draft=False,
                    author_id=grace.id,
                ),
                Article(
                    title="Sketch of a Difference Engine",
                    body="Tables of numbers computed by machine.",
                    author_id=ada.id,
                ),
                Article(
                    title="An Unsigned Letter",
                    body="No one has claimed this letter yet.",
                    is_draft=False,
                ),
            ]
        )

        article_read = Article.dtos()["ArticleRead"]
        print(await article_read.get(1))
        # --8<-- [end:session]

        # --8<-- [start:dtos]
        from ferro import create_dto

        print(sorted(Article.dtos()))

        article_titles = create_dto(
            "ArticleTitles", Article, Read(lambda article: (article.id, article.title))
        )
        print(article_titles.dto_columns)
        # --8<-- [end:dtos]
        assert "ArticleCard" not in Article.dtos()

        # --8<-- [start:facts]
        for dto in (ArticleCard, Article.dtos()["ArticleUpdate"]):
            print(dto.dto_name, dto.dto_kind, dto.dto_model.__name__, dto.dto_columns)
        # --8<-- [end:facts]
        assert ArticleCard.dto_columns == ("id", "title")
        assert ArticleCreate.dto_columns == ("title", "body")

        # --8<-- [start:reader-settings]
        try:

            class ArticleTeaserCard(ModelReader[Article]):
                model_config = ConfigDict(str_strip_whitespace=True)

                id: int
                title: str

        except TypeError as error:
            refused(error)
        # --8<-- [end:reader-settings]

        # --8<-- [start:update-key]
        try:
            create_dto(
                "ArticleFix",
                Article,
                Update(lambda article: (article.id, article.title)),
            )
        except TypeError as error:
            refused(error)
        # --8<-- [end:update-key]

        # --8<-- [start:read]
        published = await article_read.where(
            lambda article: article.is_draft == False
        ).all()
        print(published[-1])
        # --8<-- [end:read]
        assert [row.id for row in published] == [1, 2, 4]
        assert all(
            set(row.model_dump()) == {"id", "title", "body"} for row in published
        )

        # --8<-- [start:read-only]
        try:
            await published[0].save()
        except TypeError as error:
            refused(error)
        # --8<-- [end:read-only]

        # --8<-- [start:nested]
        article_with_author = Article.dtos()["ArticleWithAuthor"]

        for row in await article_with_author.where(
            lambda article: article.is_draft == False
        ).all():
            print(row)
        # --8<-- [end:nested]

        # --8<-- [start:paging]
        by_id = article_read.where(lambda article: article.is_draft == False).order_by(
            lambda article: article.id
        )
        page = await by_id.limit(2).all()
        next_page = await by_id.after(page[-1]).all()
        print([row.id for row in page], [row.id for row in next_page])
        # --8<-- [end:paging]
        assert [row.id for row in page + next_page] == [1, 2, 4]

        # --8<-- [start:nested-paging]
        by_author = (
            article_with_author.where(lambda article: article.is_draft == False)
            .order_by(lambda article: article.author.name)
            .order_by(lambda article: article.id)
        )
        page = await by_author.limit(2).all()
        next_page = await by_author.after(page[-1]).all()
        print([row.id for row in page], [row.id for row in next_page])
        # --8<-- [end:nested-paging]
        assert [row.id for row in page + next_page] == [1, 2, 4]

        # --8<-- [start:declared-read]
        async def published() -> list[ArticleCard]:
            return await ArticleCard.where(
                lambda article: article.is_draft == False
            ).all()

        print(await published())
        # --8<-- [end:declared-read]
        # What a route's return annotation does with the rows: FastAPI checks them
        # against it, and Pydantic passes each instance through as it is.
        cards = await ArticleCard.all()
        checked = TypeAdapter(list[ArticleCard]).validate_python(cards)
        assert all(kept is card for kept, card in zip(checked, cards, strict=True))

        # --8<-- [start:create]
        raw = b'{"title": "On Computable Numbers", "body": "A number is computable if..."}'
        body = TypeAdapter(ArticleCreate).validate_json(raw)
        print(dict(body))

        article = body.create_instance(author_id=ada.id)
        await article.save()
        print(article.id, article.title, article.author_id)
        # --8<-- [end:create]
        assert article == Article(id=article.id, **json.loads(raw), author_id=ada.id)

        # --8<-- [start:extra-key]
        sent = {"title": "Draft", "body": "Text", "is_admin": True}
        try:
            ArticleCreate(**sent)
        except ValidationError as error:
            refused(error)
        # --8<-- [end:extra-key]

        # --8<-- [start:attribute]
        try:
            body.title
        except AttributeError as error:
            refused(error)
        print(body["title"])
        # --8<-- [end:attribute]

        # --8<-- [start:model-refusal]
        long_title = TypeAdapter(ArticleCreate).validate_json(
            json.dumps({"title": "A" * 121, "body": "Too long a title."})
        )
        try:
            long_title.create_instance()
        except ValidationError as error:
            refused(error)
        # --8<-- [end:model-refusal]

        # --8<-- [start:update]
        article_update = Article.dtos()["ArticleUpdate"]

        row = await Article.get(3)
        body = TypeAdapter(article_update).validate_json(
            b'{"summary": null, "is_draft": false}'
        )
        changed = body.update_instance(row)
        await row.save(only=changed)
        print(sorted(changed), row.is_draft)
        # --8<-- [end:update]
        assert changed == {"summary", "is_draft"}

        # --8<-- [start:null-title]
        body = TypeAdapter(article_update).validate_json(b'{"title": null}')
        try:
            body.update_instance(row)
        except ValidationError as error:
            refused(error)
        # --8<-- [end:null-title]

        # --8<-- [start:teaser]
        class ArticleTeaser(BaseModel):
            id: int
            title: str
            reading_minutes: int

        def teaser(row) -> ArticleTeaser:
            words = len(row.body.split())
            return ArticleTeaser(
                id=row.id, title=row.title, reading_minutes=max(1, round(words / 200))
            )

        teasers = [teaser(row) for row in await article_read.all()]
        print(teasers[0])
        # --8<-- [end:teaser]

        # --8<-- [start:sign-up]
        class SignUp(BaseModel):
            name: str
            email: str
            password: str

        def hash_password(password: str) -> str:
            salt = secrets.token_bytes(16)
            key = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
            return f"{salt.hex()}${key.hex()}"

        author_create = Author.dtos()["AuthorCreate"]

        sign_up = SignUp.model_validate_json(
            b'{"name": "Katherine Johnson", "email": "katherine@example.com",'
            b' "password": "orbit-1962"}'
        )
        body = TypeAdapter(author_create).validate_python(
            sign_up.model_dump(include={"name", "email"})
        )
        author = body.create_instance(password_hash=hash_password(sign_up.password))
        await author.save()
        print(author.id, author.name, author.email)
        # --8<-- [end:sign-up]


if __name__ == "__main__":
    asyncio.run(main())
