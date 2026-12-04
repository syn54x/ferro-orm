"""Q8 at run time: a declared reader is checked against the model, and is the slice's own mechanism."""

import asyncio
from typing import Annotated

from pydantic import Base64Bytes, Json
from shared import Article, Card, Kind, Shout, article, connect

import ferro
from ferro import Field, Model, ModelReader


class Twin(Model):
    """The Annotated declaration style."""

    id: Annotated[int | None, Field(default=None, primary_key=True)]
    title: Annotated[str, Field(max_length=5)]


def declare(label, body):
    try:
        cls = body()
        print(f"{label}\n   -> OK columns={cls.__ferro_reader_columns__}")
        return cls
    except Exception as error:  # noqa: BLE001
        print(f"{label}\n   -> {type(error).__name__}: {error}")


def good():
    class ArticleRead(ModelReader, of=Article):
        id: int | None
        title: str  # the model adds Field(max_length=5): an option, not repeated
        kind: Kind
        avatar: Base64Bytes
        tags: Json[list[str]]
        card: Card
        shout: Shout
    return ArticleRead


def wrong_name():
    class R(ModelReader, of=Article):
        id: int | None
        titel: str
    return R


def encoder_dropped():
    class R(ModelReader, of=Article):
        id: int | None
        avatar: bytes
    return R


def narrowed():
    class R(ModelReader, of=Article):
        id: int
    return R


def validator_dropped():
    class R(ModelReader, of=Article):
        shout: str
    return R


def other_type():
    class R(ModelReader, of=Article):
        views: str
    return R


def twin():
    class R(ModelReader, of=Twin):
        id: int | None
        title: str
    return R


def not_a_model():
    class R(ModelReader, of=Card):
        number: str
    return R


async def main():
    await connect()
    Declared = declare("every column as the model declares it", good)
    declare("a name the model does not have: titel: str", wrong_name)
    declare("avatar: bytes  (model: Base64Bytes)", encoder_dropped)
    declare("id: int  (model: int | None)", narrowed)
    declare("shout: str  (model: Annotated[str, AfterValidator(bump)])", validator_dropped)
    declare("views: str  (model: int)", other_type)
    declare("model in the Annotated style, reader writes title: str", twin)
    declare("of= a plain Pydantic class", not_a_model)

    Sliced = Article.slice(lambda article: (article.id, article.title, article.kind, article.avatar,
                                            article.tags, article.card, article.shout))
    print("\n== declared class and slice() over one mechanism")
    print("   same metaclass:", type(Declared) is type(Sliced), type(Declared).__name__)
    print("   same columns:", Declared.__ferro_reader_columns__ == Sliced.__ferro_reader_columns__)
    print("   same field definitions:",
          all(repr(Declared.model_fields[n]) == repr(Sliced.model_fields[n]) for n in Sliced.model_fields))
    print("   same JSON schema (but the title):",
          {**Declared.model_json_schema(), "title": ""} == {**Sliced.model_json_schema(), "title": ""})
    async with ferro.engines.session():
        await article().save()
    async with ferro.engines.session():
        a = await Declared.where(lambda article: article.id > 0).all.sql()
        b = await Sliced.where(lambda article: article.id > 0).all.sql()
        print("   same SQL:", str(a) == str(b))
        if not ferro_pg():
            print("   same dump:", (await Declared.get(1)).model_dump(mode="json") == (await Sliced.get(1)).model_dump(mode="json"))


def ferro_pg():
    import shared
    return shared.PG


asyncio.run(main())
