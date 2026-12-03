"""What `from_dto` and `patch` refuse when they read a body, and the fixes they name.

A body is read by the values it holds. Before they reach the model, the
body's own class validates them again, and each must come back as it is held;
a value that would reach the row changed is refused, naming fixes that work.
"""

import dataclasses
from collections.abc import Sequence
from typing import Annotated, Any

import pytest
from pydantic import (
    AfterValidator,
    Base64Bytes,
    BaseModel,
    BeforeValidator,
    Json,
    create_model,
    field_validator,
    model_validator,
)

from ferro import Field, Model, Update, Write, clear_registry, reset_engine
from ferro.dto import column, config, update_column
from ferro.registry import REGISTRY


@pytest.fixture(autouse=True)
def _empty_registry():
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()
    yield
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()


def dtos(model: type[Model], *names: str, **settings: Any):
    """The write and update classes `ferro dto sync` writes for `names`, with `settings` over their config."""

    def made(name: str, kind: str, col: Any):
        cls = create_model(
            name,
            __config__=config(model, kind=kind, **{"extra": "forbid", **settings}),
            **{field: (Any, col(model, field)) for field in names},
        )
        cls.__ferro_dto__ = (model, name)
        return cls

    return (
        made(f"{model.__name__}Write", "write", column),
        made(f"{model.__name__}Update", "update", update_column),
    )


def bang(title: str) -> str:
    return title + "!"


def bang_once(title: str) -> str:
    return title if title.endswith("!") else title + "!"


def note(annotation: Any, *rules: Any) -> type[Model]:
    namespace: dict[str, Any] = {
        "__module__": __name__,
        "__annotations__": {"id": int | None, "title": annotation},
        "__ferro_dtos__": {
            "NoteWrite": Write(lambda note: (note.title,)),
            "NoteUpdate": Update(lambda note: (note.title,)),
        },
        "id": Field(default=None, primary_key=True),
        "title": "",
    }
    for at, rule in enumerate(rules):
        namespace[f"rule_{at}"] = rule
    return type("Note", (Model,), namespace)


def test_a_validator_in_the_type_that_changes_its_own_output_is_refused_naming_two_fixes():
    Note = note(Annotated[str, AfterValidator(bang)])
    NoteWrite, NoteUpdate = dtos(Note, "title")
    body = NoteWrite(title="hi")

    with pytest.raises(TypeError) as created:
        Note.from_dto(body)
    with pytest.raises(TypeError) as patched:
        Note(id=1, title="old").patch(NoteUpdate(title="hi"))

    for refused, by in ((created, "Note.from_dto()"), (patched, "patch()")):
        assert str(refused.value) == (
            f"{by} cannot read Note{'Write' if by != 'patch()' else 'Update'}.title: "
            "it holds 'hi!', and its own type reads that back as 'hi!!', so the "
            "row would hold a value the body does not. Make the validator in the "
            "column's type return its own output unchanged, or move the rule to a "
            "@field_validator on Note, which runs once, on the model."
        )
        assert "Note(" not in str(refused.value)


def test_each_fix_the_refusal_names_stores_the_value_once():
    returns_its_output = note(Annotated[str, AfterValidator(bang_once)])
    write, update = dtos(returns_its_output, "title")
    assert returns_its_output.from_dto(write(title="hi")).title == "hi!"
    row = returns_its_output(id=1)
    row.patch(update(title="hi"))
    assert row.title == "hi!"

    clear_registry()
    REGISTRY.reset_for_test()
    on_the_model = note(
        str, field_validator("title")(classmethod(lambda cls, title: title + "!"))
    )
    write, update = dtos(on_the_model, "title")
    assert on_the_model.from_dto(write(title="hi")).title == "hi!"
    row = on_the_model(id=1)
    row.patch(update(title="hi"))
    assert row.title == "hi!"


def lamp() -> type[Model]:
    class Lamp(Model):
        __ferro_dtos__ = {
            "LampWrite": Write(lambda lamp: (lamp.title,)),
            "LampUpdate": Update(lambda lamp: (lamp.title,)),
        }

        id: int | None = Field(default=None, primary_key=True)
        title: str = ""
        other: str = "kept"

    return Lamp


def test_a_key_the_dto_does_not_declare_never_reaches_the_row():
    Lamp = lamp()
    LampWrite, LampUpdate = dtos(Lamp, "title", extra="allow")
    created_body = LampWrite.model_validate({"title": "t", "other": "sent"})
    update_body = LampUpdate.model_validate({"title": "u", "other": "sent"})
    assert "other" in created_body.model_fields_set

    row = Lamp.from_dto(created_body)
    sent = Lamp(id=1).patch(update_body)

    assert (row.title, row.other) == ("t", "kept")
    assert sent == {"title"}


@pytest.mark.parametrize(
    ("annotation", "sent", "message"),
    [
        (
            Base64Bytes | bytes,
            "YUdraA==",
            "it holds b'aGkh', which 2 members of Annotated[bytes, ",
        ),
        (Sequence[Base64Bytes], ["YUdraA=="], "inside collections.abc.Sequence["),
    ],
    ids=["ambiguous-union", "unwalked-container"],
)
def test_a_value_the_reader_cannot_write_back_is_refused_naming_the_fix(
    annotation, sent, message
):
    Row = note(annotation)
    NoteWrite, _ = dtos(Row, "title")
    body = NoteWrite.model_validate({"title": sent})

    with pytest.raises(TypeError) as refused:
        Row.from_dto(body)

    assert "Note.from_dto() cannot read NoteWrite.title: " in str(refused.value)
    assert message in str(refused.value)
    fix = {
        "ambiguous-union": "Declare the union so that no two of its members hold "
        "the same class of value, as Base64Bytes | int in place of Base64Bytes | "
        "bytes.",
        "unwalked-container": "Declare the column with one of those around the "
        "encoded type, as list[Base64Bytes] in place of Sequence[Base64Bytes].",
    }
    assert str(refused.value).endswith(
        fix["ambiguous-union" if "members" in message else "unwalked-container"]
    )


class Reshaped(BaseModel):
    """Takes `{"w": 3}` and holds `width`: its fields are not its input."""

    width: int

    @model_validator(mode="before")
    @classmethod
    def from_w(cls, data: Any) -> Any:
        return {"width": data["w"]} if isinstance(data, dict) else data


def test_a_model_inside_json_whose_input_is_not_its_fields_is_refused_naming_the_fix():
    Row = note(Json[Reshaped])
    NoteWrite, _ = dtos(Row, "title")
    body = NoteWrite.model_validate({"title": '{"w": 3}'})

    with pytest.raises(TypeError) as refused:
        Row.from_dto(body)

    assert "does not validate the values it holds again (KeyError: 'w')" in str(
        refused.value
    )
    assert str(refused.value).endswith(
        "declare the column with the model outside Json[...], which keeps it as the "
        "instance it is."
    )


@dataclasses.dataclass(eq=False)
class Point:
    """A value with no `__eq__`: two points with the same `x` are not ==."""

    x: int


@dataclasses.dataclass(eq=False)
class Murky:
    """A value whose == answers neither True nor False."""

    x: int

    def __eq__(self, other: object) -> Any:
        return "perhaps"


def rebuilt(cls: type) -> Any:
    """A validator that builds a new value each time, as a converter does."""
    return BeforeValidator(
        lambda value: cls(x=value.x if isinstance(value, cls) else value)
    )


@pytest.mark.parametrize(
    ("cls", "fix"),
    [
        (Point, "Give Point an __eq__ that compares its values."),
        (Murky, "Give Murky an __eq__ that returns a bool."),
    ],
    ids=["no-eq", "eq-not-a-bool"],
)
def test_a_value_the_guard_cannot_compare_is_refused_naming_the_fix(cls, fix):
    Row = note(Annotated[cls, rebuilt(cls)] | None)
    RowWrite, _ = dtos(Row, "title")

    with pytest.raises(TypeError) as refused:
        Row.from_dto(RowWrite(title=3))

    assert str(refused.value).startswith(
        f"Note.from_dto() cannot read NoteWrite.title: it holds a {cls.__name__}"
    )
    assert str(refused.value).endswith(fix)


def test_a_value_its_type_takes_as_the_same_object_passes_with_no_eq():
    Row = note(Point | None)
    RowWrite, _ = dtos(Row, "title")
    point = Point(x=3)

    assert Row.from_dto(RowWrite(title=point)).title == point
