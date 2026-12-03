"""What `from_dto` and `patch` refuse when they read a body, and the fixes they name.

A body is read by the values it holds. Before they reach the model, the
body's own class validates them again, and each must come back as it is held;
a value that would reach the row changed is refused, naming fixes that work.
"""

import copy
import dataclasses
import traceback
from collections import deque
from collections.abc import Iterable, Sequence
from typing import NamedTuple, TypedDict
from decimal import Decimal
from zoneinfo import ZoneInfo
from typing import Annotated, Any

import pytest
from pydantic import (
    AfterValidator,
    ConfigDict,
    ValidationError,
    AliasPath,
    Base64Bytes,
    BaseModel,
    BeforeValidator,
    Json,
    StringConstraints,
    create_model,
    field_validator,
    model_validator,
)
from pydantic import Field as PydanticField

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
            "the str it holds comes back changed when its own type validates it "
            "again, so the row would hold a value the body does not. Make the "
            "validator in the "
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


def test_a_key_the_dto_does_not_declare_is_refused_naming_the_fields_it_lists():
    Lamp = lamp()
    LampWrite, LampUpdate = dtos(Lamp, "title", extra="allow")
    created_body = LampWrite.model_validate({"title": "t", "other": "sent"})
    update_body = LampUpdate.model_validate({"title": "u", "other": "sent"})
    assert "other" in created_body.model_fields_set
    row = Lamp(id=1)

    with pytest.raises(TypeError) as created:
        Lamp.from_dto(created_body)
    with pytest.raises(TypeError) as patched:
        row.patch(update_body)

    assert str(created.value) == (
        "Lamp.from_dto() cannot read LampWrite.other: LampWrite does not declare "
        "other, a key it took as an extra, so the body sends a field its class "
        "does not list. Send only the fields LampWrite lists: title."
    )
    assert str(patched.value).startswith("patch() cannot read LampUpdate.other: ")
    assert row.other == "kept"


@pytest.mark.parametrize(
    ("added", "fix"),
    [
        (
            "other",
            "List other in Lamp's declaration of LampWrite and run ferro dto "
            "sync, or drop other from Extended.",
        ),
        ("note", "Lamp has no column note: drop it from Extended."),
    ],
    ids=["a-column-the-dto-does-not-list", "no-such-column"],
)
def test_a_field_a_subclass_of_the_dto_adds_is_refused_naming_the_fix(added, fix):
    Lamp = lamp()
    LampWrite, LampUpdate = dtos(Lamp, "title")
    Extended = create_model("Extended", __base__=LampWrite, **{added: (str, "")})
    ExtendedUpdate = create_model(
        "ExtendedUpdate", __base__=LampUpdate, **{added: (str, "")}
    )
    row = Lamp(id=1)

    with pytest.raises(TypeError) as created:
        Lamp.from_dto(Extended(title="a", **{added: "sent"}))
    with pytest.raises(TypeError) as patched:
        row.patch(ExtendedUpdate(title="a", **{added: "sent"}))

    assert str(created.value) == (
        f"Lamp.from_dto() cannot read Extended.{added}: Extended adds {added} to "
        f"LampWrite, the DTO ferro dto sync writes, which lists title. {fix}"
    )
    assert str(patched.value).startswith(
        f"patch() cannot read ExtendedUpdate.{added}: ExtendedUpdate adds"
    )
    assert row.other == "kept"
    # The same subclass, with the added field left unset, builds the row.
    assert Lamp.from_dto(Extended(title="a")).title == "a"


@pytest.mark.parametrize(
    ("annotation", "sent", "message"),
    [
        (
            Base64Bytes | bytes,
            "YUdraA==",
            "it holds a bytes, which 2 members of Annotated[bytes, ",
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

    assert (
        "NoteWrite: its own type refuses the value it holds when it validates it "
        "again (KeyError)."
    ) in str(refused.value)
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
        (
            Point,
            "Give Point an __eq__ that compares its values, or declare the column with a subclass of Point that defines one.",
        ),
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


def test_a_value_with_no_eq_is_refused_even_when_its_type_keeps_the_same_object():
    # The check validates a copy, so "the same object came back" proves
    # nothing; with no __eq__ it cannot tell the copy's result from the value.
    Row = note(Point | None)
    RowWrite, _ = dtos(Row, "title")

    with pytest.raises(TypeError) as refused:
        Row.from_dto(RowWrite(title=Point(x=3)))

    assert str(refused.value).endswith(
        "Give Point an __eq__ that compares its values, or declare the column with a subclass of Point that defines one."
    )


class Counter(BaseModel):
    n: int


def bump(counter: Counter) -> Counter:
    counter.n += 1
    return counter


def test_a_validator_that_changes_its_input_in_place_leaves_the_body_as_it_was():
    Row = note(Annotated[Counter, AfterValidator(bump)] | None)
    RowWrite, RowUpdate = dtos(Row, "title")
    created = RowWrite.model_validate({"title": {"n": 0}})
    changed = RowUpdate.model_validate({"title": {"n": 0}})
    assert (created.title.n, changed.title.n) == (1, 1)

    with pytest.raises(TypeError, match="comes back changed"):
        Row.from_dto(created)
    with pytest.raises(TypeError, match="comes back changed"):
        Row(id=1, title=None).patch(changed)

    assert (created.title.n, changed.title.n) == (1, 1)


SECRET = "hunter2-YUdraA=="


def bang_then_refuse(title: str) -> str:
    """Takes a title once, then refuses its own output, naming it."""
    if title.endswith("!"):
        raise ValueError(f"{title} is already loud")
    return title + "!"


@pytest.mark.parametrize(
    "annotation",
    [
        Annotated[str, AfterValidator(bang)],
        Base64Bytes | bytes,
        Annotated[str, AfterValidator(bang_then_refuse)],
    ],
    ids=["changed", "ambiguous-union", "refused-again"],
)
def test_a_refusal_names_the_field_and_its_type_and_never_the_value(annotation):
    Row = note(annotation)
    RowWrite, RowUpdate = dtos(Row, "title")

    for call in (
        lambda: Row.from_dto(RowWrite.model_validate({"title": SECRET})),
        lambda: Row(id=1, title=b"" if "bytes" in str(annotation) else "").patch(
            RowUpdate.model_validate({"title": SECRET})
        ),
    ):
        with pytest.raises(TypeError) as refused:
            call()
        assert "NoteWrite.title" in str(refused.value) or "NoteUpdate" in str(
            refused.value
        )
        for spelled in ("hunter2", "aGkh", "YUdraA"):
            assert spelled not in str(refused.value), str(refused.value)


def test_an_iterator_is_refused_naming_a_list_and_the_list_passes():
    Row = note(Iterable[int])
    RowWrite, _ = dtos(Row, "title")

    with pytest.raises(TypeError) as refused:
        Row.from_dto(RowWrite(title=[1, 2]))

    assert str(refused.value) == (
        "Note.from_dto() cannot read NoteWrite.title: it holds an iterator, which "
        "can be read once, so Note.from_dto() cannot both check it and hand it to "
        "Note. Declare the column as a list, as list[int] in place of Iterable[int]."
    )

    clear_registry()
    REGISTRY.reset_for_test()
    Row = note(list[int])
    RowWrite, _ = dtos(Row, "title")
    assert Row.from_dto(RowWrite(title=[1, 2])).title == [1, 2]


@dataclasses.dataclass
class Sealed:
    x: int

    def __deepcopy__(self, memo: Any) -> Any:
        raise TypeError("sealed values are not copied")


@dataclasses.dataclass
class Copyable(Sealed):
    def __deepcopy__(self, memo: Any) -> Any:
        return Copyable(x=self.x)


def test_a_value_that_cannot_be_copied_is_refused_and_the_fix_passes():
    Row = note(Sealed | None)
    RowWrite, _ = dtos(Row, "title")

    with pytest.raises(TypeError) as refused:
        Row.from_dto(RowWrite(title=Sealed(x=1)))

    assert str(refused.value).endswith(
        "Make Sealed copyable (define __deepcopy__), or declare the column with a "
        "type that is."
    )

    clear_registry()
    REGISTRY.reset_for_test()
    Row = note(Copyable | None)
    RowWrite, _ = dtos(Row, "title")
    assert Row.from_dto(RowWrite(title=Copyable(x=1))).title == Copyable(x=1)


@pytest.mark.parametrize(
    ("annotation", "sent"),
    [
        (Json[list[float]], "[NaN, 1.5]"),
        (Json[dict[str, list[float]]], '{"k": [NaN]}'),
        (list[float], [float("nan")]),
    ],
    ids=["json-list", "json-nested", "list"],
)
def test_nan_reads_back_as_the_same_value_at_any_depth(annotation, sent):
    Row = note(annotation)
    RowWrite, RowUpdate = dtos(Row, "title")

    row = Row.from_dto(RowWrite.model_validate({"title": sent}))
    created = repr(row.title)
    assert row.patch(RowUpdate.model_validate({"title": sent})) == {"title"}

    assert "nan" in created
    assert repr(row.title) == created


def aliased(alias: Any, **settings: Any) -> type[Model]:
    class Badge(Model):
        __ferro_dtos__ = {
            "BadgeWrite": Write(lambda badge: (badge.label,)),
            "BadgeUpdate": Update(lambda badge: (badge.label,)),
        }
        model_config = settings  # ty: ignore[invalid-assignment]

        id: int | None = Field(default=None, primary_key=True)
        label: str = Field(default="", validation_alias=alias)

    return Badge


@pytest.mark.parametrize(
    ("alias", "settings", "client"),
    [
        ("tag", {}, {"tag": "hi"}),
        (AliasPath("meta", "tag"), {"validate_by_name": True}, {"meta": {"tag": "hi"}}),
    ],
    ids=["a-key", "a-path-by-name"],
)
def test_a_column_the_model_reads_from_an_alias_takes_the_bodys_value(
    alias, settings, client
):
    Badge = aliased(alias, **settings)
    BadgeWrite, BadgeUpdate = dtos(Badge, "label")

    assert Badge.from_dto(BadgeWrite.model_validate(client)).label == "hi"
    row = Badge(id=1)
    row.patch(BadgeUpdate.model_validate(client))
    assert row.label == "hi"


def test_a_column_the_model_reads_from_a_path_is_refused_by_from_dto_naming_only_its_fixes():
    Badge = aliased(AliasPath("meta", "tag"))
    BadgeWrite, BadgeUpdate = dtos(Badge, "label")
    client = {"meta": {"tag": "hi"}}

    with pytest.raises(TypeError) as refused:
        Badge.from_dto(BadgeWrite.model_validate(client))

    assert str(refused.value) == (
        "Badge.from_dto() cannot build Badge: it reads label from a path, which no "
        "keyword spells. Read Badge.label from a single key, as "
        "validation_alias='<key>', or set validate_by_name=True in Badge's "
        "model_config."
    )
    row = Badge(id=1)
    row.patch(BadgeUpdate.model_validate(client))
    assert row.label == "hi"


def test_a_body_left_as_it_was_reads_the_same_twice():
    Row = note(list[Counter])
    RowWrite, _ = dtos(Row, "title")
    body = RowWrite.model_validate({"title": [{"n": 1}]})
    before = copy.deepcopy(body)

    assert Row.from_dto(body).title == Row.from_dto(body).title == [Counter(n=1)]
    assert body == before


def test_a_value_its_type_copies_as_itself_needs_no_eq():
    # A ZoneInfo defines no __eq__, and copy.deepcopy hands it back as
    # itself: the type says it cannot change, so the same object is the
    # same value.
    Row = note(ZoneInfo | None)
    RowWrite, RowUpdate = dtos(Row, "title")

    assert Row.from_dto(RowWrite(title="Europe/Paris")).title is ZoneInfo(
        "Europe/Paris"
    )
    row = Row(id=1, title=None)
    assert row.patch(RowUpdate(title="UTC")) == {"title"}
    assert row.title is ZoneInfo("UTC")


def fresh_zone(zone: ZoneInfo) -> ZoneInfo:
    """Hands back a fresh zone for the cached one, and the cached one for a fresh one."""
    cached = ZoneInfo(zone.key)
    return ZoneInfo.no_cache(zone.key) if zone is cached else cached


def same_zone(zone: ZoneInfo) -> ZoneInfo:
    return zone


def test_a_new_object_of_a_type_with_no_eq_is_refused_naming_fixes_that_work():
    # The body holds the cached zone, which copies as itself; validating it
    # again hands back a fresh one, which no __eq__ can say is the same.
    Row = note(Annotated[ZoneInfo, AfterValidator(fresh_zone)] | None)
    RowWrite, _ = dtos(Row, "title")
    body = RowWrite(title=ZoneInfo.no_cache("UTC"))
    assert body.title is ZoneInfo("UTC")

    with pytest.raises(TypeError) as refused:
        Row.from_dto(body)

    assert str(refused.value) == (
        "Note.from_dto() cannot read NoteWrite.title: it holds a ZoneInfo, which "
        "defines no __eq__, and its own type hands back a different ZoneInfo "
        "when it validates it again, so Note.from_dto() cannot check that the "
        "value reads back unchanged. Make the validator in the column's type "
        "return the ZoneInfo it is given, or move the rule to a @field_validator "
        "on Note, which runs once, on the model."
    )

    clear_registry()
    REGISTRY.reset_for_test()
    Row = note(Annotated[ZoneInfo, AfterValidator(same_zone)] | None)
    RowWrite, _ = dtos(Row, "title")
    assert Row.from_dto(RowWrite(title="UTC")).title is ZoneInfo("UTC")


class Feed(BaseModel):
    ticks: Iterable[int]


@pytest.mark.parametrize(
    ("annotation", "sent"),
    [
        (list[Iterable[int]], [[1, 2]]),
        (Iterable[int] | None, [1, 2]),
        (Feed, {"ticks": [1, 2]}),
    ],
    ids=["list-item", "union-member", "model-field"],
)
def test_an_iterator_anywhere_in_the_value_is_refused_naming_a_list(annotation, sent):
    Row = note(annotation)
    RowWrite, RowUpdate = dtos(Row, "title")

    for call in (
        lambda: Row.from_dto(RowWrite.model_validate({"title": sent})),
        lambda: Row.model_construct(id=1).patch(
            RowUpdate.model_validate({"title": sent})
        ),
    ):
        with pytest.raises(TypeError) as refused:
            call()
        assert "it holds an iterator, which can be read once" in str(refused.value)
        assert str(refused.value).endswith(
            "Declare the column as a list, as list[int] in place of Iterable[int]."
        )


LooseDecimal = Annotated[Decimal, PydanticField(allow_inf_nan=True)]


@pytest.mark.parametrize(
    ("annotation", "sent"),
    [
        (LooseDecimal, "NaN"),
        (LooseDecimal, "sNaN"),
        (list[LooseDecimal], ["NaN", "1.5"]),
        (dict[str, LooseDecimal], {"k": "sNaN"}),
    ],
    ids=["nan", "signalling-nan", "nan-in-a-list", "signalling-nan-in-a-dict"],
)
def test_a_decimal_nan_reads_back_as_the_same_value(annotation, sent):
    Row = note(annotation)
    RowWrite, RowUpdate = dtos(Row, "title")

    row = Row.from_dto(RowWrite.model_validate({"title": sent}))
    created = repr(row.title)
    assert row.patch(RowUpdate.model_validate({"title": sent})) == {"title"}

    assert "NaN" in created
    assert repr(row.title) == created


def uncached(zone: str | ZoneInfo) -> ZoneInfo:
    return ZoneInfo.no_cache(zone if isinstance(zone, str) else zone.key)


def test_a_value_with_no_eq_its_type_copies_anew_names_a_subclass_it_can_declare():
    # A zone built with no_cache copies as a new zone, so only a type that
    # compares zones can check it; ZoneInfo is not the user's to edit.
    Row = note(Annotated[ZoneInfo, BeforeValidator(uncached)] | None)
    RowWrite, _ = dtos(Row, "title")

    with pytest.raises(TypeError) as refused:
        Row.from_dto(RowWrite(title="UTC"))

    assert str(refused.value).endswith(
        "Give ZoneInfo an __eq__ that compares its values, or declare the column "
        "with a subclass of ZoneInfo that defines one."
    )


@dataclasses.dataclass(eq=False)
class Stubborn:
    """Mutable, and its == never answers True, not even for itself."""

    n: int

    def __eq__(self, other: object) -> bool:
        return False


def bump_stubborn(stubborn: Stubborn) -> Stubborn:
    stubborn.n += 1
    return stubborn


def test_a_mutable_value_never_equal_to_itself_is_not_taken_for_a_nan():
    # Only a float or a Decimal can be a NaN; this value is neither, so a
    # validator that bumps it in place is refused as changed.
    Row = note(Annotated[Stubborn, AfterValidator(bump_stubborn)] | None)
    RowWrite, RowUpdate = dtos(Row, "title")
    created = RowWrite.model_validate({"title": {"n": 0}})
    changed = RowUpdate.model_validate({"title": {"n": 0}})

    with pytest.raises(TypeError, match="comes back changed"):
        Row.from_dto(created)
    with pytest.raises(TypeError, match="comes back changed"):
        Row(id=1, title=None).patch(changed)
    assert (created.title.n, changed.title.n) == (1, 1)


class Sworn(BaseModel):
    """Mutable, yet its __deepcopy__ swears it cannot change."""

    n: int

    def __deepcopy__(self, memo: Any) -> "Sworn":
        return self


def bump_sworn(sworn: Sworn) -> Sworn:
    sworn.n += 1
    return sworn


def test_the_stated_boundary_a_type_whose_copy_is_itself_is_trusted_not_to_change():
    # The check validates a copy. A type whose __deepcopy__ returns the value
    # itself has declared it cannot change, and the check takes it at its
    # word: a validator that then changes it in place changes the body and
    # reaches the row. This is the documented boundary, not a hole.
    Row = note(Annotated[Sworn, AfterValidator(bump_sworn)] | None)
    RowWrite, _ = dtos(Row, "title")
    body = RowWrite.model_validate({"title": {"n": 0}})
    assert body.title.n == 1

    row = Row.from_dto(body)

    assert row.title.n == 3
    assert body.title.n == 3


def test_a_value_that_contains_itself_is_refused_naming_the_fix():
    Row = note(Any)
    RowWrite, RowUpdate = dtos(Row, "title")
    loop: list[Any] = [1]
    loop.append(loop)

    for call in (
        lambda: Row.from_dto(RowWrite(title=loop)),
        lambda: Row(id=1, title=None).patch(RowUpdate(title=loop)),
    ):
        with pytest.raises(TypeError) as refused:
            call()
        assert "a value it holds contains itself" in str(refused.value)
        assert str(refused.value).endswith(
            "Hold a value that does not contain itself, such as a copy without "
            "the loop."
        )


class Shade(BaseModel):
    color: str


class ShadeIn(BaseModel):
    """The same one field as Shade, under a class of the body's own."""

    color: str


@dataclasses.dataclass
class ShadeData:
    color: str


class Copied(BaseModel):
    """A model Pydantic builds from any object's attributes."""

    model_config = {"from_attributes": True}

    color: str


@pytest.mark.parametrize(
    ("column", "body_type", "held", "shown"),
    [
        (Shade, ShadeIn | None, ShadeIn(color="red"), "ShadeIn"),
        (Shade, ShadeData | None, ShadeData(color="red"), "ShadeData"),
        (list[Shade], list[ShadeIn] | None, [ShadeIn(color="red")], "ShadeIn"),
        (
            dict[str, Shade],
            dict[str, ShadeIn] | None,
            {"k": ShadeIn(color="r")},
            "ShadeIn",
        ),
    ],
    ids=["model", "dataclass", "in-a-list", "in-a-dict"],
)
def test_a_nested_value_of_a_class_the_column_does_not_take_is_refused_naming_the_fix(
    column, body_type, held, shown
):
    class Lamp(Model):
        id: int | None = Field(default=None, primary_key=True)
        shade: column | None = None  # ty: ignore[invalid-type-form]

    Hand = create_model("Hand", shade=(body_type, None))
    row = Lamp(id=1)

    with pytest.raises(TypeError) as refused:
        row.patch(Hand(shade=held))

    assert str(refused.value).startswith(
        f"patch() cannot read Hand.shade: it holds a {shown} at shade"
    )
    assert str(refused.value).endswith(
        "a class Lamp.shade's type does not take there, and the reader hands a "
        "nested value over as the instance it is. Declare Hand.shade with the "
        "class Lamp.shade declares, or pass patch a mapping."
    )
    assert refused.value.__cause__ is None
    assert row.shade is None

    # Each fix: the column's own class in the body, or a mapping.
    plain = held.model_dump() if isinstance(held, BaseModel) else held
    if isinstance(held, ShadeData):
        plain = {"color": held.color}
    if isinstance(held, list):
        plain = [item.model_dump() for item in held]
    if isinstance(held, dict):
        plain = {key: item.model_dump() for key, item in held.items()}
    row.patch({"shade": plain})
    assert row.shade is not None
    Own = create_model("Own", shade=(column | None, None))
    row.patch(Own.model_validate({"shade": plain}))
    assert row.shade is not None


def test_a_nested_class_the_column_takes_by_its_attributes_passes():
    class Lamp(Model):
        id: int | None = Field(default=None, primary_key=True)
        shade: Copied | None = None

    Hand = create_model("Hand", shade=(ShadeIn | None, None))
    row = Lamp(id=1)

    assert row.patch(Hand(shade=ShadeIn(color="red"))) == {"shade"}
    assert row.shade == Copied(color="red")


def hash_password(password: str) -> str:
    return "HASH$" + password * 3


def test_a_refusal_carries_no_cause_and_its_traceback_never_prints_the_value():
    # The hash passes the length on the DTO and fails it when checked again.
    Row = note(
        Annotated[str, AfterValidator(hash_password), StringConstraints(max_length=40)]
    )
    RowWrite, RowUpdate = dtos(Row, "title")
    # Built, so no source line the traceback quotes spells it.
    password = "".join(["hun", "ter2"])

    for call in (
        lambda: Row.from_dto(RowWrite(title=password)),
        lambda: Row(id=1).patch(RowUpdate(title=password)),
    ):
        with pytest.raises(TypeError) as refused:
            call()
        assert "its own type refuses the value it holds" in str(refused.value)
        assert refused.value.__cause__ is None
        printed = "".join(traceback.format_exception(refused.value))
        assert "hunter2" not in printed


def holder(kind: str, name: str, field: Any) -> Any:
    """A class of `kind` with one field `f` of type `field`."""
    if kind == "dataclass":
        return dataclasses.make_dataclass(name, [("f", field)])
    if kind == "typed-dict":
        return TypedDict(name, {"f": field})
    return NamedTuple(name, [("f", field)])


KINDS = ["dataclass", "typed-dict", "named-tuple"]


@pytest.mark.parametrize("first", KINDS)
@pytest.mark.parametrize("second", KINDS)
def test_an_iterator_in_the_second_of_two_classes_is_found_each_time(first, second):
    # Two classes walked one after the other: the first's field types must
    # not make the walk take the second for one it has already seen.
    Size = holder(first, "Size", list[int])
    Feed = holder(second, "Feed", Iterable[int])
    Row = note(tuple[Size, Feed] | None)
    RowWrite, _ = dtos(Row, "title")

    for _ in range(2):
        body = RowWrite.model_validate({"title": [{"f": [1]}, {"f": [1, 2]}]})
        with pytest.raises(TypeError) as refused:
            Row.from_dto(body)
        assert "it holds an iterator, which can be read once" in str(refused.value)


def test_an_iterator_in_a_bare_list_column_is_refused_naming_a_list():
    Row = note(list | None)
    RowWrite, _ = dtos(Row, "title")

    with pytest.raises(TypeError) as refused:
        Row.from_dto(RowWrite(title=[iter([1])]))

    assert "it holds an iterator, which can be read once" in str(refused.value)


class Box(TypedDict):
    shade: Shade


@pytest.mark.parametrize(
    ("column", "body_type", "held"),
    [
        (Box, dict, {"shade": ShadeIn(color="red")}),
        (
            dict[str, Sequence[Shade]],
            dict[str, list[ShadeIn]],
            {"k": [ShadeIn(color="red")]},
        ),
        (Sequence[Shade], list[ShadeIn], [ShadeIn(color="red")]),
        (deque[Shade], deque[ShadeIn], deque([ShadeIn(color="red")])),
    ],
    ids=["typed-dict-field", "dict-of-sequence", "sequence", "deque"],
)
def test_a_foreign_nested_class_is_refused_inside_any_container(
    column, body_type, held
):
    class Lamp(Model):
        id: int | None = Field(default=None, primary_key=True)
        shade: column | None = None  # ty: ignore[invalid-type-form]

    Hand = create_model("Hand", shade=(body_type | None, None))

    for _ in range(2):
        with pytest.raises(TypeError) as refused:
            Lamp(id=1).patch(Hand(shade=held))
        assert "it holds a ShadeIn at shade" in str(refused.value)
        assert "a class Lamp.shade's type does not take there" in str(refused.value)


class Owner(BaseModel):
    name: str


class Sconce(BaseModel):
    """A column class whose own fields take a model and anything at all."""

    color: str
    owner: Owner | None = None
    extra: Any = None


class Lenient(BaseModel):
    """A column class whose own before-validator takes another class's instance."""

    color: str

    @model_validator(mode="before")
    @classmethod
    def take(cls, value: Any) -> Any:
        return value.model_dump() if isinstance(value, BaseModel) else value


@pytest.mark.parametrize(
    ("column", "body_type", "held"),
    [
        (
            Sconce,
            dict[str, Any],
            {"color": "red", "owner": Owner(name="x")},
        ),
        (Sconce, dict[str, Any], {"color": "red", "extra": ShadeIn(color="blue")}),
        (
            list[Sconce],
            list[dict[str, Any]],
            [{"color": "red", "owner": Owner(name="x")}],
        ),
        (Copied, ShadeIn, ShadeIn(color="red")),
        (Lenient, ShadeIn, ShadeIn(color="red")),
        (Shade | ShadeIn, ShadeIn, ShadeIn(color="red")),
    ],
    ids=[
        "a-mapping-holding-the-columns-own-field-class",
        "a-model-under-an-any-field",
        "a-list-of-mappings",
        "from-attributes",
        "a-before-validator",
        "a-union-member-takes-it",
    ],
)
def test_a_value_the_model_takes_is_patched_as_the_constructor_stores_it(
    column, body_type, held
):
    class Lamp(Model):
        id: int | None = Field(default=None, primary_key=True)
        shade: column | None = None  # ty: ignore[invalid-type-form]

    Hand = create_model("Hand", shade=(body_type | None, None))
    row = Lamp(id=1)

    assert row.patch(Hand(shade=held)) == {"shade"}
    assert row.shade == Lamp(id=1, shade=held).shade


class Cat(BaseModel):
    name: str


def small(dog: "Dog") -> "Dog":
    if dog.weight > 10:
        raise ValueError("too heavy")
    return dog


class Dog(BaseModel):
    name: str
    weight: int = 1


class Strict(BaseModel):
    """A class that validates an instance of itself again."""

    model_config = ConfigDict(revalidate_instances="always")

    name: str


def test_a_foreign_instance_no_union_member_takes_is_refused_naming_the_fix():
    class Kennel(Model):
        id: int | None = Field(default=None, primary_key=True)
        pet: Cat | Dog | None = None

    Hand = create_model("Hand", pet=(ShadeIn | None, None))

    with pytest.raises(TypeError) as refused:
        Kennel(id=1).patch(Hand(pet=ShadeIn(color="red")))

    assert "it holds a ShadeIn at pet." in str(refused.value)
    assert str(refused.value).endswith("or pass patch a mapping.")


def kennel(annotation: Any) -> type[Model]:
    return type(
        "Kennel",
        (Model,),
        {
            "__module__": __name__,
            "__annotations__": {"id": int | None, "pet": annotation | None},
            "id": Field(default=None, primary_key=True),
            "pet": None,
        },
    )


@pytest.mark.parametrize(
    ("column", "body_type", "held"),
    [
        (
            Cat | Annotated[Dog, AfterValidator(small)],
            Cat | Dog,
            Dog(name="a", weight=50),
        ),
        (
            list[Cat] | list[Dog],
            list[Dog | dict[str, Any]],
            [Dog(name="a"), {"name": 3}],
        ),
        (Strict, Any, Strict.model_construct(name=3)),
    ],
    ids=[
        "its-class-refuses-it-for-another-reason",
        "another-item-is-bad",
        "revalidated-content-is-bad",
    ],
)
def test_a_value_the_model_refuses_for_another_reason_keeps_the_models_own_error(
    column, body_type, held
):
    Kennel = kennel(column)
    Hand = create_model("Hand", pet=(body_type | None, None))
    body = Hand.model_construct(pet=held, _fields_set={"pet"})

    with pytest.raises(ValidationError) as refused:
        Kennel(id=1).patch(body)

    with pytest.raises(ValidationError) as constructed:
        Kennel(id=1, pet=held)
    assert [(e["type"], e["loc"][1:]) for e in refused.value.errors()] == [
        (e["type"], e["loc"][1:]) for e in constructed.value.errors()
    ]


def test_a_foreign_instance_beside_another_bad_value_keeps_the_models_own_error():
    class Lamp(Model):
        id: int | None = Field(default=None, primary_key=True)
        shade: Shade | None = None
        watts: int = 0

    Hand = create_model("Hand", shade=(ShadeIn | None, None), watts=(Any, 0))

    with pytest.raises(ValidationError) as refused:
        Lamp(id=1).patch(Hand(shade=ShadeIn(color="red"), watts="many"))

    assert {e["type"] for e in refused.value.errors()} == {"model_type", "int_parsing"}


@pytest.mark.parametrize(
    "column", [Shade | int, Shade | list[int]], ids=["scalar-member", "list-member"]
)
def test_the_stated_boundary_a_union_with_a_non_class_member_keeps_the_models_own_error(
    column,
):
    # Pydantic reports the non-class member's entry too, so not every entry
    # is a foreign-instance entry, and the reader leaves the error as it is.
    Kennel = kennel(column)
    Hand = create_model("Hand", pet=(ShadeIn | None, None))

    with pytest.raises(ValidationError) as refused:
        Kennel(id=1).patch(Hand(pet=ShadeIn(color="red")))

    assert "model_type" in {e["type"] for e in refused.value.errors()}
