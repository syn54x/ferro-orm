"""Runnable companion for "Validators on a nested model" (docs/pages/guide/models-and-fields.md).

A wallet holds an account in a JSON column, and the account hashes its pin
when it is built. ``skip_on_load=True`` keeps a fetch from hashing the stored
hash again. ``Profile`` uses each of the six wrappers once; ``OldAccount``
uses Pydantic's own validator, so its save is refused.
"""

import asyncio
import hashlib
from typing import Annotated

import pydantic
from pydantic import BaseModel

from ferro import (
    AfterValidator,
    BeforeValidator,
    DataError,
    Field,
    Model,
    PlainValidator,
    WrapValidator,
    connect,
    engines,
    field_validator,
    model_validator,
)


def digest(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:8]


# --8<-- [start:models]
class Account(BaseModel):
    pin: str

    @field_validator("pin", skip_on_load=True)
    @classmethod
    def hash_pin(cls, pin: str) -> str:
        return digest(pin)


class Wallet(Model):
    id: Annotated[int | None, Field(primary_key=True)] = None
    account: Account


# --8<-- [end:models]


# --8<-- [start:six-wrappers]
class Profile(BaseModel):
    pin: str
    handle: Annotated[str, BeforeValidator(str.strip, skip_on_load=True)]
    answer: Annotated[str, AfterValidator(digest, skip_on_load=True)]
    points: Annotated[int, PlainValidator(lambda n: int(n) * 2, skip_on_load=True)]
    phrase: Annotated[
        str,
        WrapValidator(lambda text, handler: digest(handler(text)), skip_on_load=True),
    ]

    @field_validator("pin", skip_on_load=True)
    @classmethod
    def hash_pin(cls, pin: str) -> str:
        return digest(pin)

    @model_validator(mode="after", skip_on_load=True)
    def refuse_a_pin_as_handle(self) -> "Profile":
        if digest(self.handle) == self.pin:
            raise ValueError("the handle must not be the pin")
        return self


# --8<-- [end:six-wrappers]


class Member(Model):
    id: Annotated[int | None, Field(primary_key=True)] = None
    profile: Profile


class OldAccount(BaseModel):
    pin: str

    @pydantic.field_validator("pin")
    @classmethod
    def hash_pin(cls, pin: str) -> str:
        return digest(pin)


class OldWallet(Model):
    id: Annotated[int | None, Field(primary_key=True)] = None
    account: OldAccount


async def main() -> None:
    await connect("sqlite::memory:", auto_migrate=True)
    async with engines.session():
        # --8<-- [start:round-trip]
        wallet = Wallet(id=1, account=Account(pin="1234"))
        print(wallet.account.pin)
        await wallet.save()
        # --8<-- [end:round-trip]
        member = Member(
            id=1,
            profile=Profile(
                pin="1234", handle=" ada ", answer="blue", points="2", phrase="open"
            ),
        )
        await member.save()

    async with engines.session():
        # --8<-- [start:fetched]
        fetched = await Wallet.get(1)
        print(fetched.account.pin)
        # --8<-- [end:fetched]
        assert fetched.account == wallet.account
        assert (await Member.get(1)).profile == member.profile
        assert member.profile.points == 4

        # --8<-- [start:refused]
        try:
            await OldWallet(id=1, account=OldAccount(pin="1234")).save()
        except DataError as exc:
            print(f"{type(exc).__name__}: {exc}")
        # --8<-- [end:refused]

    print("nested_validators example ran successfully")


if __name__ == "__main__":
    asyncio.run(main())
