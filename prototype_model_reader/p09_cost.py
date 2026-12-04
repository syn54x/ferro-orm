"""Q9: microseconds per fetched row, a slice against a full-row fetch."""

import asyncio
import time

from shared import Article, Author, article, connect

import ferro

N = 5000
ROUNDS = 7


async def best(label, fetch):
    times = []
    for _ in range(ROUNDS):
        async with ferro.engines.session():
            start = time.perf_counter()
            rows = await fetch()
            times.append(time.perf_counter() - start)
            assert len(rows) == N, len(rows)
    micro = min(times) / N * 1e6
    print(f"   {label:58} {micro:7.2f} us/row  (best of {ROUNDS}, {N} rows)")
    return micro


async def main():
    backend = await connect()
    async with ferro.engines.session():
        ada = Author(name="Ada")
        await ada.save()
        await Article.bulk_create([article(author_id=ada.id) for _ in range(N)])
    print("== backend:", backend)

    Three = Article.slice(lambda article: (article.id, article.title, article.views))
    Whole = Article.slice(*Article.model_fields)
    AuthorRead = Author.slice(lambda author: (author.id, author.name))
    Nested = Article.slice(lambda article: (article.id, article.title, article.views), author=AuthorRead)

    full = await best("Article.all()  (18 columns, tracked instances)", lambda: Article.all())
    await best("Article.select().include(author).all()",
               lambda: Article.select().include(lambda article: article.author).all())
    row3 = await best("Article.select(3 columns).all()  (Row records, today)",
                      lambda: Article.select(lambda article: (article.id, article.title, article.views)).all())
    three = await best("slice of 3 columns .all()", lambda: Three.all())
    whole = await best("slice of all 18 columns .all()", lambda: Whole.all())
    nested = await best("slice of 3 columns + nested author slice (2 columns)", lambda: Nested.all())
    print(f"   slice(3) / full = {three / full:.2f};  slice(18) / full = {whole / full:.2f};  "
          f"slice(3) - Row(3) = {three - row3:+.2f} us/row (the Python pass that moves extras into __dict__);  "
          f"nested - slice(3) = {nested - three:+.2f} us/row")

    async with ferro.engines.session():
        rows_full = await Article.all()
        rows_three = await Three.all()
    start = time.perf_counter()
    for row in rows_full:
        row.model_dump(mode="json", include={"id", "title", "views"})
    d_full = (time.perf_counter() - start) / N * 1e6
    start = time.perf_counter()
    for row in rows_three:
        row.model_dump(mode="json")
    d_three = (time.perf_counter() - start) / N * 1e6
    print(f"   dump: full.model_dump(mode='json', include=3) {d_full:.2f} us/row;  slice.model_dump(mode='json') {d_three:.2f} us/row")


asyncio.run(main())
