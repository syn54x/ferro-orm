"""Proof prototype for Epic #1074: a write DTO as a plain class with a core schema.

Claim: a write DTO can be a plain class (not a `pydantic.BaseModel`) defining
`__get_pydantic_core_schema__` and `__get_pydantic_json_schema__`, so a
FastAPI route takes `body: ArticleCreate` and a Litestar handler takes
`data: ArticleCreate` as the JSON body; the class checks keys only, and the
model validates the values exactly once, in `create_instance`.

    class ArticleCreate(ModelInput[Article]):
        title: str
        body: str

Run: uv run --no-sync --with fastapi==0.165.1 --with litestar==2.25.0 \
    pytest tests/test_model_input_class.py --no-cov -q -p no:randomly
"""

import functools
import importlib
import importlib.util
import json
import subprocess
from typing import Annotated

import pytest
from pydantic import AfterValidator, Base64Bytes, BaseModel, Json, ValidationError

import ferro
from ferro import Field, Model


def _shout(title: str) -> str:
    if not title:
        raise ValueError("title is empty")
    return title + "!"


class IcCard(BaseModel):
    number: str
    brand: str = "visa"


class IcArticle(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: Annotated[str, AfterValidator(_shout)]
    body: str = ""
    tags: Json[list[str]] = []
    blob: Base64Bytes | None = None
    card: IcCard | None = None
    owner_id: int = 0
    is_admin: bool = False


COLUMNS = ("title", "body", "tags", "blob", "card")


def _module(name: str):
    assert importlib.util.find_spec(name) is not None, f"no {name} module yet"
    return importlib.import_module(name)


@functools.cache
def _article_create():
    """The write DTO, declared as a user would."""
    ModelInput = _module("ferro.model_input").ModelInput

    class IcArticleCreate(ModelInput[IcArticle]):
        title: str
        body: str
        tags: Json[list[str]]
        blob: Base64Bytes | None
        card: IcCard | None

    return IcArticleCreate


def _client(framework: str, created: list):
    """A route that takes the DTO as a bare parameter and builds the row."""
    article_create = _article_create()
    if framework == "fastapi":
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()

        async def create_fastapi(body: article_create) -> dict:  # ty: ignore[invalid-type-form]
            assert isinstance(body, article_create)
            created.append(article := body.create_instance(owner_id=9))
            return {"title": article.title}

        app.post("/articles")(create_fastapi)
        _module("ferro.rest.fastapi").install(app)
        return TestClient(app), app.openapi
    from litestar import Litestar, post
    from litestar.testing import TestClient

    async def create_litestar(data: article_create) -> dict:  # ty: ignore[invalid-type-form]
        assert isinstance(data, article_create)
        created.append(article := data.create_instance(owner_id=9))
        return {"title": article.title}

    handler = post("/articles", signature_namespace={"article_create": article_create})(
        create_litestar
    )
    app = Litestar([handler], plugins=[_module("ferro.rest.litestar").FerroPlugin()])
    return TestClient(app), lambda: app.openapi_schema.to_schema()


def _post(framework: str, payload: dict, created: list | None = None):
    client, _ = _client(framework, created if created is not None else [])
    with client:
        return client.post("/articles", json=payload)


FRAMEWORKS = ["fastapi", "litestar"]
# Each framework's own status for a refused body: FastAPI 422, Litestar 400.
REFUSED = {"fastapi": 422, "litestar": 400}


def _refusals(framework: str, response) -> list[tuple[str, str]]:
    """(key, message) per error, in each framework's own error body."""
    assert response.status_code == REFUSED[framework], response.text
    if framework == "fastapi":
        return [
            (".".join(map(str, e["loc"][1:])), e["msg"])
            for e in response.json()["detail"]
            if e["loc"][0] == "body"
        ]
    return [
        (e["key"], e["message"])
        for e in response.json()["extra"]
        if e.get("source") == "body"
    ]


# 1. A bare parameter is the JSON body.
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_bare_parameter_is_read_as_the_json_body(framework):
    response = _post(framework, {"title": "Hi", "tags": '["a"]'})
    assert response.status_code in (200, 201), response.text
    assert response.json() == {"title": "Hi!"}


# 2. Unknown key, bad value, raising validator.
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_an_unknown_key_is_refused_naming_the_key(framework):
    created: list = []
    response = _post(framework, {"title": "Hi", "is_admin": True}, created)
    assert _refusals(framework, response) == [
        ("is_admin", "Extra inputs are not permitted")
    ]
    assert created == []


@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.parametrize("title", [5, ""])
def test_a_bad_value_is_refused_with_the_models_own_error(framework, title):
    with pytest.raises(ValidationError) as constructed:
        IcArticle(title=title, owner_id=9)
    expected = [
        (".".join(map(str, e["loc"])), e["msg"]) for e in constructed.value.errors()
    ]
    response = _post(framework, {"title": title})
    assert _refusals(framework, response) == expected


# 3. Validation runs once, and encoded columns round-trip.
@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_the_model_validates_once_and_the_row_round_trips(db_url, framework):
    await ferro.connect(db_url, auto_migrate=True)
    created: list = []
    sent = {
        "title": "Hi",
        "body": "b",
        "tags": '["a", "b"]',
        "blob": "aGk=",
        "card": {"number": "4242"},
    }
    response = _post(framework, sent, created)
    assert response.status_code in (200, 201), response.text
    [article] = created
    assert article == IcArticle(**sent, owner_id=9)
    assert (article.title, article.tags, article.blob) == ("Hi!", ["a", "b"], b"hi")
    async with ferro.engines.session():
        await article.save()
    async with ferro.engines.session():
        fetched = await IcArticle.get(article.id)
    assert fetched.title == "Hi!"
    assert fetched.tags == ["a", "b"]
    assert fetched.blob == b"hi"
    assert fetched.card == IcCard(number="4242")


# 4. OpenAPI.
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_the_body_is_documented_as_the_dto_component(framework):
    _, openapi = _client(framework, [])
    document = openapi()
    operation = document["paths"]["/articles"]["post"]
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/IcArticleCreate"
    }
    assert not operation.get("parameters")
    schemas = document["components"]["schemas"]
    component = schemas["IcArticleCreate"]
    assert tuple(component["properties"]) == COLUMNS
    assert component["required"] == ["title"]
    assert component["additionalProperties"] is False
    assert component["properties"]["title"] == {"title": "Title", "type": "string"}
    assert component["properties"]["card"]["anyOf"][0] == {
        "$ref": "#/components/schemas/IcCard"
    }
    assert tuple(schemas["IcCard"]["properties"]) == ("number", "brand")
    assert schemas["IcCard"]["required"] == ["number"]
    assert "is_admin" not in json.dumps(document)
    assert "owner_id" not in json.dumps(document)


# 5. ty sees the model and the columns.
def test_ty_sees_the_model_and_the_columns():
    result = subprocess.run(
        ["uv", "run", "--no-sync", "ty", "check", "tests/static_fixtures/model_input_class.py"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# 6. Direct construction is the accepted-body constructor.
def test_direct_construction_is_the_accepted_body():
    article_create = _article_create()
    assert article_create.dto_columns == COLUMNS
    body = article_create(title="Hi", tags='["a"]')
    assert dict(body) == {"title": "Hi", "tags": '["a"]'}
    assert body.create_instance(owner_id=9) == IcArticle(
        title="Hi", tags='["a"]', owner_id=9
    )
    with pytest.raises(ValidationError) as refused:
        article_create(title="Hi", is_admin=True)
    assert [(e["type"], e["loc"]) for e in refused.value.errors()] == [
        ("extra_forbidden", ("is_admin",))
    ]


# 7. ty sees typed keywords on a declared DTO's constructor.
def _ty(fixture: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["uv", "run", "--no-sync", "ty", "check", "--output-format", "concise", fixture],
        capture_output=True,
        text=True,
    )


def test_construction_by_keyword_is_typed():
    good = _ty("tests/static_fixtures/good_model_input_construction.py")
    assert good.returncode == 0, good.stdout + good.stderr
    bad = _ty("tests/static_fixtures/bad_model_input_construction.py")
    lines = [line for line in bad.stdout.splitlines() if "bad_model_input_construction.py:" in line]
    found = sorted(
        (int(line.split(":")[1]), line.split("[")[1].split("]")[0]) for line in lines
    )
    assert found == [
        (21, "invalid-argument-type"),
        (22, "missing-argument"),
        (22, "unknown-argument"),
        (23, "missing-argument"),
    ], bad.stdout


# 8. Reading a declared field as an attribute is refused naming the fix.
from ferro.model_input import ModelInput as _ModelInput  # noqa: E402


class IcArticleDraft(_ModelInput[IcArticle]):
    title: str
    body: str


def test_reading_a_field_as_an_attribute_names_the_fix():
    import copy
    import pickle

    from pydantic import TypeAdapter

    body = IcArticleDraft(title="Hi", body="b")
    with pytest.raises(AttributeError) as refused:
        body.title
    assert str(refused.value) == (
        'IcArticleDraft.title is not validated yet. Read body["title"] for the '
        "value sent, or body.create_instance().title for the validated one."
    )
    assert not hasattr(body, "title")
    with pytest.raises(AttributeError) as other:
        body.nope
    assert "is not validated yet" not in str(other.value)
    # Real attributes and the machinery that probes attributes still work.
    assert body["title"] == "Hi" and list(body.items()) == [("title", "Hi"), ("body", "b")]
    for twin in (copy.copy(body), copy.deepcopy(body), pickle.loads(pickle.dumps(body))):
        assert type(twin) is IcArticleDraft and dict(twin) == dict(body)
    assert dict(TypeAdapter(IcArticleDraft).validate_python({"title": "Hi"})) == {"title": "Hi"}
    assert body.create_instance(owner_id=9).title == "Hi!"


def test_the_type_checker_still_refuses_an_unknown_attribute():
    found = _ty("tests/static_fixtures/model_input_attribute.py")
    lines = [line for line in found.stdout.splitlines() if "model_input_attribute.py:" in line]
    assert [(int(line.split(":")[1]), line.split("[")[1].split("]")[0]) for line in lines] == [
        (10, "unresolved-attribute")
    ], found.stdout


# 9. A model refusal raised through a body carries a note and a marker.
NOTE = (
    "IcArticleDraft refused this body. To answer it as the framework's validation "
    "response, call ferro.rest.fastapi.install(app) on FastAPI, or add FerroPlugin() "
    "from ferro.rest.litestar to your Litestar app."
)


def test_a_refusal_through_a_body_is_marked_and_noted():
    refused_by_model_input = getattr(
        _module("ferro.model_input"), "refused_by_model_input", lambda error: None
    )
    with pytest.raises(ValidationError) as through_body:
        IcArticleDraft(title=5, body="b").create_instance(owner_id=9)
    with pytest.raises(ValidationError) as plain:
        IcArticle(title=5, body="b", owner_id=9)
    assert getattr(through_body.value, "__notes__", None) == [NOTE]
    assert refused_by_model_input(through_body.value) is IcArticleDraft
    assert through_body.value.errors() == plain.value.errors()
    assert type(through_body.value) is type(plain.value)
    assert not getattr(plain.value, "__notes__", None)
    assert refused_by_model_input(plain.value) is None
    assert refused_by_model_input(ValueError("x")) is None
