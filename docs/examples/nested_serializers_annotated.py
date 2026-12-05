"""Runnable companion for "Serializers on a nested model" (docs/pages/guide/models-and-fields.md).

A lamp holds the card that paid for it in a JSON column. The card masks its
number wherever it is shown; ``skip_on_save=True`` keeps the mask out of the
row. ``ShownCard`` uses Pydantic's own serializer, so its save is refused.
"""

import asyncio
from typing import Annotated

import pydantic
from pydantic import BaseModel

from ferro import DataError, Field, Model, connect, engines, field_serializer


# --8<-- [start:models]
class Card(BaseModel):
    number: str

    @field_serializer("number", skip_on_save=True)
    def mask(self, number: str) -> str:
        return "****" + number[-4:]


class Lamp(Model):
    id: Annotated[int | None, Field(primary_key=True)] = None
    card: Card


# --8<-- [end:models]


class ShownCard(BaseModel):
    number: str

    @pydantic.field_serializer("number")
    def mask(self, number: str) -> str:
        return "****" + number[-4:]


class Shelf(Model):
    id: Annotated[int | None, Field(primary_key=True)] = None
    card: ShownCard


async def main() -> None:
    await connect("sqlite::memory:", auto_migrate=True)
    async with engines.session():
        # --8<-- [start:round-trip]
        lamp = Lamp(id=1, card=Card(number="4111111111111111"))
        await lamp.save()
        print(lamp.model_dump()["card"])
        # --8<-- [end:round-trip]

    async with engines.session():
        # --8<-- [start:fetched]
        fetched = await Lamp.get(1)
        print(fetched.card.number)
        # --8<-- [end:fetched]
        assert fetched.card == lamp.card

        # --8<-- [start:refused]
        try:
            await Shelf(id=1, card=ShownCard(number="4111111111111111")).save()
        except DataError as exc:
            print(f"{type(exc).__name__}: {exc}")
        # --8<-- [end:refused]

    print("nested_serializers example ran successfully")


if __name__ == "__main__":
    asyncio.run(main())
