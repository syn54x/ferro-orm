"""The timestamps how-to's mixin stamps ``updated_at`` on every save.

Each test loads ``Note`` from one of the two runnable examples behind
``docs/pages/howto/timestamps.md`` and reads the row back with raw SQL, never
from the instance, since a partial save leaves the two apart.
"""

import importlib.util
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

import ferro
from ferro import Field, Model, connect, fetch_all

pytestmark = [pytest.mark.backend_matrix, pytest.mark.asyncio]

EXAMPLES = Path(__file__).resolve().parent.parent / "docs" / "examples"
SCRIPTS = pytest.mark.parametrize(
    "script", ["timestamps.py", "timestamps_annotated.py"]
)


def _load_script(script: str):
    spec = importlib.util.spec_from_file_location(
        script.removesuffix(".py"), EXAMPLES / script
    )
    module = importlib.util.module_from_spec(spec)
    # pydantic reads the module to resolve annotations
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_note(script: str):
    return _load_script(script).Note


async def _row() -> dict:
    [row] = await fetch_all('SELECT text, updated_at FROM "note"')
    return row


def _stamp(row: dict) -> datetime:
    # Compared as text, SQLite's "…:05Z" sorts after "…:05.123Z".
    return datetime.fromisoformat(row["updated_at"])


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
    assert _stamp(after) > _stamp(before)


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
    # save() lists columns in model_fields order (AGENTS.md I-16), and the
    # mixin's columns come before the model's own.
    assert statement.startswith('UPDATE "note" SET "updated_at" = ')
    set_clause, _ = statement.split(' WHERE "id"')
    assert '"text"' in set_clause.removeprefix('UPDATE "note" SET "updated_at" = ')


@SCRIPTS
@pytest.mark.parametrize(
    "only",
    [["text", "updated_at"], {"updated_at"}],
    ids=["text-and-stamp", "stamp-alone"],
)
async def test_a_named_stamp_is_written_once(script, only, db_url, caplog):
    Note = _load_note(script)
    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        note = await Note.create(text="First draft")
        before = await _row()

        note.text = "Second draft"
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="ferro.sql"):
            await note.save(only=only)

        after = await _row()
    [statement] = _statements(caplog)
    assert statement.count('"updated_at"') == 1
    assert after["text"] == ("Second draft" if "text" in only else "First draft")
    assert _stamp(after) > _stamp(before)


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
    assert _stamp(after) == _stamp(before)


async def _refusal(instance, only) -> Exception:
    with pytest.raises(Exception) as caught:
        await instance.save(only=only)
    return caught.value


@SCRIPTS
@pytest.mark.parametrize(
    "make_only",
    [
        lambda: {"text": 1},
        lambda: (name for name in ["text"]),
        lambda: {"text": 1}.keys(),
        lambda: 5,
        lambda: "text",
        lambda: b"text",
        lambda: [["text"]],
        lambda: [{"text": 1}],
        lambda: [5],
        lambda: {5},
        lambda: ["text", "nope"],
    ],
    ids=[
        "dict",
        "generator",
        "dict-keys",
        "int",
        "string",
        "bytes",
        "list-item",
        "dict-item",
        "int-item",
        "int-item-in-set",
        "unknown-column",
    ],
)
async def test_the_mixin_keeps_the_save_refusals(script, make_only, db_url):
    Note = _load_note(script)

    class PlainNote(Model):
        """``Note``'s columns without the mixin: ``Model.save``'s own refusal."""

        id: int | None = Field(default=None, primary_key=True)
        text: str
        created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
        updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        plain = await PlainNote.create(text="First draft")
        note = await Note.create(text="First draft")
        before = await _row()

        plain.text = note.text = "Second draft"
        # make_only builds a fresh value per call, so a generator is unspent
        expected = await _refusal(plain, make_only())
        refused = await _refusal(note, make_only())

        after = await _row()
    # Neither message names the model, so they compare as they are.
    assert (type(refused), str(refused)) == (type(expected), str(expected))
    assert after == before


@SCRIPTS
async def test_a_primary_key_only_save_writes_the_stamp_alone(script, db_url, caplog):
    """The mixin stamps every save it can write: ``only={"id"}`` gains
    ``updated_at``, so the save touches the row and nothing else."""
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
    assert _stamp(after) > _stamp(before)


@SCRIPTS
async def test_an_empty_only_save_leaves_the_stamp_alone(script, db_url, caplog):
    """An empty ``only`` is the one save the mixin does not stamp: it writes
    nothing, so the instance keeps the ``updated_at`` the row holds."""
    Note = _load_note(script)
    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        note = await Note.create(text="First draft")
        before = await _row()
        stamped = note.updated_at

        note.text = "Second draft"
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="ferro.sql"):
            await note.save(only=set())

        after = await _row()
    assert _statements(caplog) == []
    assert after == before
    assert note.updated_at == stamped


@SCRIPTS
async def test_a_stamp_on_a_whole_second_orders_before_a_later_one(
    script, db_url, monkeypatch
):
    """SQLite stores ``12:00:05`` as ``…:05Z`` and ``12:00:05.123`` as
    ``…:05.123Z``; as text the first sorts after the second."""
    module = _load_script(script)
    stamps = iter(
        [
            datetime(2026, 3, 1, 12, 0, 5, tzinfo=UTC),
            datetime(2026, 3, 1, 12, 0, 5, 123000, tzinfo=UTC),
        ]
    )
    monkeypatch.setattr(module, "utcnow", lambda: next(stamps))
    await connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        note = await module.Note.create(text="First draft")
        before = await _row()

        note.text = "Second draft"
        await note.save(only={"text"})

        after = await _row()
    assert _stamp(after) > _stamp(before)
