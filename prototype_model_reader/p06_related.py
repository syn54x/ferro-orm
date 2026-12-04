"""Q6: a forward relation nested as a slice, loaded in the same query; a reverse list."""

import asyncio

from shared import Article, Author, article, connect, tap

import ferro
from ferro import ModelReader


def attempt(label, fn):
    try:
        value = fn()
        print(f"{label}\n   -> OK {value!r}")
        return value
    except Exception as error:  # noqa: BLE001
        print(f"{label}\n   -> {type(error).__name__}: {error}")


async def main():
    backend = await connect()
    sql = tap()
    async with ferro.engines.session():
        ada = Author(name="Ada", email="ada@example.com")
        await ada.save()
        with_author = article(title="one", author_id=ada.id)
        await with_author.save()
        without = article(title="two")
        await without.save()
    print("== backend:", backend)

    AuthorRead = Author.slice(lambda author: (author.id, author.name))
    ArticleRead = Article.slice(lambda article: (article.id, article.title, article.card), author=AuthorRead)

    class AuthorCard(ModelReader, of=Author):
        id: int | None
        name: str

    class ArticleCard(ModelReader, of=Article):
        id: int | None
        title: str
        author: AuthorCard | None

    for label, Reader in (("slice()", ArticleRead), ("declared class", ArticleCard)):
        print(f"\n== forward relation, {label}")
        sql.lines.clear()
        async with ferro.engines.session():
            rows = await Reader.where(lambda article: article.id > 0).order_by(lambda article: article.id).all()
        print("   statements sent:", len(sql.lines))
        for line in sql.lines:
            print("   sql:", line)
        for row in rows:
            print("   row:", repr(row))
            print("   dump:", row.model_dump(mode="json"))
        print("   nested type:", type(rows[0].author).__name__, "| missing related row:", rows[1].author)

    print("\n== the same by hand from full rows: include() then a composed dump")
    async with ferro.engines.session():
        fulls = await (
            Article.select().include(lambda article: article.author).order_by(lambda article: article.id).all()
        )
        for full, row in zip(fulls, rows_slice := await ArticleRead.where(lambda article: article.id > 0)
                             .order_by(lambda article: article.id).all()):
            by_hand = full.model_dump(mode="json", include={"id", "title", "card"})
            by_hand["author"] = (
                full.author.model_dump(mode="json", include={"id", "name"}) if full.author is not None else None
            )
            print("   equal to slice dump:", by_hand == row.model_dump(mode="json"), by_hand)

    print("\n== JSON schema of the nested slice")
    print("  ", ArticleRead.model_json_schema())

    print("\n== declared class: a nested reader of the wrong model, and a non-optional one")
    def wrong():
        class Bad(ModelReader, of=Article):
            id: int | None
            author: ArticleCard | None
        return Bad
    attempt("author: ArticleCard | None", wrong)

    def required():
        class Bad(ModelReader, of=Article):
            id: int | None
            author: AuthorCard
        return Bad
    attempt("author: AuthorCard  (author_id is nullable)", required)

    print("\n== reverse list")
    attempt("Author.slice('id', 'name', articles=ArticleRead)",
            lambda: Author.slice("id", "name", articles=ArticleRead))

    def reverse_declared():
        class AuthorWithArticles(ModelReader, of=Author):
            id: int | None
            articles: list[ArticleCard]
        return AuthorWithArticles
    attempt("declared: articles: list[ArticleCard]", reverse_declared)
    print("   by hand, a second query through the child's reader:")
    Mine = Article.slice(lambda article: (article.id, article.title))
    sql.lines.clear()
    async with ferro.engines.session():
        author = await AuthorRead.get(ada.id)
        theirs = await Mine.where(lambda article: article.author_id == ada.id).all()
    print("   statements sent:", len(sql.lines))
    print("  ", {**author.model_dump(mode="json"), "articles": [r.model_dump(mode="json") for r in theirs]})


asyncio.run(main())
