"""A generated DTO takes the type it checks from the model, by reference: what that costs and what it holds.

A validator written in a column's type is part of the type, so it runs on a
write or update DTO and again on the model that builds the row. Each test
here syncs a throwaway project and imports the file it wrote, as an
application would.
"""

from __future__ import annotations

import importlib
import re
import sys
import textwrap
import typing
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.conftest import write_source
from tests.test_cli_dto_sync import sync

pytestmark = pytest.mark.usefixtures("isolated_imports", "clean_registry")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FERRO_CONFIG", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.chdir(root)
    (root / "ferro.toml").write_text('models = ["lamps"]\ndialects = ["sqlite"]\n')
    return root


def synced(project: Path, capsys: pytest.CaptureFixture[str], body: str):
    write_source(project / "lamps.py", textwrap.dedent(body))
    code, _, err = sync(capsys)
    assert code == 0, err
    return sys.modules["lamps"], importlib.import_module("lamps_dtos")


BANG = """
from typing import Annotated

from pydantic import AfterValidator

from ferro import Field, Model, Update, Write


def bang(title: str) -> str:
    return title + "!"


class Lamp(Model):
    __ferro_dtos__ = {
        "LampWrite": Write(lambda lamp: (lamp.title,)),
        "LampUpdate": Update(lambda lamp: (lamp.title,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: Annotated[str, AfterValidator(bang)] = "lamp"
"""


def test_a_validator_in_the_type_that_is_not_idempotent_is_refused_through_a_dto(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    models, dtos = synced(project, capsys, BANG)
    by_dto, by_mapping = models.Lamp(id=1), models.Lamp(id=2)

    with pytest.raises(TypeError, match="Make the validator in the column's type"):
        models.Lamp.from_dto(dtos.LampWrite(title="hi"))
    with pytest.raises(TypeError, match="move the rule to a @field_validator on Lamp"):
        by_dto.patch(dtos.LampUpdate(title="hi"))
    by_mapping.patch({"title": "hi"})

    assert models.Lamp(title="hi").title == "hi!"
    assert by_dto.title == "lamp"
    assert by_mapping.title == "hi!"


BASE64 = """
from pydantic import Base64Bytes

from ferro import Field, Model, Read, Update, Write


class Lamp(Model):
    __ferro_dtos__ = {
        "LampWrite": Write(lambda lamp: (lamp.blob, lamp.blobs)),
        "LampUpdate": Update(lambda lamp: (lamp.blob,)),
        "LampRead": Read(lambda lamp: (lamp.id, lamp.blob, lamp.blobs)),
    }

    id: int | None = Field(default=None, primary_key=True)
    blob: Base64Bytes = b"aGk="
    blobs: list[Base64Bytes] = Field(default_factory=list)
"""


def test_metadata_that_validates_and_serializes_round_trips_through_a_write_dto(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    models, dtos = synced(project, capsys, BASE64)

    body = dtos.LampWrite(blob=b"aGk=", blobs=[b"b2s="])
    lamp = models.Lamp(**body.model_dump())

    assert (body.blob, body.blobs) == (b"hi", [b"ok"])
    assert (lamp.blob, lamp.blobs) == (b"hi", [b"ok"])
    with pytest.raises(ValidationError, match="Base64 decoding error"):
        dtos.LampWrite(blob=b"hi")
    shown = dtos.LampWrite.model_json_schema(mode="validation")["properties"]
    assert shown["blob"]["format"] == "base64"
    text = (project / "lamps_dtos.py").read_text()
    assert '    blob: bytes = column(Lamp, "blob")\n' in text


def test_metadata_that_validates_and_serializes_is_sent_by_a_read_dto_as_the_model_sends_it(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    models, dtos = synced(project, capsys, BASE64)
    # A fetched row holds what the encoder decoded; a read DTO does not decode it again.
    row = models.Lamp.model_construct(id=1, blob=b"hi", blobs=[b"ok"])

    read = dtos.LampRead.model_validate(row)

    assert (read.blob, read.blobs) == (b"hi", [b"ok"])
    assert read.model_dump() == row.model_dump()
    assert read.model_dump_json() == row.model_dump_json()
    sent = dtos.LampRead.model_json_schema(mode="serialization")["properties"]
    assert sent["blob"]["format"] == "base64"


def test_an_update_dto_decodes_what_the_column_decodes(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    _, dtos = synced(project, capsys, BASE64)

    assert dtos.LampUpdate(blob=b"aGk=").blob == b"hi"
    with pytest.raises(ValidationError, match="Base64 decoding error"):
        dtos.LampUpdate(blob=b"hi")


@pytest.mark.parametrize(
    "as_dto", [True, False], ids=["dto", "mapping-of-another-column"]
)
def test_patch_on_a_row_with_an_encoded_column(
    project: Path, capsys: pytest.CaptureFixture[str], as_dto: bool
):
    models, dtos = synced(project, capsys, BASE64)
    lamp = models.Lamp(id=1, blob=b"b2s=")

    lamp.patch(dtos.LampUpdate(blob=b"aGk=") if as_dto else {"blobs": [b"aGk="]})

    assert lamp.blob == (b"hi" if as_dto else b"ok")


NULLS = """
from typing import Annotated

from pydantic import BeforeValidator

from ferro import Field, Model, Update

CALLS: list[object] = []


def strip(value):
    CALLS.append(value)
    return str.strip(value)


type Stripped = Annotated[str, BeforeValidator(strip)]


class Lamp(Model):
    __ferro_dtos__ = {
        "LampUpdate": Update(lambda lamp: (lamp.note, lamp.label, lamp.size, lamp.name)),
    }

    id: int | None = Field(default=None, primary_key=True)
    note: Stripped | None = None
    label: Annotated[str, BeforeValidator(strip)] | int | None = None
    size: Stripped = Field(default="", nullable=True)
    name: Stripped = ""
"""


def test_a_before_validator_in_the_type_never_meets_the_null_an_update_sends(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    models, dtos = synced(project, capsys, NULLS)

    cleared = dtos.LampUpdate(note=None, label=None, size=None)
    with pytest.raises(ValidationError) as refused:
        dtos.LampUpdate(name=None)

    assert (cleared.note, cleared.label, cleared.size) == (None, None, None)
    assert [error["type"] for error in refused.value.errors()] == ["null_refused"]
    assert models.CALLS == []
    assert dtos.LampUpdate(note=" a ", label=" b ").model_dump(exclude_unset=True) == {
        "note": "a",
        "label": "b",
    }


NESTED = """
from ferro import Field, Model

type Nest[T] = list[Nest[list[T]]] | T


class Lamp(Model):
    id: int | None = Field(default=None, primary_key=True)
    nest: Nest[int] = 0
"""


def test_a_model_over_an_alias_whose_recursion_changes_its_arguments_cannot_be_declared(
    project: Path,
):
    write_source(project / "nested.py", NESTED)
    sys.path.insert(0, str(project))
    try:
        with pytest.raises(RecursionError):
            importlib.import_module("nested")
    finally:
        sys.path.remove(str(project))
        sys.modules.pop("nested", None)


def _chain(depth: int) -> str:
    """A models module whose column names a chain of `depth` aliases over a constraint."""
    aliases = "\n".join(f"type A{level} = A{level + 1}" for level in range(depth))
    return f"""
from typing import Annotated

from annotated_types import MaxLen

from ferro import Field, Model, Read, Write

{aliases}
type A{depth} = Annotated[str, MaxLen(3)]


class Lamp(Model):
    __ferro_dtos__ = {{
        "LampRead": Read(lambda lamp: (lamp.title,)),
        "LampWrite": Write(lambda lamp: (lamp.title,)),
    }}

    id: int | None = Field(default=None, primary_key=True)
    title: A0 = ""
"""


def test_a_long_chain_of_aliases_reads_without_its_constraint_and_writes_with_it(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    models, dtos = synced(project, capsys, _chain(40))

    (read,) = models.Lamp.dtos()["LampRead"].columns

    assert read.runtime_type is str
    assert (
        dtos.LampRead.model_validate(models.Lamp.model_construct(title="long")).title
        == "long"
    )
    with pytest.raises(ValidationError, match="at most 3"):
        dtos.LampWrite(title="long")
    assert (
        '    title: Annotated[A0, read_column(Lamp, "title")]\n'
        in (project / "lamps_dtos.py").read_text()
    )


OUTPUT_SETTINGS = """
from ferro import Field, Model, Read, Update, Write


class Lamp(Model):
    __ferro_dtos__ = {
        "LampWrite": Write(lambda lamp: (lamp.note, lamp.label, lamp.code)),
        "LampUpdate": Update(lambda lamp: (lamp.note, lamp.label, lamp.code)),
        "LampRead": Read(lambda lamp: (lamp.id, lamp.note, lamp.label, lamp.code)),
    }

    id: int | None = Field(default=None, primary_key=True)
    note: str = Field(default="unset", exclude=True)
    label: str = Field(default="unset", exclude_if=lambda label: label == "hidden")
    code: str = Field(default="unset", serialization_alias="kode")
"""
"""Each column carries a setting that shapes the model's output alone."""

SENT = {"note": "sent", "label": "hidden", "code": "sent"}


def test_a_write_dtos_dump_rebuilds_the_row_whatever_the_columns_output_settings(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    models, dtos = synced(project, capsys, OUTPUT_SETTINGS)
    body = dtos.LampWrite(**SENT)

    for dumped in (body.model_dump(), body.model_dump(by_alias=True)):
        lamp = models.Lamp(**dumped)
        assert (lamp.note, lamp.label, lamp.code) == ("sent", "hidden", "sent")


def test_a_write_dto_builds_the_row_whatever_the_columns_output_settings(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    models, dtos = synced(project, capsys, OUTPUT_SETTINGS)

    lamp = models.Lamp.from_dto(dtos.LampWrite(**SENT))

    assert (lamp.note, lamp.label, lamp.code) == ("sent", "hidden", "sent")


@pytest.mark.parametrize("as_dto", [True, False], ids=["dto", "its-dump"])
def test_an_update_dto_patches_a_column_whose_output_the_model_shapes(
    project: Path, capsys: pytest.CaptureFixture[str], as_dto: bool
):
    models, dtos = synced(project, capsys, OUTPUT_SETTINGS)
    lamp = models.Lamp(id=1)
    body = dtos.LampUpdate(**SENT)

    sent = lamp.patch(body if as_dto else body.model_dump(exclude_unset=True))

    assert sent == {"note", "label", "code"}
    assert (lamp.note, lamp.label, lamp.code) == ("sent", "hidden", "sent")


def test_a_read_dto_shapes_its_output_as_the_model_does(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    models, dtos = synced(project, capsys, OUTPUT_SETTINGS)
    lamp = models.Lamp(id=1, **SENT)

    read = dtos.LampRead.model_validate(lamp)

    assert (read.note, read.label, read.code) == ("sent", "hidden", "sent")
    assert read.model_dump() == lamp.model_dump() == {"id": 1, "code": "sent"}
    assert read.model_dump(by_alias=True) == lamp.model_dump(by_alias=True)
    assert read.model_dump_json(by_alias=True) == '{"id":1,"kode":"sent"}'


WRITTEN_BEFORE = """\
# Written by `ferro dto sync` from the DTOs declared in lamps. Do not edit
# this file: change __ferro_dtos__ there and run `ferro dto sync` again.
# fmt: off
# ruff: noqa

from ferro.dto import require_current

# Refuses this file, before it imports a model or builds a class, once sync
# would write any other line of it differently.
require_current("lamps", "{digest}")

from ferro.dto import column, config, update_column
from lamps import Lamp
from pydantic import BaseModel
from typing import Annotated


class LampWrite(BaseModel):
    model_config = config(Lamp, extra="forbid")
    __ferro_dto__ = (Lamp, "LampWrite")

    title: Annotated[str, column(Lamp, "title")]
    tags: list[str] = column(Lamp, "tags")


class LampUpdate(BaseModel):
    model_config = config(Lamp, extra="forbid")
    __ferro_dto__ = (Lamp, "LampUpdate")

    title: str | None = update_column(Lamp, "title")
"""
"""What `ferro dto sync` wrote for `PLAIN` before a DTO took its type by reference, digest left out."""

DIGEST_BEFORE = "36ba9890918135fd"
"""The digest the earlier format wrote for that text: sha256 of the file without its check block, cut to 16 hex digits."""

PLAIN = """
from ferro import Field, Model, Update, Write


class Lamp(Model):
    __ferro_dtos__ = {
        "LampWrite": Write(lambda lamp: (lamp.title, lamp.tags)),
        "LampUpdate": Update(lambda lamp: (lamp.title,)),
    }

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=120)
    tags: list[str] = Field(default_factory=list)
"""


def test_a_file_written_before_the_runtime_type_was_taken_by_reference_reads_as_stale_once(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_cli_dto_check import check

    write_source(project / "lamps.py", textwrap.dedent(PLAIN))
    assert sync(capsys)[0] == 0
    written_now = (project / "lamps_dtos.py").read_text()
    written_before = WRITTEN_BEFORE.format(digest=DIGEST_BEFORE)
    (now,) = re.findall(r'require_current\("lamps", "([0-9a-f]+)"\)', written_now)
    # The same text, under a digest the earlier format gave it.
    assert now != DIGEST_BEFORE
    assert written_now.replace(now, DIGEST_BEFORE) == written_before
    write_source(project / "lamps_dtos.py", written_before)
    sys.modules.pop("lamps_dtos", None)

    code, out = check(capsys)
    with pytest.raises(ImportError, match="lamps_dtos.py is stale"):
        importlib.import_module("lamps_dtos")
    sys.modules.pop("lamps_dtos", None)

    assert code == 3 and "lamps_dtos.py is stale" in out
    assert sync(capsys)[0] == 0
    assert (project / "lamps_dtos.py").read_text() == written_now
    # Sync rewrote it at the same length within the second: drop the bytecode.
    write_source(project / "lamps_dtos.py", written_now)
    assert importlib.import_module("lamps_dtos").LampWrite(title="t").tags == []


TITLED = """
from typing import Annotated

from annotated_types import MaxLen

from ferro import Field, Model, Write

type Title = Annotated[str, MaxLen(LIMIT)]


class Lamp(Model):
    __ferro_dtos__ = {"LampWrite": Write(lambda lamp: (lamp.title,))}

    id: int | None = Field(default=None, primary_key=True)
    title: TYPE
"""


@pytest.mark.parametrize(
    ("change", "stale"),
    [
        ({"LIMIT": "60"}, False),
        ({"TYPE": "Title | None = None"}, True),
    ],
    ids=["inside-the-alias", "the-printed-type"],
)
def test_a_file_is_stale_when_a_line_it_prints_changes_and_not_when_an_alias_body_does(
    project: Path, capsys: pytest.CaptureFixture[str], change: dict, stale: bool
):
    from tests.test_cli_dto_check import check
    from tests.test_cli_dto_sync import rewrite_articles

    def body(**values: str) -> str:
        text = TITLED
        for key, value in {"LIMIT": "120", "TYPE": "Title", **values}.items():
            text = text.replace(key, value)
        return text

    write_source(project / "lamps.py", body())
    assert sync(capsys)[0] == 0
    for module in ("lamps", "lamps_dtos"):
        sys.modules.pop(module, None)
    rewrite_articles(project, "")
    write_source(project / "lamps.py", body(**change))

    code, out = check(capsys)

    assert (code == 3) is stale, out
    if not stale:
        LampWrite = importlib.import_module("lamps_dtos").LampWrite
        with pytest.raises(ValidationError, match="at most 60"):
            LampWrite(title="x" * 61)


def test_the_runtime_type_of_a_write_field_is_the_columns_own_object_without_a_serializer(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    models, _ = synced(project, capsys, BANG)

    (title,) = models.Lamp.dtos()["LampWrite"].columns

    assert title.field_type is str
    assert typing.get_origin(title.runtime_type) is typing.Annotated
    assert title.runtime_type.__metadata__ == tuple(
        item
        for item in models.Lamp.model_fields["title"].metadata
        if type(item).__name__ != "FerroField"
    )


OUTSIDE_THE_LIST = """
from typing import Annotated

from pydantic import AfterValidator

from ferro import Field, Model, Read


def trimmed(tag: str) -> str:
    return tag.strip()


class Lamp(Model):
    __ferro_dtos__ = {"LampRead": Read(lambda lamp: (lamp.tags,))}

    id: int | None = Field(default=None, primary_key=True)
    tags: frozenset[Annotated[str, AfterValidator(trimmed)]] = frozenset()
"""


def test_a_refusal_spells_a_function_by_its_name_the_same_on_every_run(
    project: Path, capsys: pytest.CaptureFixture[str]
):
    from ferro import clear_registry
    from ferro.registry import REGISTRY

    said = []
    for _ in range(2):
        for module in ("lamps", "lamps_dtos"):
            sys.modules.pop(module, None)
        clear_registry()
        REGISTRY.reset_for_test()
        write_source(project / "lamps.py", OUTSIDE_THE_LIST)
        code, _, err = sync(capsys)
        assert code == 1, err
        said.append(err)

    assert said[0] == said[1]
    assert "AfterValidator(func=trimmed)" in said[0]
    assert " at 0x" not in said[0]
    assert "inside frozenset[" in said[0] and "Lamp.tags" in said[0]
