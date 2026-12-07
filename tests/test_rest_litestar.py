"""Proof prototype for #1104 (Epic #1074): a DTO class Ferro supplies, on
Litestar's own DTO layer.

Claim: a subclass of Litestar's `AbstractDTO` can hand a handler the model
input's `InputData`, answer a refused key with Litestar's usual 400, and
register Ferro's schemas (the body under the DTO's name, nested definitions as
`Name-In` / `Name-Out`) through the schema registry Litestar passes to
`create_openapi_schema`, so they are still in the document after a later
`app.register(...)`; a clash with another schema of the same name is refused.

The far side is stubbed: the model input is the #1101 seam prototype's, and
a model reader (#1098) is a Pydantic class whose rows are built without
validation.
"""

import pytest
from pydantic import BaseModel, ConfigDict, create_model, field_validator

from ferro import Field, Model
from ferro.model_input import InputData, ModelInput


class LsCard(BaseModel):
    number: str


class LsArticle(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    card: LsCard | None = None
    is_admin: bool = False


VALIDATED: list[str] = []


class _ReaderBase(BaseModel):
    model_config = ConfigDict(frozen=True)

    @field_validator("title", check_fields=False)
    @classmethod
    def _count(cls, value):
        VALIDATED.append(value)
        return value


ArticleRead = create_model(
    "ArticleRead",
    __base__=_ReaderBase,
    id=(int, ...),
    title=(str, ...),
    card=(LsCard | None, None),
)

SEEN: list[object] = []


def _app(plugin: bool = True):
    from litestar import Litestar, post
    from litestar.params import JSONBody

    from ferro.rest.litestar import FerroDTO, FerroPlugin

    create = ModelInput(LsArticle, "write", ("title", "body", "card"), name="ArticleCreate")

    @post("/articles", dto=FerroDTO.of(create), return_dto=FerroDTO.of(ArticleRead))
    async def create_article(data: JSONBody[InputData[LsArticle]]) -> ArticleRead:
        SEEN.append(data)
        article = data.create_instance(id=7)
        return ArticleRead.model_construct(
            id=article.id, title=article.title, card=article.card
        )

    @post("/plain")
    async def plain() -> None:
        LsCard(number=5)  # a ValidationError in a route with no FerroDTO

    plugins = [FerroPlugin()] if plugin else []
    return Litestar(route_handlers=[create_article, plain], plugins=plugins)


def _client(app):
    from litestar.testing import TestClient

    return TestClient(app)


def _control_error(payload=None):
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
        return client.post("/control", json=payload or {"title": "t", "is_admin": True})


def test_a_handler_gets_input_data_and_returns_a_reader_row_unvalidated():
    SEEN.clear()
    VALIDATED.clear()
    with _client(_app()) as client:
        response = client.post(
            "/articles", json={"title": "t", "card": {"number": "4242"}}
        )
    assert response.status_code == 201, response.text
    [data] = SEEN
    assert isinstance(data, InputData)
    assert data.as_builtins() == {"title": "t", "card": {"number": "4242"}}
    assert response.json() == {"id": 7, "title": "t", "card": {"number": "4242"}}
    assert VALIDATED == []


def test_a_refused_key_is_litestars_usual_400():
    control = _control_error()
    with _client(_app()) as client:
        response = client.post("/articles", json={"title": "t", "is_admin": True})
    assert response.status_code == control.status_code == 400
    ours, theirs = response.json(), control.json()
    assert ours == {**theirs, "detail": "Validation failed for POST /articles"}
    assert ours["extra"] == [{"message": "Extra inputs are not permitted", "key": "is_admin"}]


def test_a_bad_value_raised_in_a_ferro_handler_is_litestars_usual_400():
    control = _control_error({"title": 5})
    with _client(_app()) as client:
        response = client.post("/articles", json={"title": 5})
    assert response.status_code == control.status_code == 400
    ours, theirs = response.json(), control.json()
    assert ours == {**theirs, "detail": "Validation failed for POST /articles"}
    assert ours["extra"] == [{"message": "Input should be a valid string", "key": "title"}]


def test_a_validation_error_in_a_route_without_ferro_dto_is_left_alone():
    with _client(_app(plugin=False)) as client:
        without = client.post("/plain")
    with _client(_app()) as client:
        with_plugin = client.post("/plain")
    assert without.status_code == with_plugin.status_code == 500
    assert with_plugin.json() == without.json()


def test_a_ferro_dto_route_without_the_plugin_refuses_loudly():
    import logging

    class Keep(logging.Handler):
        def __init__(self):
            super().__init__(logging.ERROR)
            self.messages: list[str] = []

        def emit(self, record):
            self.messages.append(record.getMessage())

    # Litestar replaces the root handlers at startup, so caplog sees nothing.
    keep = Keep()
    logging.getLogger("ferro.rest").addHandler(keep)
    SEEN.clear()
    try:
        with _client(_app(plugin=False)) as client:
            response = client.post("/articles", json={"title": "t"})
    finally:
        logging.getLogger("ferro.rest").removeHandler(keep)
    assert response.status_code == 500
    assert SEEN == []
    assert any("plugins=[FerroPlugin()]" in message for message in keep.messages)


def _innermost(error: BaseException) -> BaseException:
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    return error


def _assert_ferro_components(document):
    schemas = document["components"]["schemas"]
    body = document["paths"]["/articles"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert body == {"$ref": "#/components/schemas/ArticleCreate"}
    create = schemas["ArticleCreate"]
    assert set(create["properties"]) == {"title", "body", "card"}
    assert "is_admin" not in str(create)
    assert "#/components/schemas/LsCard-In" in str(create["properties"]["card"])
    read = schemas["ArticleRead"]
    assert "#/components/schemas/LsCard-Out" in str(read["properties"]["card"])
    assert schemas["LsCard-In"]["title"] != schemas["LsCard-Out"]["title"]
    assert "LsCard" not in schemas


def test_ferro_schemas_are_in_the_document():
    with _client(_app()) as client:
        document = client.get("/schema/openapi.json").json()
    _assert_ferro_components(document)


def test_ferro_schemas_survive_a_later_route_registration():
    from litestar import get

    app = _app()
    # Build the document once (Litestar caches it), then register a route,
    # which makes Litestar build it again from a fresh schema registry.
    _assert_ferro_components(app.openapi_schema.to_schema())

    @get("/later")
    async def later() -> dict[str, int]:
        return {"n": 1}

    app.register(later)
    with _client(app) as client:
        document = client.get("/schema/openapi.json").json()
    assert "/later" in document["paths"]
    _assert_ferro_components(document)


class ArticleCreate(BaseModel):
    """A different schema whose component name is the DTO's."""

    other: int


def test_an_app_class_named_as_a_dto_is_refused_at_startup():
    from litestar import get

    app = _app()

    @get("/other")
    async def other() -> ArticleCreate:
        return ArticleCreate(other=1)

    app.register(other)
    with pytest.raises(Exception) as refused:
        with _client(app):
            pass
    message = str(_innermost(refused.value))
    assert "'ArticleCreate'" in message
    assert "tests.test_rest_litestar.ArticleCreate" in message
    assert "Rename" in message


def test_two_different_ferro_schemas_of_one_name_are_refused():
    from litestar import post
    from litestar.params import JSONBody

    from ferro.rest.litestar import FerroDTO

    app = _app()
    clash = ModelInput(LsArticle, "write", ("title",), name="ArticleCreate")

    @post("/drafts", dto=FerroDTO.of(clash))
    async def draft(data: JSONBody[InputData[LsArticle]]) -> None:
        return None

    app.register(draft)
    with pytest.raises(Exception, match="'ArticleCreate'"):
        app.openapi_schema.to_schema()
