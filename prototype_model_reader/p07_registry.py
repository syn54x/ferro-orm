"""Q7: does the registry or migration planning see a reader?"""

import asyncio
import hashlib
import json

from shared import Article, Author, connect

import ferro
from ferro import ModelReader
from ferro._core import _live_schema_ir  # noqa: F401  (import check only)
from ferro.registry import REGISTRY


def facts():
    modelset = REGISTRY.modelset()
    payload, digest = modelset if modelset else ({}, "")
    return {
        "models": sorted(REGISTRY.models()),
        "modelset_hash": digest,
        "modelset_sha": hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16],
    }


async def main():
    backend = await connect()
    before = facts()
    print("== backend:", backend)
    print("before readers:", before)

    AuthorRead = Author.slice(lambda author: (author.id, author.name))
    ArticleRead = Article.slice(lambda article: (article.id, article.title), author=AuthorRead)

    class ArticleCard(ModelReader, of=Article):
        id: int | None
        title: str

    after = facts()
    print("after readers :", after)
    print("registry and declared modelset unchanged:", before == after)
    print("reader in REGISTRY.models():",
          any(cls in (ArticleRead, ArticleCard, AuthorRead) for cls in REGISTRY.models().values()))
    print("reader has a table/identity of its own:",
          [hasattr(ArticleCard, "__dict__") and n in ArticleCard.__dict__ for n in ("__ferro_table__", "__ferro_identity__")])

    report = await ferro.migrate(destructive=True)
    print("ferro.migrate(destructive=True) on the database the models built:")
    print("   schema statements:", list(getattr(report, "schema", report)))
    print("   report:", report)
    async with ferro.engines.session():
        print("readers still read:", await ArticleCard.all(), await ArticleRead.all())


asyncio.run(main())
