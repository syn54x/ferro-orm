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
