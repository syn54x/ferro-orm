"""The timestamps how-to's mixin stamps ``updated_at`` on every save.

Each test loads ``Note`` from one of the two runnable examples behind
``docs/pages/howto/timestamps.md`` and reads the row back with raw SQL, never
from the instance, since a partial save leaves the two apart.
"""

import importlib.util
import logging
import sys
from pathlib import Path

import pytest

import ferro
from ferro import connect, fetch_all

pytestmark = [pytest.mark.backend_matrix, pytest.mark.asyncio]

EXAMPLES = Path(__file__).resolve().parent.parent / "docs" / "examples"
SCRIPTS = pytest.mark.parametrize(
    "script", ["timestamps.py", "timestamps_annotated.py"]
)


def _load_note(script: str):
    spec = importlib.util.spec_from_file_location(
        script.removesuffix(".py"), EXAMPLES / script
    )
    module = importlib.util.module_from_spec(spec)
    # pydantic reads the module to resolve annotations
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.Note


async def _row() -> dict:
    [row] = await fetch_all('SELECT text, updated_at FROM "note"')
    return row


@SCRIPTS
@pytest.mark.parametrize(
    "save_kwargs",
    [{"only": {"text"}}, {"only": ["text"]}, {}],
    ids=["only-set", "only-list", "full"],
)
async def test_every_save_stamps_the_row(script, save_kwargs, db_url):
    Note = _load_note(script)
    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        note = await Note.create(text="First draft")
        before = await _row()

        note.text = "Second draft"
        await note.save(**save_kwargs)

        after = await _row()
    assert after["text"] == "Second draft"
    assert after["updated_at"] > before["updated_at"]


def _statements(caplog) -> list[str]:
    return [record.sql for record in caplog.records if record.name == "ferro.sql"]


@SCRIPTS
async def test_a_partial_save_sends_both_columns(script, db_url, caplog):
    Note = _load_note(script)
    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        note = await Note.create(text="First draft")
        note.text = "Second draft"
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="ferro.sql"):
            await note.save(only={"text"})
    [statement] = _statements(caplog)
    assert statement.startswith('UPDATE "note" SET "text" = ')
    set_clause, _ = statement.split(' WHERE "id"')
    assert '"updated_at"' in set_clause.removeprefix('UPDATE "note" SET "text" = ')


@SCRIPTS
async def test_an_excluded_stamp_keeps_the_row_value(script, db_url):
    Note = _load_note(script)
    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        note = await Note.create(text="First draft")
        before = await _row()

        note.text = "Second draft"
        await note.save(exclude={"updated_at"})

        after = await _row()
    assert after["text"] == "Second draft"
    assert after["updated_at"] == before["updated_at"]


@SCRIPTS
@pytest.mark.parametrize(
    ("only", "error", "match"),
    [("text", TypeError, None), (set(), ValueError, "empty write-set")],
    ids=["string", "empty"],
)
async def test_the_mixin_keeps_the_save_refusals(script, only, error, match, db_url):
    Note = _load_note(script)
    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        note = await Note.create(text="First draft")
        before = await _row()

        note.text = "Second draft"
        with pytest.raises(error, match=match):
            await note.save(only=only)

        after = await _row()
    assert after == before


@SCRIPTS
async def test_a_primary_key_only_save_writes_the_stamp_alone(script, db_url, caplog):
    """``Model.save`` refuses ``only={"id"}`` as an empty write-set; the
    mixin's stamp fills it, so the save touches the row and nothing else."""
    Note = _load_note(script)
    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        note = await Note.create(text="First draft")
        before = await _row()

        note.text = "Second draft"
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="ferro.sql"):
            await note.save(only={"id"})

        after = await _row()
    [statement] = _statements(caplog)
    assert statement.startswith('UPDATE "note" SET "updated_at" = ')
    assert '"text"' not in statement
    assert after["text"] == "First draft"
    assert after["updated_at"] > before["updated_at"]
