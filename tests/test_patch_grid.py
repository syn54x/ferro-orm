# ruff: noqa: F811 - pytest fixtures imported from a sibling module are redefined as arguments
"""`patch` validates each sent field once, the model's rules once, and never an unsent column.

Column kinds x patch shapes, with the model as the oracle: a sent value is
stored as `Row(**RAW | sent)` stores it, the constructor given the same raw
values. The sent fields are a mapping, the one input `patch` takes.

This grid pins the mechanism in `ferro._patch`, which reads the layout of the
model's `__pydantic_core_schema__`; it runs on the Pydantic floor and the
locked version.
"""

from typing import Annotated, Any

import pytest
from pydantic import (
    AfterValidator,
    AliasChoices,
    Base64Bytes,
    BaseModel,
    ConfigDict,
    Json,
    PlainSerializer,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic import Field as PydanticField
from pydantic.alias_generators import to_camel

from ferro import (
    Field,
    Model,
    ModelInput,
    ModelUpdate,
    clear_registry,
    reset_engine,
)
from tests.test_migrate_new import pkg, project  # noqa: F401 - fixtures
from ferro.registry import REGISTRY

CALLS: list[Any] = []


@pytest.fixture(autouse=True)
def _empty_registry():
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()
    CALLS.clear()
    yield
    reset_engine()
    clear_registry()
    REGISTRY.reset_for_test()


def bang(value: str) -> str:
    CALLS.append("bang")
    return value + "!"


class Node(BaseModel):
    name: str
    kids: list["Node"] = []


def declare():
    class Row(Model):
        id: int | None = Field(default=None, primary_key=True)
        starts: int = 3
        ends: int = 10
        plain: str = "p"
        title: str = Field(default="t", max_length=5)
        tags: Json[list[str]] = "[]"
        blob: Base64Bytes = b""
        loud: Annotated[str, AfterValidator(bang)] = "a"
        cents: Annotated[int, PlainSerializer(lambda c: f"{c / 100:.2f} USD")] = 0
        note: str | None = None
        low: int = 0
        high: int = 5
        tree: Node = Node(name="root")

        @field_validator("high")
        @classmethod
        def high_above_low(cls, value: int, info: ValidationInfo) -> int:
            CALLS.append(("high sees low", info.data.get("low")))
            if value <= info.data["low"]:
                raise ValueError("high must be above low")
            return value

        @field_validator("low")
        @classmethod
        def low_looks_ahead(cls, value: int, info: ValidationInfo) -> int:
            CALLS.append(("low sees high", info.data.get("high", "absent")))
            return value

        @model_validator(mode="after")
        def ends_after_starts(self):
            CALLS.append("rule")
            if self.ends <= self.starts:
                raise ValueError("ends must be after starts")
            return self

    return Row


RAW = {
    "id": 1,
    "tags": '["a"]',
    "blob": b"aGk=",
    "loud": "a",
    "cents": 150,
    "tree": {"name": "root", "kids": [{"name": "leaf"}]},
}
"""What a client sent to build the stored row; the rest are defaults."""

OK, REFUSED = "ok", "refused"

# id: (sent, expected outcome, the loc of the refusal)
SHAPES = {
    # one field per column kind
    "plain": ({"plain": "q"}, OK, None),
    "plain-wrong-type": ({"plain": 5}, REFUSED, ("plain",)),
    "constrained": ({"title": "abc"}, OK, None),
    "constrained-broken": ({"title": "too long"}, REFUSED, ("title",)),
    "json": ({"tags": '["x", "y"]'}, OK, None),
    "json-broken": ({"tags": "[1"}, REFUSED, ("tags",)),
    "base64": ({"blob": b"eW8="}, OK, None),
    "base64-broken": ({"blob": b"hi"}, REFUSED, ("blob",)),
    "transforming": ({"loud": "b"}, OK, None),
    "one-way-serializer": ({"cents": 250}, OK, None),
    "nullable-to-none": ({"note": None}, OK, None),
    "nullable-to-value": ({"note": "n"}, OK, None),
    "not-nullable-to-none": ({"plain": None}, REFUSED, ("plain",)),
    "info-data": ({"high": 9}, OK, None),
    "info-data-broken": ({"high": -1}, REFUSED, ("high",)),
    "nested-recursive": ({"tree": {"name": "r", "kids": [{"name": "k"}]}}, OK, None),
    # two fields that must change together, both orders
    "together-starts-first": ({"starts": 50, "ends": 60}, OK, None),
    "together-ends-first": ({"ends": 60, "starts": 50}, OK, None),
    # the new value breaks the model validator
    "breaks-the-rule": ({"starts": 20}, REFUSED, ()),
    # a field validator reads another sent field's new value
    "info-data-sent-low": ({"low": 7, "high": 9}, OK, None),
    "info-data-sent-low-reversed": ({"high": 9, "low": 7}, OK, None),
    "info-data-sent-low-broken": ({"low": 7, "high": 6}, REFUSED, ("high",)),
    # two refused fields are both named
    "two-refusals": ({"title": "too long", "plain": 5}, REFUSED, None),
}


def stored(Row):
    row = Row(**RAW)
    CALLS.clear()
    return row


def state(row):
    return dict(row.__dict__), set(row.model_fields_set)


@pytest.mark.parametrize("shape", SHAPES)
def test_patch_validates_the_sent_fields_as_the_model_stores_them(shape):
    sent, expected, loc = SHAPES[shape]
    Row = declare()
    try:
        oracle = Row(**RAW | sent)
    except ValidationError:
        oracle = None
    assert (OK if oracle else REFUSED) == expected, "the oracle disagrees with the grid"
    row = stored(Row)
    before = state(row)
    unsent = {n: v for n, v in row.__dict__.items() if n not in sent}

    if expected == REFUSED:
        with pytest.raises(ValidationError) as refused:
            row.patch(sent)
        locs = [error["loc"] for error in refused.value.errors()]
        if loc is None:
            assert sorted(locs) == [("plain",), ("title",)]
        else:
            assert locs == [loc]
        assert state(row) == before  # rule 4
        return

    assert row.patch(sent) == frozenset(sent)
    for name in sent:
        assert row.__dict__[name] == oracle.__dict__[name], name  # as the model stores
    for name, value in unsent.items():
        assert row.__dict__[name] is value, name  # rule 3: the same object
    assert row.model_fields_set == before[1] | set(sent)
    # rules 1 and 2: each validator once, the model's rule once
    assert CALLS.count("rule") == 1
    assert CALLS.count("bang") == ("loud" in sent)
    assert sum(c[0] == "high sees low" for c in CALLS if c != "rule") == (
        "high" in sent
    )
    if "low" in sent and "high" in sent:
        assert ("high sees low", 7) in CALLS  # the earlier sent field's new value


def test_an_unsent_column_breaking_a_tightened_rule_is_left_alone():
    Row = declare()
    row = stored(Row)
    row.__dict__["title"] = "saved before max_length=5"
    row.__dict__["tags"] = ["not", "json", "text"]

    assert row.patch({"plain": "q"}) == {"plain"}
    assert (row.plain, row.title) == ("q", "saved before max_length=5")


def test_an_empty_patch_validates_nothing():
    Row = declare()
    row = stored(Row)
    row.__dict__["ends"] = 0  # the rule would refuse this row
    before = state(row)

    assert row.patch({}) == frozenset()
    assert state(row) == before and CALLS == []


def test_a_field_validator_on_an_unsent_column_does_not_run_as_in_pydantics_assignment():
    """`high_above_low` sits on `high`; a patch that sends only `low` skips it.

    Pydantic's own validated assignment has the same gap, pinned here beside
    it. Such a rule belongs in a `@model_validator`.
    """
    Row = declare()
    with pytest.raises(ValidationError):
        Row(**RAW | {"low": 99, "high": 5})  # the whole model refuses it
    row = stored(Row)

    assert row.patch({"low": 99}) == {"low"}  # the gap: accepted
    assert (row.low, row.high) == (99, 5)

    class Plain(BaseModel):
        model_config = ConfigDict(validate_assignment=True)
        low: int = 0
        high: int = 5

        @field_validator("high")
        @classmethod
        def high_above_low(cls, value, info):
            if value <= info.data["low"]:
                raise ValueError("high must be above low")
            return value

    plain = Plain()
    plain.low = 99  # pydantic accepts it too
    assert (plain.low, plain.high) == (99, 5)


def test_a_field_validator_sees_a_later_sent_field_as_stored():
    """`info.data` holds a later field's stored value, as assignment gives it.

    The constructor gives a validator no later field at all, so no validator
    written for it reads one.
    """
    Row = declare()
    row = stored(Row)
    row.patch({"low": 1, "high": 9})
    assert ("low sees high", 5) in CALLS


def _tree() -> type[Model]:
    class Tree(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str = Field(default="", max_length=8)
        kids: list["Tree"] = Field(default_factory=list)

    return Tree


def test_a_model_that_refers_to_itself_is_patched():
    Tree = _tree()

    # Its schema reaches the fields through a reference to its own definition.
    schema = Tree.__pydantic_core_schema__
    assert schema["type"] == "definitions"
    assert schema["schema"]["type"] == "definition-ref"
    tree = Tree(id=1, name="root")

    assert tree.patch({"name": "trunk", "kids": [{"name": "leaf"}]}) == {
        "name",
        "kids",
    }
    assert (tree.name, [kid.name for kid in tree.kids]) == ("trunk", ["leaf"])
    with pytest.raises(ValidationError):
        tree.patch({"name": "far too long"})


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_a_model_that_refers_to_itself_is_stored_patched_and_read_back(db_url):
    import ferro

    Tree = _tree()
    # Its columns are read through the reference to its own definition.
    assert list(Tree.__ferro_columns__) == ["id", "name", "kids"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        tree = await Tree.create(name="root")
        await tree.save(only=tree.patch({"kids": [{"name": "leaf"}]}))
    async with ferro.engines.session():
        assert [kid.name for kid in (await Tree.get(tree.id)).kids] == ["leaf"]


TREE = """
class Tree(Model):
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(default="", max_length=8)
    kids: list["Tree"] = Field(default_factory=list)
"""


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.usefixtures("isolated_imports", "clean_registry")
async def test_every_emitter_gives_a_model_that_refers_to_itself_the_same_columns(
    project, pkg, db_url, db_backend
):
    import json

    import ferro
    from ferro._core import _live_schema_ir, _plan_from_ir
    from ferro.migrations.alembic import get_metadata
    from tests.test_migrate_new import run, statements, write_config, write_models

    write_config(project, pkg, f'["{db_backend}"]')
    write_models(project, pkg, TREE)
    assert run("migrate", "new", "tree") == 0
    migration = project / "migrations/0001_tree"
    snapshot = (migration / "ir.json").read_text()

    # The generator's snapshot lists the columns build_column_specs gives.
    (model,) = json.loads(snapshot)["payload"]["models"]
    assert {c["name"]: c["logical_type"] for c in model["columns"]} == {
        "id": "integer",
        "name": "string",
        "kids": "json",
    }
    # The Alembic bridge renders the same envelope.
    assert set(get_metadata().tables["tree"].columns.keys()) == {"id", "name", "kids"}

    await ferro.connect(db_url)
    report = await ferro.create_tables()

    # The generated up file is what the create pass ran, and the snapshot
    # describes exactly the table it built: column names and types alike.
    assert statements(migration / f"01_schema.up.{db_backend}.sql") == [
        s.sql for s in report.statements if s.role == "schema"
    ]
    live, facts = await _live_schema_ir(None, snapshot)
    plan = _plan_from_ir(
        live, snapshot, db_backend, '{"destructive": true}', facts_json=facts
    )
    assert json.loads(plan)["operations"] == []


def _tree_body(Tree: type[Model], kind: str) -> type:
    """A model input over `Tree` listing its name and its kids, of the given kind."""
    base = ModelInput if kind == "write" else ModelUpdate

    class TreeBody(base[Tree]):
        name: str
        kids: list[Tree]  # ty: ignore[invalid-type-form]

    return TreeBody


@pytest.mark.parametrize("kind", ["write", "update"])
def test_a_model_input_over_a_model_that_refers_to_itself_has_a_json_schema(kind):
    Tree = _tree()

    schema = TypeAdapter(_tree_body(Tree, kind)).json_schema()

    assert list(schema["properties"]) == ["name", "kids"]
    assert schema["properties"]["name"]["maxLength"] == 8
    # The kids are Trees, read from the model's own definition.
    kids = schema["properties"]["kids"]["items"]["$ref"].rsplit("/", 1)[-1]
    assert set(schema["$defs"][kids]["properties"]) == {"id", "name", "kids"}


def test_a_fastapi_app_taking_a_model_input_over_a_model_that_refers_to_itself_starts():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from ferro.rest.fastapi import install

    Tree = _tree()
    TreeDraft = _tree_body(Tree, "write")
    app = FastAPI()

    @app.post("/trees")
    async def plant(body: TreeDraft) -> dict:  # ty: ignore[invalid-type-form]
        tree = body.create_instance()
        return {"name": tree.name, "kids": [kid.name for kid in tree.kids]}

    install(app)
    with TestClient(app) as client:
        assert "/trees" in client.get("/openapi.json").json()["paths"]
        planted = client.post("/trees", json={"name": "oak", "kids": [{"name": "ash"}]})

    assert planted.json() == {"name": "oak", "kids": ["ash"]}


def test_a_patch_after_the_models_schema_is_rebuilt_checks_the_new_schema():
    from annotated_types import Le

    Row = declare()
    row = stored(Row)
    assert row.patch({"starts": 7}) == {"starts"}

    Row.model_fields["starts"].metadata.append(Le(5))
    Row.model_rebuild(force=True)

    with pytest.raises(ValidationError, match="less than or equal to 5"):
        row.patch({"starts": 6})
    assert row.starts == 7


def test_a_before_model_validator_that_drops_a_sent_field_is_refused_naming_it():
    class Trip(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str = ""

        @model_validator(mode="before")
        @classmethod
        def _drops_name(cls, data):
            return {key: value for key, value in data.items() if key != "name"}

    trip = Trip.model_construct(id=1, name="n")

    with pytest.raises(TypeError) as refused:
        trip.patch({"name": "x"})

    assert str(refused.value) == (
        "patch() cannot read the row the model validator Trip._drops_name "
        "returned: it is a dict without name, and patch() needs a dict holding "
        "every field it sends. Change Trip._drops_name to return the row it was "
        "given as a dict, with every field in it."
    )
    assert trip.name == "n"


def test_what_each_model_validator_mode_gets():
    seen: dict[str, Any] = {}

    class Trip(Model):
        model_config = ConfigDict(str_strip_whitespace=True)

        id: int | None = Field(default=None, primary_key=True)
        starts: int
        ends: int
        tags: Json[list[str]] = "[]"
        name: str = "n"

        @model_validator(mode="before")
        @classmethod
        def before(cls, data):
            seen.setdefault("order", []).append("before")
            seen["before"] = dict(data)
            return data

        @model_validator(mode="wrap")
        @classmethod
        def wrap(cls, data, handler):
            seen.setdefault("order", []).append("wrap")
            seen["wrap in"] = dict(data)
            out = handler(data)
            seen["wrap out"] = (type(out).__name__, out.starts, out.ends)
            return out

        @model_validator(mode="after")
        def after(self):
            seen.setdefault("order", []).append("after")
            seen["after"] = (type(self).__name__, self.starts, self.ends, self.tags)
            return self

    trip = Trip(id=1, starts=3, ends=10, tags='["a"]')
    seen.clear()

    assert trip.patch({"starts": "50", "ends": 60, "name": " x "}) == {
        "starts",
        "ends",
        "name",
    }
    # Each runs once, in pydantic's order, on the whole row.
    assert seen["order"] == ["wrap", "before", "after"]
    # before and wrap: stored values for unsent columns, raw values for sent ones.
    whole_raw = {"id": 1, "starts": "50", "ends": 60, "tags": ["a"], "name": " x "}
    assert seen["before"] == seen["wrap in"] == whole_raw
    assert seen["wrap out"] == ("Trip", 50, 60)
    assert seen["after"] == ("Trip", 50, 60, ["a"])
    assert (trip.starts, trip.name) == (50, "x")  # the model's config applies


# -- a sent column holding a Pydantic model, by how that model spells its fields --


class NoAlias(BaseModel):
    max_width: int


class Generated(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, serialize_by_alias=True)

    max_width: int


class Aliased(BaseModel):
    max_width: int = PydanticField(alias="maxWidth")


class ByName(BaseModel):
    model_config = ConfigDict(validate_by_name=True)

    max_width: int = PydanticField(alias="maxWidth")


class Split(BaseModel):
    max_width: int = PydanticField(
        validation_alias="inWidth", serialization_alias="outWidth"
    )


class SplitWithChoices(BaseModel):
    max_width: int = PydanticField(
        validation_alias=AliasChoices("inWidth", "outWidth"),
        serialization_alias="outWidth",
    )


class Blob(BaseModel):
    data: Base64Bytes


NESTED = {
    "no-alias": NoAlias(max_width=3),
    "alias-generator": Generated(maxWidth=3),
    "plain-alias": Aliased(maxWidth=3),
    "validate-by-name": ByName(maxWidth=3),
    "split-aliases": Split(inWidth=3),
    "split-with-choices": SplitWithChoices(inWidth=3),
    "base64": Blob(data=b"aGk="),
}
"""A nested model per way it spells its fields, each built as a client would."""

HOLDERS = {
    "bare": (lambda cls: cls | None, lambda v: v),
    "in-list": (lambda cls: list[cls] | None, lambda v: [v]),
    "in-dict": (lambda cls: dict[str, cls] | None, lambda v: {"k": v}),
}
"""How the column holds the nested model, and how its value wraps one."""


@pytest.mark.parametrize("holder", HOLDERS)
@pytest.mark.parametrize("nested", NESTED)
def test_a_sent_column_holding_a_model_stores_it_whatever_its_alias_spelling(
    nested, holder
):
    typed, wrap = HOLDERS[holder]
    value = wrap(NESTED[nested])
    annotation = typed(type(NESTED[nested]))

    class Lamp(Model):
        id: int | None = Field(default=None, primary_key=True)
        shade: annotation = None  # ty: ignore[invalid-type-form]

    lamp = Lamp(id=1)

    # A nested model is handed over as the instance it is, so how it spells
    # its fields never matters: the split aliases are read as the rest are.
    sent = {"shade": value}

    assert lamp.patch(sent) == {"shade"}
    assert lamp.shade == value


def test_a_model_with_an_alias_generator_is_patched_by_field_name():
    class Profile(Model):
        model_config = ConfigDict(alias_generator=to_camel, validate_by_name=True)

        id: int | None = Field(default=None, primary_key=True)
        full_name: str = Field(default="", max_length=8)
        tags: Json[list[str]] = "[]"

    profile = Profile(id=1, fullName="Ada")

    assert profile.patch({"full_name": "Grace", "tags": '["x"]'}) == {
        "full_name",
        "tags",
    }
    assert (profile.full_name, profile.tags) == ("Grace", ["x"])
    with pytest.raises(ValidationError) as refused:
        profile.patch({"full_name": "far too long"})
    assert refused.value.errors()[0]["input"] == "far too long"
    assert profile.full_name == "Grace"
