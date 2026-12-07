"""PROTOTYPE proof (#1098): a reader's class answers dto_name/dto_kind/dto_model/dto_columns.

Claim: properties on the reader's metaclass (a subclass of Pydantic's
ModelMetaclass) answer on the class; a row never answers them; a column of
the same name still reads as its column on a row, dumps and schema are the
model's, Ferro builds the reader with no "shadows an attribute" warning,
and the repo's `ty` types `dto_columns` as `tuple[str, ...]`.
"""

import subprocess
import warnings
from pathlib import Path

import pytest

import ferro
from ferro import Field, Model, clear_registry, reset_engine
from ferro.reader import make_reader

pytestmark = pytest.mark.backend_matrix


@pytest.fixture(autouse=True)
def cleanup():
    from ferro.registry import REGISTRY

    REGISTRY.reset_for_test()
    reset_engine()
    clear_registry()
    yield
    REGISTRY.reset_for_test()


@pytest.mark.asyncio
async def test_the_class_answers_and_a_row_reads_its_columns(db_url):
    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str
        dto_columns: str
        dto_kind: str
        body: str

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        TagRead = make_reader("TagRead", Tag, ("dto_kind", "id", "dto_columns", "title"))
    assert [str(w.message) for w in caught] == []

    assert TagRead.dto_name == "TagRead"
    assert TagRead.dto_kind == "read"
    assert TagRead.dto_model is Tag
    assert TagRead.dto_columns == ("id", "title", "dto_columns", "dto_kind")  # model order
    schema, whole = TagRead.model_json_schema(), Tag.model_json_schema()
    assert list(schema["properties"]) == list(TagRead.dto_columns)
    for column in ("title", "dto_columns", "dto_kind"):  # no default taken from a property
        assert schema["properties"][column] == whole["properties"][column]
        assert column in schema["required"]

    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    async with ferro.engines.session():
        tag = Tag(title="t", dto_columns="c-value", dto_kind="k-value", body="b")
        await tag.save()
        [row] = await TagRead.where(lambda tag: tag.body == "b").all()
    assert row.dto_columns == "c-value"
    assert row.dto_kind == "k-value"
    assert not hasattr(row, "dto_name") and not hasattr(row, "dto_model")
    assert row.model_dump() == tag.model_dump(include=set(TagRead.dto_columns))
    assert row.model_dump_json() == tag.model_dump_json(include=set(TagRead.dto_columns))


def test_ty_types_dto_columns():
    fixture = Path(__file__).parent / "static_fixtures" / "good_reader_dto_properties.py"
    result = subprocess.run(
        ["uv", "run", "--no-sync", "ty", "check", "--output-format", "concise", str(fixture)],
        capture_output=True,
        text=True,
        cwd=Path(__file__).parent.parent,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
