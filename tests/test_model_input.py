"""A write DTO's model input: a class whose instance is an accepted body.

`class ArticleDraft(ModelInput[Article])` lists the columns a client may send.
Building one, by hand, through `TypeAdapter` or as a FastAPI route's body,
checks the keys and keeps the values unvalidated; `create_instance()` hands
them to the model, which validates the whole new row once. Every test
compares with the model's own constructor, which is the oracle.
"""

import copy
import datetime as dt
import pickle
import re
import types
from typing import Annotated, Any, ClassVar

import pytest
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    Base64Bytes,
    Base64Encoder,
    BaseModel,
    ConfigDict,
    EncodedBytes,
    Json,
    PrivateAttr,
    SecretStr,
    TypeAdapter,
    ValidationError,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

import ferro
from ferro import Field, Model, ModelInput, Write, create_dto, fn
from ferro.model_input import refused_by_model_input


def _shout(title: str) -> str:
    if not title:
        raise ValueError("title is empty")
    return title


class Card(BaseModel):
    number: str
    brand: str = "visa"


VALIDATED: list[dict[str, Any]] = []
"""Each row the `Article` model's `before` validator saw."""


class Article(Model):
    __ferro_dtos__ = {
        "ArticleCreate": Write(lambda article: (article.body, article.title))
    }

    id: int | None = Field(default=None, primary_key=True)
    title: Annotated[str, AfterValidator(_shout)] = Field(max_length=80)
    body: str = ""
    tags: Json[list[str]] = []
    blob: Base64Bytes | None = None
    card: Card | None = None
    owner_id: int = 0
    is_admin: bool = False

    @model_validator(mode="before")
    @classmethod
    def _count(cls, data: Any) -> Any:
        VALIDATED.append(dict(data))
        return data


class ArticleDraft(ModelInput[Article]):
    body: str
    title: Annotated[str, AfterValidator(_shout)]


class ArticleFull(ModelInput[Article]):
    title: Annotated[str, AfterValidator(_shout)]
    body: str
    tags: Json[list[str]]
    blob: Base64Bytes | None
    card: Card | None


def _declared(name: str, model: type[Model], annotations: dict[str, Any]) -> Any:
    """`class <name>(ModelInput[<model>])` with `annotations` as its body."""
    return types.new_class(
        name,
        (ModelInput[model],),
        {},
        lambda namespace: namespace.update(
            {"__annotations__": annotations, "__module__": __name__}
        ),
    )


def _state(instance: Model) -> tuple[Any, ...]:
    return (
        instance.model_dump(),
        instance.__pydantic_fields_set__,
        instance.__pydantic_private__,
        instance.__pydantic_extra__,
    )


# A FastAPI route takes the class itself as its body.


def test_a_fastapi_route_takes_the_class_as_its_json_body():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    received: list[ArticleDraft] = []
    app = FastAPI()

    @app.post("/articles")
    async def create(body: ArticleDraft) -> dict[str, int]:
        received.append(body)
        return {"owner_id": body.create_instance(owner_id=9).owner_id}

    by_hand = ArticleDraft(title="t", body="b")
    with TestClient(app) as client:
        accepted = client.post("/articles", json={"title": "t", "body": "b"})
        refused = client.post("/articles", json={"title": "t", "is_admin": True})
        document = app.openapi()

    assert accepted.status_code == 200, accepted.text
    [body] = received
    assert type(body) is ArticleDraft
    assert body.as_builtins() == by_hand.as_builtins() == {"title": "t", "body": "b"}
    assert body.create_instance(owner_id=9) == by_hand.create_instance(owner_id=9)
    assert body.create_instance(owner_id=9) == Article(title="t", body="b", owner_id=9)
    assert refused.status_code == 422
    assert [(e["loc"], e["type"]) for e in refused.json()["detail"]] == [
        (["body", "is_admin"], "extra_forbidden")
    ]
    assert len(received) == 1
    operation = document["paths"]["/articles"]["post"]
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ArticleDraft"
    }
    assert not operation.get("parameters")
    assert "ArticleDraft" in document["components"]["schemas"]
    assert "Card" not in document["components"]["schemas"]


class Secret(BaseModel):
    pin: str
    internal_score: int


class Vault(Model):
    id: int | None = Field(default=None, primary_key=True)
    name: str = ""
    secret: Secret | None = None
    card: Card | None = None


class VaultName(ModelInput[Vault]):
    name: str


class VaultCard(ModelInput[Vault]):
    card: Card | None


def test_a_route_publishes_only_the_schemas_of_the_fields_its_body_lists():
    from fastapi import FastAPI

    app = FastAPI()

    @app.post("/vaults")
    async def create(body: VaultName) -> None: ...

    @app.post("/cards")
    async def attach(body: VaultCard) -> None: ...

    schemas = app.openapi()["components"]["schemas"]

    assert "Secret" not in schemas
    assert "internal_score" not in str(schemas)
    assert schemas["VaultName"]["properties"] == {
        "name": Vault.model_json_schema()["properties"]["name"]
    }
    assert schemas["Card"] == Vault.model_json_schema()["$defs"]["Card"]


# A body's attributes are its methods: its values change only by a new body.


@pytest.mark.parametrize(
    "made",
    [ArticleDraft, Article.dtos()["ArticleCreate"]],
    ids=["declared", "generated"],
)
def test_a_body_takes_no_attribute_so_its_values_cannot_drift(made):
    body = made(title="t", body="b")

    with pytest.raises(AttributeError):
        body.title = "changed"
    with pytest.raises(AttributeError):
        body.anything = 1

    assert not hasattr(body, "__dict__")
    assert body["title"] == "t"
    assert body.create_instance().title == "t"


# A body made from a client's values saves and fetches back equal.

SENT = {
    "title": "Hi",
    "body": "b",
    "tags": '["a", "b"]',
    "blob": "aGk=",
    "card": {"number": "4242"},
}


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_an_instance_from_a_body_saves_and_fetches_back_equal(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    article = ArticleFull(**SENT).create_instance(owner_id=9)

    assert article == Article(**SENT, owner_id=9)
    assert (article.tags, article.blob, article.card) == (
        ["a", "b"],
        b"hi",
        Card(number="4242"),
    )
    async with ferro.engines.session():
        await article.save()
    async with ferro.engines.session():
        fetched = await Article.get(article.id)
    assert fetched == article
    assert (fetched.tags, fetched.blob, fetched.card) == (
        ["a", "b"],
        b"hi",
        Card(number="4242"),
    )


# The key check: an unlisted or unknown key is refused before the model runs.


def _made(sent: dict[str, Any], way: str) -> ArticleDraft:
    import json

    adapter = TypeAdapter(ArticleDraft)
    if way == "construction":
        return ArticleDraft(**sent)
    if way == "validate_python":
        return adapter.validate_python(sent)
    return adapter.validate_json(json.dumps(sent).encode())


WAYS = ["construction", "validate_python", "validate_json"]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("key", ["is_admin", "nope"])
def test_an_unlisted_or_unknown_key_is_refused_before_the_model_runs(way, key):
    VALIDATED.clear()

    with pytest.raises(ValidationError) as refused:
        _made({"title": "t", key: True}, way)

    assert [(e["type"], e["loc"]) for e in refused.value.errors()] == [
        ("extra_forbidden", (key,))
    ]
    assert VALIDATED == []


@pytest.mark.parametrize("way", WAYS)
def test_every_way_of_making_a_body_gives_an_instance_of_the_class(way):
    body = _made({"title": "t"}, way)

    assert type(body) is ArticleDraft
    assert dict(body) == {"title": "t"}


def test_construction_names_the_dto_in_its_refusal():
    with pytest.raises(ValidationError) as refused:
        ArticleDraft(title="t", is_admin=True)

    assert refused.value.title == "ArticleDraft"


def test_malformed_json_bytes_are_refused_as_invalid_json():
    with pytest.raises(ValidationError) as refused:
        TypeAdapter(ArticleDraft).validate_json(b"{not json")

    assert [e["type"] for e in refused.value.errors()] == ["json_invalid"]


# A model refusal is the model's own, with a note and a marker.

NOTE = (
    "ArticleDraft refused this body. To answer it as the framework's validation "
    "response, call ferro.rest.fastapi.install(app) on FastAPI, or add "
    "FerroPlugin() from ferro.rest.litestar to your Litestar app."
)


def test_a_model_refusal_through_a_body_is_marked_and_carries_the_note():
    draft = ArticleDraft(title=5, body="b")
    with pytest.raises(ValidationError) as through_body:
        draft.create_instance(owner_id=9)
    with pytest.raises(ValidationError) as constructed:
        Article(title=5, body="b", owner_id=9)

    assert type(through_body.value) is type(constructed.value)
    assert through_body.value.errors() == constructed.value.errors()
    assert through_body.value.__notes__ == [NOTE]
    assert refused_by_model_input(through_body.value) is draft
    assert not hasattr(constructed.value, "__notes__")
    assert refused_by_model_input(constructed.value) is None
    assert refused_by_model_input(ValueError("x")) is None


@pytest.mark.parametrize(
    "sent", [{"title": 5}, {"title": ""}], ids=["wrong-type", "validator"]
)
def test_a_bad_value_is_refused_with_the_constructors_errors(sent):
    with pytest.raises(ValidationError) as through_body:
        ArticleDraft(**sent).create_instance(owner_id=9)
    with pytest.raises(ValidationError) as constructed:
        Article(**sent, owner_id=9)

    # A validator's ValueError is a new object each time; compare it as text.
    assert through_body.value.json() == constructed.value.json()


# create_instance validates the merged row once, as the constructor does.

AT = dt.datetime(2026, 3, 1, 15, 0, tzinfo=dt.UTC)
NUMBER = "4111111111111111"
SEEN: list[tuple[str, dict[str, Any]]] = []


class MaskedCard(BaseModel):
    number: str

    @field_serializer("number")
    def _mask(self, value: str) -> str:
        return "****" + value[-4:]


class Entry(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    at: dt.datetime | None = Field(default=None, strict=True)
    token: SecretStr | None = None
    card: MaskedCard | None = None
    owner_id: int = Field(default=0, alias="ownerId")
    _note: str = PrivateAttr(default="n")

    @model_validator(mode="before")
    @classmethod
    def _shout(cls, data: Any) -> Any:
        SEEN.append(("before", dict(data)))
        return {**data, "title": data["title"].upper()}

    @field_validator("owner_id")
    @classmethod
    def _sees(cls, value: int, info: Any) -> int:
        SEEN.append(("owner_id", dict(info.data)))
        return value


class EntryDraft(ModelInput[Entry]):
    title: str


class EntryTimed(ModelInput[Entry]):
    title: str
    at: dt.datetime | None


class EntryOwned(ModelInput[Entry]):
    title: str
    owner_id: int


@pytest.mark.parametrize("way", ["construction", "validate_json"])
def test_create_instance_validates_the_merged_row_once_as_the_constructor_does(way):
    body = (
        EntryDraft(title="t")
        if way == "construction"
        else TypeAdapter(EntryDraft).validate_json(b'{"title": "t"}')
    )
    server = {
        "at": AT,
        "token": SecretStr("s3cret"),
        "card": MaskedCard(number=NUMBER),
        "owner_id": 9,
    }
    SEEN.clear()

    made = body.create_instance(**server)
    seen = list(SEEN)
    SEEN.clear()
    built = Entry(
        title="t",
        at=AT,
        token=SecretStr("s3cret"),
        card=MaskedCard(number=NUMBER),
        ownerId=9,
    )

    assert seen == SEEN
    assert [kind for kind, _ in seen].count("before") == 1
    assert made == built
    assert _state(made) == _state(built)
    assert made.owner_id == 9
    assert made.token is not None and made.token.get_secret_value() == "s3cret"
    assert made.card is not None and made.card.number == NUMBER


def test_a_strict_column_sent_as_json_text_is_refused_as_fastapi_refuses_it():
    body = TypeAdapter(EntryTimed).validate_json(
        b'{"title": "t", "at": "2026-03-01T15:00:00Z"}'
    )

    with pytest.raises(ValidationError) as refused:
        body.create_instance()

    assert [e["type"] for e in refused.value.errors()] == ["datetime_type"]


def test_a_server_value_the_client_sent_or_no_field_takes_is_refused():
    with pytest.raises(TypeError) as sent:
        ArticleDraft(title="t").create_instance(title="u")
    with pytest.raises(TypeError) as unknown:
        ArticleDraft(title="t").create_instance(nope=1)

    assert str(sent.value) == (
        "ArticleDraft.create_instance(title=...) sets title, which the client "
        "sent in the body: leave title out of ArticleDraft, or out of "
        "create_instance()."
    )
    assert str(unknown.value) == (
        "ArticleDraft.create_instance(nope=...) names no field of Article: pass "
        "only Article's fields as server values."
    )


def test_as_builtins_returns_the_clients_values_by_field_name():
    body = EntryOwned(**{"title": "t", "ownerId": 3})

    assert dict(body) == {"title": "t", "ownerId": 3}
    assert body.as_builtins() == {"title": "t", "owner_id": 3}
    assert body.create_instance().owner_id == 3


# The keys a client may send for a field are the keys the model's validator takes.


class AliasPlain(Model):
    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(default=0, alias="ownerId")


class AliasValidation(Model):
    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(default=0, validation_alias="ownerId")


class AliasChoice(Model):
    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(default=0, validation_alias=AliasChoices("ownerId", "owner"))


class AliasOnePath(Model):
    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(default=0, validation_alias=AliasPath("ownerId"))


class AliasGenerated(Model):
    model_config = ConfigDict(alias_generator=to_camel)

    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = 0


class AliasByName(Model):
    model_config = ConfigDict(validate_by_name=True)

    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(default=0, alias="ownerId")


class AliasOff(Model):
    model_config = ConfigDict(validate_by_alias=False, validate_by_name=True)

    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(default=0, alias="ownerId")


ALIAS_MODELS = [
    AliasPlain,
    AliasValidation,
    AliasChoice,
    AliasOnePath,
    AliasGenerated,
    AliasByName,
    AliasOff,
]


def _constructor_takes(model: type[Model], key: str) -> bool:
    try:
        made = model(**{key: 7})
    except ValidationError:
        return False
    assert made.owner_id == 7  # ty: ignore[unresolved-attribute]
    return True


@pytest.mark.parametrize("model", ALIAS_MODELS, ids=lambda model: model.__name__)
@pytest.mark.parametrize("key", ["ownerId", "owner", "owner_id"])
def test_a_key_is_accepted_exactly_when_the_models_constructor_takes_it(model, key):
    owner_input = create_dto(
        f"{model.__name__}Input", model, Write(lambda row: (row.owner_id,))
    )

    try:
        body = owner_input(**{key: 7})
    except ValidationError as refused:
        assert [(e["type"], e["loc"]) for e in refused.errors()] == [
            ("extra_forbidden", (key,))
        ]
        assert not _constructor_takes(model, key)
    else:
        assert _constructor_takes(model, key)
        assert body.as_builtins() == {"owner_id": 7}


class AliasByNameLoose(Model):
    model_config = ConfigDict(validate_by_name=True, extra="ignore")

    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(default=0, alias="ownerId")


@pytest.mark.parametrize("model", ALIAS_MODELS, ids=lambda model: model.__name__)
def test_the_json_schema_lists_a_field_under_a_key_the_body_accepts(model):
    owner_input = create_dto(
        f"{model.__name__}Input", model, Write(lambda row: (row.owner_id,))
    )

    [key] = TypeAdapter(owner_input).json_schema()["properties"]

    assert key == owner_input.__ferro_accepted__["owner_id"][0]
    assert owner_input(**{key: 7}).as_builtins() == {"owner_id": 7}
    assert _constructor_takes(model, key)


def test_a_body_that_takes_no_alias_documents_the_field_name():
    owner_input = create_dto(
        "AliasOffInput", AliasOff, Write(lambda row: (row.owner_id,))
    )

    schema = TypeAdapter(owner_input).json_schema()

    assert schema["properties"] == {
        "owner_id": {"default": 0, "title": "Owner Id", "type": "integer"}
    }


def test_two_keys_of_one_field_give_the_value_the_model_takes():
    strict_input = create_dto(
        "AliasByNameInput", AliasByName, Write(lambda row: (row.owner_id,))
    )
    loose_input = create_dto(
        "AliasByNameLooseInput", AliasByNameLoose, Write(lambda row: (row.owner_id,))
    )

    loose = loose_input(ownerId=1, owner_id=2)
    strict = strict_input(ownerId=1, owner_id=2)

    assert loose.as_builtins() == strict.as_builtins() == {"owner_id": 1}
    assert AliasByNameLoose(ownerId=1, owner_id=2).owner_id == 1
    assert loose.create_instance().owner_id == 1
    # A model that forbids extra keys refuses the second one itself.
    with pytest.raises(ValidationError) as through_body:
        strict.create_instance()
    with pytest.raises(ValidationError) as constructed:
        AliasByName(ownerId=1, owner_id=2)
    assert through_body.value.errors() == constructed.value.errors()


class Tangled(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = ""
    nested: int = Field(default=0, validation_alias=AliasPath("a", "b"))
    shared: int = Field(default=0, alias="title")


@pytest.mark.parametrize(
    ("field", "fix"),
    [
        (
            "nested",
            "Tangled.nested, which Tangled reads from the nested path a.b, and no "
            "key check can follow a nested path: drop that alias form from "
            "Tangled.nested, or leave nested out of {dto} and set it as a server "
            "value, create_instance(nested=...).",
        ),
        (
            "shared",
            "Tangled.shared, which Tangled reads from the key 'title', as it reads "
            "Tangled.title, so no key check can tell them apart: drop that alias "
            "form from Tangled.shared, or leave shared out of {dto} and set it as a "
            "server value, create_instance(shared=...).",
        ),
    ],
)
def test_an_alias_no_key_check_can_honour_is_refused_when_the_dto_is_made(field, fix):
    with pytest.raises(TypeError) as declared:
        _declared("TangledDraft", Tangled, {field: int})
    with pytest.raises(TypeError) as made:
        create_dto(
            "TangledMade", Tangled, Write(eval(f"lambda tangled: (tangled.{field},)"))
        )

    assert str(declared.value) == f"TangledDraft lists {fix.format(dto='TangledDraft')}"
    assert str(made.value) == f"TangledMade lists {fix.format(dto='TangledMade')}"


class Pathed(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = ""
    nested: int = Field(default=0, validation_alias=AliasPath("a", "b"))


def test_a_server_value_reaches_a_field_read_from_a_nested_path():
    draft = create_dto("PathedTitle", Pathed, Write(lambda pathed: (pathed.title,)))

    made = draft(title="t").create_instance(nested=4)

    assert made == Pathed.model_validate({"title": "t", "a": {"b": 4}})
    assert made.nested == 4


# A write body is not an update and not a validated object.


def test_update_instance_on_a_write_body_is_refused_naming_the_fix():
    with pytest.raises(TypeError) as refused:
        ArticleDraft(title="t").update_instance(Article(id=1, title="t"))

    assert str(refused.value) == (
        "ArticleDraft is a write DTO: build a new row with "
        "body.create_instance(**server_values); to change a row, declare an "
        "Update DTO and call its update_instance(row)."
    )


def test_reading_a_listed_field_as_an_attribute_names_the_fix():
    body = ArticleDraft(title="Hi", body="b")
    owned = EntryOwned(**{"title": "t", "ownerId": 3})

    with pytest.raises(AttributeError) as listed:
        body.title  # noqa: B018
    with pytest.raises(AttributeError) as unknown:
        body.nope  # ty: ignore[unresolved-attribute]  # noqa: B018
    with pytest.raises(AttributeError) as alias_only:
        owned.owner_id  # noqa: B018

    assert str(listed.value) == (
        'ArticleDraft.title is not validated yet. Read body["title"] for the value '
        "sent, or body.create_instance().title for the validated one."
    )
    assert (listed.value.name, listed.value.obj) == ("title", body)
    assert str(unknown.value) == "'ArticleDraft' object has no attribute 'nope'"
    assert (unknown.value.name, unknown.value.obj) == ("nope", body)
    assert str(alias_only.value) == (
        "EntryOwned.owner_id is not validated yet. Read "
        'body.as_builtins()["owner_id"] for the value sent, or '
        "body.create_instance().owner_id for the validated one."
    )
    assert not hasattr(body, "title")


def test_a_body_copies_pickles_and_validates_through_a_type_adapter():
    body = ArticleDraft(title="Hi", body="b")

    twins = [
        copy.copy(body),
        copy.deepcopy(body),
        pickle.loads(pickle.dumps(body)),
        TypeAdapter(ArticleDraft).validate_python({"title": "Hi", "body": "b"}),
    ]

    for twin in twins:
        assert type(twin) is ArticleDraft
        assert twin == body
        assert list(twin.items()) == [("title", "Hi"), ("body", "b")]
        assert twin.create_instance(owner_id=9) == Article(
            title="Hi", body="b", owner_id=9
        )


# What a DTO says about itself.


class Odd(Model):
    id: int | None = Field(default=None, primary_key=True)
    dto_kind: str = ""


class OddDraft(ModelInput[Odd]):
    dto_kind: str


def test_a_dto_class_says_what_it_is_and_a_body_does_not():
    generated = Article.dtos()["ArticleCreate"]

    assert (
        ArticleDraft.dto_name,
        ArticleDraft.dto_kind,
        ArticleDraft.dto_model,
        ArticleDraft.dto_columns,
    ) == ("ArticleDraft", "write", Article, ("title", "body"))
    assert (
        generated.dto_name,
        generated.dto_kind,
        generated.dto_model,
        generated.dto_columns,
    ) == ("ArticleCreate", "write", Article, ("title", "body"))
    with pytest.raises(AttributeError):
        ArticleDraft(title="t").dto_name  # ty: ignore[unresolved-attribute]  # noqa: B018
    assert OddDraft.dto_kind == "write"
    assert OddDraft(dto_kind="x").as_builtins() == {"dto_kind": "x"}


def test_a_model_input_is_a_mapping_and_not_a_pydantic_model():
    import collections.abc

    for made in (ArticleDraft, Article.dtos()["ArticleCreate"]):
        assert issubclass(made, ModelInput)
        assert issubclass(made, collections.abc.Mapping)
        assert not issubclass(made, BaseModel)


# The JSON schema is cut from the model's own.


def test_the_json_schema_is_cut_from_the_models_own():
    schema = TypeAdapter(ArticleFull).json_schema()
    whole = Article.model_json_schema()

    assert schema["title"] == "ArticleFull"
    assert schema["type"] == "object"
    assert list(schema["properties"]) == ["title", "body", "tags", "blob", "card"]
    for key, entry in schema["properties"].items():
        assert entry == whole["properties"][key]
    assert schema["required"] == ["title"]
    assert schema["additionalProperties"] is False
    assert schema["$defs"] == {"Card": whole["$defs"]["Card"]}
    assert "is_admin" not in str(schema)
    assert "owner_id" not in str(schema)


class Node(BaseModel):
    children: list["Node"] = []


class Hidden(BaseModel):
    inner: list["Hidden"] = []


class Tree(Model):
    id: int | None = Field(default=None, primary_key=True)
    root: Node | None = None
    hidden: Hidden | None = None


class TreeRoot(ModelInput[Tree]):
    root: Node | None


def test_a_recursive_field_brings_its_own_definition_and_no_other():
    schema = TypeAdapter(TreeRoot).json_schema()
    whole = Tree.model_json_schema()

    assert schema["properties"] == {"root": whole["properties"]["root"]}
    assert schema["$defs"] == {"Node": whole["$defs"]["Node"]}


# A declared class: each field restates the model's type, options set aside.


class Typed(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: Annotated[str, AfterValidator(_shout)] = ""
    blob: Base64Bytes = b""
    tags: Json[list[str]] = []


NAMESPACE = {
    "ModelInput": ModelInput,
    "Typed": Typed,
    "Annotated": Annotated,
    "AfterValidator": AfterValidator,
    "_shout": _shout,
    "Base64Bytes": Base64Bytes,
    "EncodedBytes": EncodedBytes,
    "Base64Encoder": Base64Encoder,
    "Json": Json,
}


def _declare(line: str) -> None:
    exec(f"class TypedDraft(ModelInput[Typed]):\n    {line}\n", dict(NAMESPACE))


@pytest.mark.parametrize(
    ("line", "declared", "expected"),
    [
        ("id: int", "int", "int | None"),
        ("title: str", "str", "Annotated[str, AfterValidator(_shout)]"),
        ("blob: bytes", "bytes", "Base64Bytes"),
        ("tags: list[str]", "list[str]", "Json[list[str]]"),
        ("title: int", "int", "Annotated[str, AfterValidator(_shout)]"),
    ],
)
def test_a_field_declared_unlike_the_model_is_refused_with_the_line_to_write(
    line, declared, expected
):
    field = line.split(":")[0]

    with pytest.raises(TypeError) as refused:
        _declare(line)

    assert str(refused.value) == (
        f"TypedDraft.{field} is declared {declared}, but Typed types it "
        f"{expected}. Write `{field}: {expected}`."
    )
    written = re.search(r"Write `(.+)`\.$", str(refused.value))
    assert written is not None
    _declare(written.group(1))


class Optioned(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=80, unique=True)


class OptionedAnnotated(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: Annotated[str, Field(max_length=80, unique=True)]


@pytest.mark.parametrize("model", [Optioned, OptionedAnnotated])
def test_a_field_need_not_repeat_the_models_options(model):
    draft = _declared("OptionedDraft", model, {"title": str})

    assert draft.dto_columns == ("title",)
    assert draft(title="t").create_instance() == model(title="t")


class Sheet(Model):
    __ferro_dtos__ = {"SheetCreate": Write(lambda sheet: (sheet.title,))}

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=80)
    body: str = ""
    word_count: int = Field(generated=lambda sheet: fn.length(sheet.body))


class SheetDraft(ModelInput[Sheet]):
    title: str


class Mixin:
    pass


def _refusal_of(source: str) -> str:
    namespace = {
        "ModelInput": ModelInput,
        "Sheet": Sheet,
        "SheetDraft": SheetDraft,
        "Mixin": Mixin,
        "Annotated": Annotated,
        "ClassVar": ClassVar,
        "Field": Field,
    }
    with pytest.raises(TypeError) as refused:
        exec(source, namespace)
    return str(refused.value)


OPTION = (
    "SheetDraft.title carries an option or a default; Sheet holds the field's "
    "options. Write `title: str`."
)
NOT_A_COLUMN = (
    "SheetDraft.{name} is {what}, which is not a column of Sheet: a model input "
    "lists its model's columns by annotation and nothing else. To accept a value "
    "that is not a column, write a class of your own and hand its column values "
    "to the input, as TypeAdapter(SheetDraft).validate_python(values)."
)
BODIES = {
    "default": ('title: str = "x"', OPTION),
    "field": ("title: str = Field(max_length=80)", OPTION),
    "annotated": ("title: Annotated[str, Field(max_length=80)]", OPTION),
    "method": (
        "title: str\n    def shout(self):\n        return 1",
        NOT_A_COLUMN.format(name="shout", what="a method"),
    ),
    "classvar": (
        "title: str\n    limit: ClassVar[int] = 3",
        NOT_A_COLUMN.format(name="limit", what="a ClassVar"),
    ),
    "attribute": (
        "title: str\n    limit = 3",
        NOT_A_COLUMN.format(name="limit", what="an attribute"),
    ),
    "no-field": (
        '"""Only a docstring."""',
        "SheetDraft lists no column: declare each column it takes by annotation, "
        "written as Sheet declares it, such as `title: str`.",
    ),
}


@pytest.mark.parametrize("body", list(BODIES))
def test_a_declared_class_body_holds_annotated_columns_only(body):
    source, message = BODIES[body]

    assert (
        _refusal_of(f"class SheetDraft(ModelInput[Sheet]):\n    {source}\n") == message
    )


@pytest.mark.parametrize(
    ("name", "line", "lister"),
    [
        ("SheetDraft", "titel: str", "lambda sheet: (sheet.titel,)"),
        ("SheetDraft", "word_count: int", "lambda sheet: (sheet.word_count,)"),
        ("SheetCreate", "title: str", "lambda sheet: (sheet.title,)"),
    ],
    ids=["no-column", "generated", "declared-name"],
)
def test_a_name_create_dto_refuses_is_refused_with_its_message(name, line, lister):
    with pytest.raises(TypeError) as made:
        create_dto(name, Sheet, Write(eval(lister)))

    expected = str(made.value).replace(f"create_dto({name!r}, Sheet, ...)", name)
    assert _refusal_of(f"class {name}(ModelInput[Sheet]):\n    {line}\n") == expected


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            "class X(ModelInput):\n    title: str\n",
            "X subclasses ModelInput without a model: declare it as "
            "class X(ModelInput[<Model>]), with the Model whose columns it lists "
            "in place of <Model>.",
        ),
        (
            "class X(ModelInput[int]):\n    title: str\n",
            "X subclasses ModelInput[int], and int is not a Model: declare it as "
            "class X(ModelInput[<Model>]), with the Model whose columns it lists "
            "in place of <Model>.",
        ),
        (
            "class X(ModelInput[Sheet], Mixin):\n    title: str\n",
            "X has a second base, Mixin: declare it as class X(ModelInput[Sheet]), "
            "and write a class of your own for what is not a column.",
        ),
        (
            "class Y(SheetDraft):\n    body: str\n",
            "Y subclasses SheetDraft, a declared model input: declare it as "
            "class Y(ModelInput[Sheet]) and list each column it takes.",
        ),
    ],
    ids=["no-model", "not-a-model", "second-base", "subclass"],
)
def test_a_declared_class_names_one_model_as_its_only_base(source, message):
    assert _refusal_of(source) == message


# A declared class and the generated one are the same model input.


def test_a_declared_and_a_generated_class_behave_alike():
    generated = Article.dtos()["ArticleCreate"]
    refusals = []
    for made in (ArticleDraft, generated):
        with pytest.raises(ValidationError) as refused:
            made(title="t", is_admin=True)
        refusals.append(refused.value.errors())
    declared_schema = TypeAdapter(ArticleDraft).json_schema()
    generated_schema = TypeAdapter(generated).json_schema()

    assert (generated.dto_columns, generated.dto_kind, generated.dto_model) == (
        ArticleDraft.dto_columns,
        ArticleDraft.dto_kind,
        ArticleDraft.dto_model,
    )
    assert {**declared_schema, "title": None} == {**generated_schema, "title": None}
    assert refusals[0] == refusals[1]
    assert generated(title="t", body="b").create_instance(owner_id=9) == ArticleDraft(
        title="t", body="b"
    ).create_instance(owner_id=9)
