"""A field that holds ``bytes`` is stored as bytes (#1065).

``Base64Bytes`` accepts a base64 string and holds ``bytes``. Its column was
typed from what it accepts, so it was ``varchar``, and on Postgres the bytes
bound into it came back as their hex text (``'\\\\x6869'`` for ``b"hi"``).
"""

from typing import Annotated

import pytest
from pydantic import Base64Bytes, Base64UrlBytes, EncodedBytes, EncoderProtocol

import ferro
from ferro import Field, Model
from ferro.exceptions import DataError
from ferro.raw import execute, fetch_all

pytestmark = pytest.mark.backend_matrix

FIELDS = ("base64", "base64url", "reversed", "optional")


class Reversed(EncoderProtocol):
    @classmethod
    def decode(cls, data: bytes) -> bytes:
        return data[::-1]

    @classmethod
    def encode(cls, value: bytes) -> bytes:
        return value[::-1]

    @classmethod
    def get_json_format(cls) -> str:
        return "reversed"


class EbBlob(Model):
    id: int | None = Field(default=None, primary_key=True)
    base64: Base64Bytes
    base64url: Base64UrlBytes
    reversed: Annotated[bytes, EncodedBytes(encoder=Reversed)]
    optional: Base64Bytes | None = None


@pytest.mark.asyncio
async def test_a_field_that_holds_bytes_is_stored_and_fetched_as_bytes(
    db_url, db_backend
):
    await ferro.connect(db_url, auto_migrate=True)
    built = EbBlob(base64="aGk=", base64url="aGk=", reversed=b"ih", optional="aGk=")
    assert [getattr(built, name) for name in FIELDS] == [b"hi"] * 4
    async with ferro.engines.session():
        await built.save()
    async with ferro.engines.session():
        fetched = await EbBlob.get(built.id)
        [row] = await fetch_all('SELECT * FROM "ebblob"')
        if db_backend == "postgres":
            types = await fetch_all(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'ebblob'"
            )
            assert {t["column_name"]: t["data_type"] for t in types} == {
                "id": "integer",
                **dict.fromkeys(FIELDS, "bytea"),
            }
    for name in FIELDS:
        assert getattr(fetched, name) == b"hi", name
        assert row[name] == b"hi", name


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_live_text_column_is_refused_then_migrated_to_bytes(
    db_url, clean_registry
):
    class Blob(Model):
        id: int | None = Field(default=None, primary_key=True)
        blob: Base64Bytes

    await ferro.connect(db_url)
    async with ferro.engines.session():
        await execute(
            'CREATE TABLE "blob" ("id" serial PRIMARY KEY, "blob" varchar NOT NULL)'
        )
        await execute("""INSERT INTO "blob" ("blob") VALUES ('\\x6869')""")
    async with ferro.engines.session():
        with pytest.raises(
            DataError,
            match="Blob.blob is declared bytea but the live column is varchar",
        ):
            await Blob(blob="aGk=").save()
    await ferro.migrate(updates=True)
    async with ferro.engines.session():
        [stored] = await Blob.all()
    assert stored.blob == b"hi"
