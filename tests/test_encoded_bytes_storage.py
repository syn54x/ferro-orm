"""An encoded field is stored as the text its encoder writes (#1065).

``Base64Bytes`` accepts a base64 string, holds ``bytes`` and dumps the base64
string again; ``Base64Str`` does the same over ``str``. The column stores the
dump and a fetch decodes it, so a fetched instance holds what the built one
does. A filter or ``update()`` literal is the stored text, bound as given.
"""

from typing import Annotated

import pytest
from pydantic import (
    Base64Bytes,
    Base64Str,
    Base64UrlBytes,
    Base64UrlStr,
    EncodedBytes,
    EncodedStr,
    EncoderProtocol,
)

import ferro
from ferro import Field, Model
from ferro.raw import execute, fetch_all

pytestmark = pytest.mark.backend_matrix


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
    text: Base64Str
    texturl: Base64UrlStr
    reversed_text: Annotated[str, EncodedStr(encoder=Reversed)]
    optional_text: Base64Str | None = None


STORED = {
    "base64": "aGk=",
    "base64url": "aGk=",
    "reversed": "ih",
    "optional": "aGk=",
    "text": "aGk=",
    "texturl": "aGk=",
    "reversed_text": "ih",
    "optional_text": "aGk=",
}
BYTES = ("base64", "base64url", "reversed", "optional")


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["save", "bulk_create"])
async def test_an_encoded_field_stores_its_dump_and_fetches_what_it_holds(
    db_url, db_backend, write
):
    await ferro.connect(db_url, auto_migrate=True)
    built = EbBlob(id=1, **STORED)
    for name in STORED:
        assert getattr(built, name) == (b"hi" if name in BYTES else "hi"), name
    async with ferro.engines.session():
        if write == "save":
            await built.save()
        else:
            await EbBlob.bulk_create([built])
        [row] = await fetch_all('SELECT * FROM "ebblob"')
        if db_backend == "postgres":
            types = await fetch_all(
                "SELECT DISTINCT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'ebblob' "
                "AND column_name <> 'id'"
            )
            assert [t["data_type"] for t in types] == ["character varying"]
    assert {name: row[name] for name in STORED} == STORED
    async with ferro.engines.session():
        fetched = await EbBlob.get(1)
    assert fetched == built
    for name in STORED:
        assert type(getattr(fetched, name)) is type(getattr(built, name)), name


@pytest.mark.asyncio
async def test_a_null_encoded_field_reads_back_none(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    values = {**STORED, "optional": None, "optional_text": None}
    async with ferro.engines.session():
        await EbBlob(id=1, **values).save()
    async with ferro.engines.session():
        fetched = await EbBlob.get(1)
    assert (fetched.optional, fetched.optional_text) == (None, None)


@pytest.mark.asyncio
async def test_a_filter_and_an_update_literal_are_the_stored_text(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await EbBlob(id=1, **STORED).save()
    async with ferro.engines.session():
        found = await EbBlob.where(lambda eb_blob: eb_blob.base64 == "aGk=").all()
        assert [blob.base64 for blob in found] == [b"hi"]
        assert await EbBlob.where(lambda eb_blob: eb_blob.text == "aGk=").count() == 1
        assert await EbBlob.where(lambda eb_blob: eb_blob.text == "hi").count() == 0
        await EbBlob.where(lambda eb_blob: eb_blob.id == 1).update(
            base64="eW8=", text="eW8="
        )
    async with ferro.engines.session():
        fetched = await EbBlob.get(1)
    assert (fetched.base64, fetched.text) == (b"yo", "yo")


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["\\x6869", "not base64!"])
async def test_a_row_that_does_not_hold_the_encoded_text_is_refused_on_fetch(
    db_url, stored
):
    """Through `0.30` a bytes value was stored raw, which Postgres kept as
    its hex text. Such a row is refused, never decoded as if it were base64."""
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await EbBlob(id=1, **STORED).save()
        await execute(f"""UPDATE ebblob SET base64 = '{stored}' WHERE id = 1""")
    async with ferro.engines.session():
        with pytest.raises(
            ValueError,
            match=r"Failed to hydrate encoded field EbBlob\.base64: .*"
            r"the stored text does not decode\. .*the upgrade guide",
        ):
            await EbBlob.get(1)


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_a_row_that_holds_raw_bytes_is_refused_on_fetch(db_url):
    """SQLite kept the raw bytes. ``b"abcd"`` is valid base64 too, so the
    refusal reads the stored value's type, never whether it decodes."""
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await EbBlob(id=1, **STORED).save()
        await execute("UPDATE ebblob SET base64 = CAST('abcd' AS BLOB) WHERE id = 1")
    async with ferro.engines.session():
        with pytest.raises(ValueError, match="the stored value is not text"):
            await EbBlob.get(1)


@pytest.mark.asyncio
async def test_an_added_encoded_column_backfills_the_text_its_default_stores(
    db_url, db_backend, clean_registry
):
    """The schema default is the encoder's text, never the value the field
    holds: `b"abcd"` is valid base64 too, and would decode to other bytes."""

    class EbMemo(Model):
        id: int | None = Field(default=None, primary_key=True)
        blob: Base64Bytes = b"abcd"
        text: Base64Str = "hi"
        validated: Base64Bytes = Field(default="YWJjZA==", validate_default=True)

    columns = EbMemo.__ferro_columns__
    assert (columns["blob"].default, columns["text"].default) == ("YWJjZA==", "aGk=")
    assert columns["validated"].default == "YWJjZA=="
    await ferro.connect(db_url)
    key = "serial" if db_backend == "postgres" else "integer"
    async with ferro.engines.session():
        await execute(f'CREATE TABLE "ebmemo" ("id" {key} PRIMARY KEY)')
        await execute('INSERT INTO "ebmemo" ("id") VALUES (1)')
    await ferro.migrate(updates=True)
    async with ferro.engines.session():
        await EbMemo(id=2).save()
        old, new = await EbMemo.get(1), await EbMemo.get(2)
    assert (old.blob, old.text) == (new.blob, new.text) == (b"abcd", "hi")
    assert old.validated == new.validated == b"abcd"


def test_a_default_validated_by_the_model_config_is_stored_once_encoded(
    clean_registry,
):
    class EbConfigured(Model):
        model_config = {"validate_default": True}

        id: int | None = Field(default=None, primary_key=True)
        text: Base64Str = "aGk="

    assert EbConfigured().text == "hi"
    assert EbConfigured.__ferro_columns__["text"].default == "aGk="


def test_a_default_the_field_cannot_hold_is_refused_naming_the_fix(clean_registry):
    with pytest.raises(
        Exception,
        match=r"EbWrong\.blob: the default 'aGk=' is not a value the field holds.*"
        r"validate_default=True",
    ):

        class EbWrong(Model):
            id: int | None = Field(default=None, primary_key=True)
            blob: Base64Bytes = "aGk="
