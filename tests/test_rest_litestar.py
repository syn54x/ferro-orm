"""Proof prototype for #1104 (reshaped 2026-12-07): Litestar is plugin-only.

Claims: a handler takes the DTO class itself (`data: LsArticleCreate`, or
`data: JSONBody[LsArticleCreate]`); `FerroPlugin()` (InitPlugin +
OpenAPISchemaPlugin + type decoder + exception handler) decodes it, answers a
key or model refusal as Litestar's own 400, leaves every other error alone,
documents the body with nested `-In` and a reader's nested `-Out` definitions,
keeps them after a later `app.register`, and refuses a clash at startup. An app
WITHOUT the plugin refuses the first body request naming `FerroPlugin` and the
fix line (500, logged on `ferro.rest`), never Litestar's vague 400
"Unsupported type" -- also for a class another app's plugin already decoded.

The far side is stubbed: a model reader (#1098) is a Pydantic class carrying
`__ferro_reader__`, whose rows are built with `model_construct`.

Run: uv run --no-sync pytest tests/test_rest_litestar.py --no-cov -q -p no:randomly
"""

import logging
from typing import Annotated, ClassVar, Literal

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError, create_model, field_validator
from pydantic import Field as PydanticField

from ferro import Field, Model
from ferro.model_input import ModelInput


class LsCard(BaseModel):
    number: str


class LsCat(BaseModel):
    kind: Literal["cat"]
    lives: int


class LsDog(BaseModel):
    kind: Literal["dog"]
    good: bool


LsPet = Annotated[LsCat | LsDog, PydanticField(discriminator="kind")]


class LsArticle(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    card: LsCard | None = None
    pet: LsPet | None = None
    is_admin: bool = False


class LsArticleCreate(ModelInput[LsArticle]):
    title: str
    body: str
    card: LsCard | None
    pet: LsPet | None


class LsBare(ModelInput[LsArticle]):
    """Only ever served by apps without the plugin."""

    title: str


class LsShared(ModelInput[LsArticle]):
    """Served by an app with the plugin, then by one without."""

    title: str


VALIDATED: list[str] = []


class LsArticleRead(BaseModel):
    __ferro_reader__: ClassVar[bool] = True  # stub for #1098's ModelReader
    model_config = ConfigDict(frozen=True)

    id: int
    title: str
    card: LsCard | None = None
    pet: LsPet | None = None

    @field_validator("title")
    @classmethod
    def _count(cls, value):
        VALIDATED.append(value)
        return value


SEEN: list[object] = []


def _plugin():
    from ferro.rest.litestar import FerroPlugin

    return FerroPlugin()


def _app(plugin: bool = True, exception_handlers=None):
    from litestar import Litestar, post
    from litestar.params import JSONBody

    @post("/articles", signature_namespace={"LsArticleCreate": LsArticleCreate})
    async def create_article(data: LsArticleCreate) -> LsArticleRead:
        SEEN.append(data)
        article = data.create_instance(id=7)
        return LsArticleRead.model_construct(
            id=7, title=article.title, card=article.card, pet=article.pet
        )

    @post("/marked", signature_namespace={"LsArticleCreate": LsArticleCreate})
    async def marked(data: JSONBody[LsArticleCreate]) -> dict:
        return data.as_builtins() if hasattr(data, "as_builtins") else dict(data)

    @post("/plain")
    async def plain() -> None:
        LsCard(number=5)  # a ValidationError from the route's own code

    @post("/articles/own-error", signature_namespace={"LsArticleCreate": LsArticleCreate})
    async def own_error(data: LsArticleCreate) -> None:
        LsArticle(title=5)  # not raised by create_instance

    return Litestar(
        route_handlers=[create_article, marked, plain, own_error],
        plugins=[_plugin()] if plugin else [],
        exception_handlers=exception_handlers or {},
    )


def _client(app):
    from litestar.testing import TestClient

    return TestClient(app)


class _Keep(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _bare_app(cls, plugin: bool):
    from litestar import Litestar, post

    ran: list[int] = []

    @post("/bare", signature_namespace={"cls": cls})
    async def bare(data: cls) -> dict:  # ty: ignore[invalid-type-form]
        ran.append(1)
        return dict(data)

    return Litestar([bare], plugins=[_plugin()] if plugin else []), ran


def _refused_without_plugin(cls):
    # Litestar replaces the root handlers at startup, so caplog sees nothing.
    keep = _Keep()
    logging.getLogger("ferro.rest").addHandler(keep)
    app, ran = _bare_app(cls, plugin=False)
    try:
        with _client(app) as client:
            response = client.post("/bare", json={"title": "t"})
    finally:
        logging.getLogger("ferro.rest").removeHandler(keep)
    return response, ran, keep.messages


FIX = (
    "Fix it: Litestar(..., plugins=[FerroPlugin()]), with FerroPlugin "
    "imported from ferro.rest.litestar."
)


def test_without_the_plugin_the_first_body_request_is_refused_naming_ferroplugin():
    response, ran, messages = _refused_without_plugin(LsBare)
    assert response.status_code == 500, response.text
    assert "Unsupported type" not in response.text
    assert ran == []
    assert messages == [
        "LsBare is a Ferro model input, and this Litestar app has no FerroPlugin to "
        "decode it. " + FIX
    ]


def test_a_class_another_apps_plugin_decoded_is_still_refused_without_the_plugin():
    app, _ = _bare_app(LsShared, plugin=True)
    with _client(app) as client:
        assert client.post("/bare", json={"title": "t"}).status_code == 201
    response, ran, messages = _refused_without_plugin(LsShared)
    assert response.status_code == 500
    assert ran == []
    assert any("FerroPlugin" in message for message in messages)


def test_a_bare_and_a_marked_parameter_are_the_checked_body():
    SEEN.clear()
    VALIDATED.clear()
    sent = {"title": "t", "card": {"number": "4242"}, "pet": {"kind": "cat", "lives": 9}}
    with _client(_app()) as client:
        response = client.post("/articles", json=sent)
        marked = client.post("/marked", json={"title": "t"})
    assert response.status_code == 201, response.text
    [data] = SEEN
    assert isinstance(data, LsArticleCreate)
    assert dict(data) == sent
    assert response.json() == {"id": 7, "title": "t", **{k: sent[k] for k in ("card", "pet")}}
    assert VALIDATED == []
    assert marked.status_code == 201, marked.text
    assert marked.json() == {"title": "t"}


def _control(payload):
    """Litestar's own 400 for a body it parses itself."""
    from litestar import Litestar, post
    from litestar.params import JSONBody

    class Forbid(BaseModel):
        model_config = ConfigDict(extra="forbid")
        title: str

    @post("/control")
    async def control(data: JSONBody[Forbid]) -> None:
        return None

    with _client(Litestar(route_handlers=[control])) as client:
        return client.post("/control", json=payload)


@pytest.mark.parametrize("payload", [{"title": "t", "is_admin": True}, {"title": 5}])
def test_a_key_or_model_refusal_is_litestars_own_400(payload):
    SEEN.clear()
    control = _control(payload)
    with _client(_app()) as client:
        response = client.post("/articles", json=payload)
    assert response.status_code == control.status_code == 400
    ours, theirs = response.json(), control.json()
    assert ours == {**theirs, "detail": "Validation failed for POST /articles"}


def test_other_validation_errors_are_left_as_without_the_plugin():
    with _client(_app(plugin=False)) as client:
        without = client.post("/plain")
    with _client(_app()) as client:
        with_plugin = client.post("/plain")
        own = client.post("/articles/own-error", json={"title": "t"})
    assert without.status_code == with_plugin.status_code == own.status_code == 500
    assert with_plugin.json() == without.json()
    teapot = {ValueError: lambda request, exc: __import__("litestar").Response(
        {"own": True}, status_code=418)}
    with _client(_app(exception_handlers=teapot)) as client:
        assert client.post("/plain").status_code == 418
        assert client.post("/articles", json={"title": 5}).status_code == 400


def _assert_ferro_components(document):
    schemas = document["components"]["schemas"]
    body = document["paths"]["/articles"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert body == {"$ref": "#/components/schemas/LsArticleCreate"}
    create = schemas["LsArticleCreate"]
    assert tuple(create["properties"]) == ("title", "body", "card", "pet")
    assert create["required"] == ["title"]
    out = document["paths"]["/articles"]["post"]["responses"]["201"]["content"][
        "application/json"
    ]["schema"]
    assert out == {"$ref": "#/components/schemas/LsArticleRead"}
    read = schemas["LsArticleRead"]
    for name in ("LsCard-In", "LsCat-In", "LsDog-In", "LsCard-Out", "LsCat-Out", "LsDog-Out"):
        assert schemas[name]["title"] == name
    assert "#/components/schemas/LsCard-In" in str(create["properties"]["card"])
    assert "#/components/schemas/LsCard-Out" in str(read["properties"]["card"])
    assert "'cat': '#/components/schemas/LsCat-In'" in str(create["properties"]["pet"])
    assert "'cat': '#/components/schemas/LsCat-Out'" in str(read["properties"]["pet"])
    assert not {"LsCard", "LsCat", "LsDog"} & set(schemas)
    assert "is_admin" not in str(create)


def test_ferro_schemas_are_in_the_document_and_survive_a_later_route():
    from litestar import get

    app = _app()
    _assert_ferro_components(app.openapi_schema.to_schema())

    @get("/later")
    async def later() -> dict[str, int]:
        return {"n": 1}

    app.register(later)
    with _client(app) as client:
        document = client.get("/schema/openapi.json").json()
    assert "/later" in document["paths"]
    _assert_ferro_components(document)


class LsArticleCreateClash(BaseModel):
    other: int


LsArticleCreateClash.__name__ = "LsArticleCreate"
LsArticleCreateClash.__qualname__ = "LsArticleCreate"


def _innermost(error: BaseException) -> str:
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    return getattr(error, "detail", str(error))  # Litestar's str() prefixes "500: "


def test_an_app_class_named_as_a_dto_is_refused_at_startup():
    from litestar import get

    app = _app()

    @get("/other")
    async def other() -> LsArticleCreateClash:
        return LsArticleCreateClash(other=1)

    app.register(other)
    with pytest.raises(Exception) as refused:
        with _client(app):
            pass
    assert _innermost(refused.value) == (
        "The OpenAPI schema name 'LsArticleCreate' belongs to two different schemas: "
        "the body of the DTO LsArticleCreate on LsArticle, and the class "
        "tests.test_rest_litestar.LsArticleCreate. Rename one of them: a DTO in its "
        "model's __ferro_dtos__, a class where it is defined."
    )


OtherCard = create_model("LsCard", serial=(int, ...))


class LsOther(Model):
    id: int | None = Field(default=None, primary_key=True)
    card: OtherCard | None = None  # ty: ignore[invalid-type-form]


class LsOtherCreate(ModelInput[LsOther]):
    card: OtherCard | None  # ty: ignore[invalid-type-form]


def test_two_different_nested_schemas_of_one_name_are_refused_at_startup():
    from litestar import post

    app = _app()

    @post("/others", signature_namespace={"LsOtherCreate": LsOtherCreate})
    async def create_other(data: LsOtherCreate) -> None:
        return None

    app.register(create_other)
    with pytest.raises(Exception) as refused:
        with _client(app):
            pass
    assert _innermost(refused.value) == (
        "The OpenAPI schema name 'LsCard-In' belongs to two different schemas: the class "
        "LsCard nested in the body of the DTO LsArticleCreate on LsArticle, and the class "
        "LsCard nested in the body of the DTO LsOtherCreate on LsOther. Rename one of "
        "them: a DTO in its model's __ferro_dtos__, a class where it is defined."
    )


def test_one_dto_on_two_routes_is_one_component_and_starts():
    from litestar import post

    app = _app()

    @post("/again", signature_namespace={"LsArticleCreate": LsArticleCreate})
    async def again(data: LsArticleCreate) -> None:
        return None

    app.register(again)
    with _client(app) as client:
        document = client.get("/schema/openapi.json").json()
    assert document["paths"]["/again"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"] == {"$ref": "#/components/schemas/LsArticleCreate"}


def test_create_instance_refusal_is_a_plain_validation_error_by_hand():
    with pytest.raises(ValidationError):
        LsArticleCreate(title=5).create_instance()


def test_the_plugin_recognises_the_refusal_by_the_model_inputs_marker_alone():
    """A refusal whose traceback was dropped is still a model input's refusal."""
    import asyncio

    from litestar import Litestar, post

    @post("/threaded", signature_namespace={"LsArticleCreate": LsArticleCreate})
    async def threaded(data: LsArticleCreate) -> None:
        try:
            await asyncio.to_thread(data.create_instance, id=7)
        except ValidationError as error:
            raise error.with_traceback(None)

    with _client(Litestar([threaded], plugins=[_plugin()])) as client:
        response = client.post("/threaded", json={"title": 5})
    assert response.status_code == 400, response.text
    assert response.json()["extra"] == [{"message": "Input should be a valid string", "key": "title"}]
