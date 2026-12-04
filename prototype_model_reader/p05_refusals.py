"""Q5: what is refused or must be decided."""

import asyncio

from pydantic import SecretStr, computed_field, field_serializer, model_serializer, model_validator
from shared import RUNS, Article, article, connect

import ferro
from ferro import Field, Model, ModelReader
from ferro._core import identity_map_len


class Account(Model):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    token: SecretStr
    first: str = "a"
    last: str = "b"

    @field_serializer("name")
    def shout(self, value: str) -> str:
        return f"{value} ({self.first})"  # reads self

    @model_validator(mode="after")
    def check(self):
        RUNS["model_validator"] += 1
        return self


class Computed(Model):
    id: int | None = Field(default=None, primary_key=True)
    first: str = "a"

    @computed_field
    @property
    def full(self) -> str:
        return self.first * 2


class Whole(Model):
    id: int | None = Field(default=None, primary_key=True)
    name: str

    @model_serializer(mode="wrap")
    def wrap(self, handler):
        return {"wrapped": handler(self)}


def attempt(label, fn):
    try:
        value = fn()
        print(f"{label}\n   -> OK {value!r}")
        return value
    except Exception as error:  # noqa: BLE001
        print(f"{label}\n   -> {type(error).__name__}: {error}")


async def aattempt(label, coro_fn):
    try:
        value = await coro_fn()
        print(f"{label}\n   -> OK {value!r}")
        return value
    except Exception as error:  # noqa: BLE001
        print(f"{label}\n   -> {type(error).__name__}: {error}")


async def main():
    await connect()
    print("== declaration time")
    attempt("SecretStr column: Account.slice('id', 'token')", lambda: Account.slice("id", "token"))
    attempt("@field_serializer on the model, reads self: Account.slice('id', 'name')",
            lambda: Account.slice("id", "name"))
    attempt("@computed_field: Computed.slice('id', 'full')", lambda: Computed.slice("id", "full"))
    attempt("@model_serializer: Whole.slice('id')", lambda: Whole.slice("id"))
    attempt("unknown column: Account.slice('id', 'nmae')", lambda: Account.slice("id", "nmae"))
    attempt("nothing listed: Account.slice()", lambda: Account.slice())
    attempt("class with no of=: class Loose(ModelReader): x: int",
            lambda: type(ModelReader)("Loose", (ModelReader,), {"__annotations__": {"x": int}}))
    Plain = attempt("model validator and computed field on the model, columns they do not touch: "
                    "Account.slice('first', 'last')  (no primary key listed)",
                    lambda: Account.slice("first", "last"))

    async with ferro.engines.session():
        acct = Account(name="n", token="sk_live")
        await acct.save()
        a = article()
        await a.save()
        pk, apk = acct.id, a.id
    RUNS.clear()

    print("\n== no primary key listed")
    async with ferro.engines.session():
        row = await aattempt("Plain.get(pk)", lambda: Plain.get(pk))
        print("   dump:", row.model_dump(mode="json"), "| model_validator runs on fetch:", RUNS["model_validator"])
        await aattempt("a model with a @computed_field: await Computed(first=\"a\").save()", lambda: Computed(first="a").save())

    print("\n== writes on a slice row")
    Read = Article.slice(lambda article: (article.id, article.title, article.views))
    async with ferro.engines.session():
        row = await Read.get(apk)
        for name in ("save", "delete", "patch", "refresh", "load", "pk"):
            print(f"   hasattr(row, {name!r}):", hasattr(row, name))
        await aattempt("await row.save()", lambda: row.save())
        attempt("row.patch({'views': 1})", lambda: row.patch({"views": 1}))
        attempt("row.views = 99 (assignment)", lambda: setattr(row, "views", 99) or row.views)
        attempt("Read(id=1, title='x', views=1)  (constructing one by hand validates)",
                lambda: Read(id=1, title="much too long", views=1))
        attempt("Read.create / Read.select / Read.using present?",
                lambda: [hasattr(Read, n) for n in ("create", "select", "using", "bulk_create", "slice")])
        await aattempt("Read.where(...).update(views=0)",
                       lambda: Read.where(lambda article: article.id == apk).update(views=0))
        await aattempt("Read.where(...).delete()",
                       lambda: Read.where(lambda article: article.id == apk).delete())

    print("\n== identity map: a slice row beside the full row of the same key")
    async with ferro.engines.session() as session:
        full = await Article.get(apk)
        n1 = identity_map_len(session.session_id)
        one = await Read.get(apk)
        two = await Read.get(apk)
        n2 = identity_map_len(session.session_id)
        print("   identity map entries after full fetch:", n1, "| after two slice fetches:", n2)
        print("   slice row is full row:", one is full, "| two slice fetches same object:", one is two,
              "| equal:", one == two)
        print("   full fetched again is same object:", (await Article.get(apk)) is full)
        full.views = 1234
        await full.save()
        print("   after full.views=1234 saved: old slice row views =", one.views,
              "| fresh slice row views =", (await Read.get(apk)).views)
        print("   slice row has __ferro_persisted / connection marker:",
              "__ferro_persisted" in one.__dict__, "__ferro_connection_name" in one.__dict__)


asyncio.run(main())
