"""Proof prototype for Assumption A3 of Epic #1074 (Sub-issue #1101).

Claim: a model input uses one vocabulary for the same act, whether the body
arrives through a route or is bound by hand, and its method names are
Litestar's own (`create_instance`, `update_instance`, `as_builtins`).

The far side is stubbed: a FastAPI route and a Litestar handler that each read
the raw body and call `accept`, and an update applied by hand. The
declarations (#1096) are stubbed too: the model input is built from a field
list directly.
"""

import importlib
import importlib.util

import pytest
from pydantic import ValidationError

from ferro import Field, Model

VOCABULARY = ("create_instance", "update_instance", "as_builtins")


class SeamArticle(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""
    owner_id: int = 0
    is_admin: bool = False


def _model_input(kind: str, fields: tuple[str, ...]):
    found = importlib.util.find_spec("ferro.model_input")
    assert found is not None, "ferro has no model input to bind a body to"
    module = importlib.import_module("ferro.model_input")
    return module.ModelInput(SeamArticle, kind, fields)


def _fastapi_app(model_input):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    app = FastAPI()

    @app.post("/articles")
    async def create(request: Request):
        try:
            data = model_input.accept(await request.body())
        except ValidationError as error:
            return JSONResponse(
                {"detail": error.errors(include_url=False)}, status_code=422
            )
        article = data.create_instance(owner_id=9)
        return {"sent": data.as_builtins(), "row": article.model_dump()}

    return app


def _litestar_app(model_input):
    from litestar import Litestar, Request, post
    from litestar.response import Response

    @post("/articles")
    async def create(request: Request) -> Response:
        try:
            data = model_input.accept(await request.body())
        except ValidationError as error:
            return Response(
                {"detail": error.errors(include_url=False)}, status_code=400
            )
        article = data.create_instance(owner_id=9)
        return Response(
            {"sent": data.as_builtins(), "row": article.model_dump()},
            status_code=201,
        )

    return Litestar(route_handlers=[create])


def _post(framework: str, model_input, payload: bytes):
    if framework == "fastapi":
        from fastapi.testclient import TestClient

        client = TestClient(_fastapi_app(model_input))
    else:
        from litestar.testing import TestClient

        client = TestClient(_litestar_app(model_input))
    with client:
        return client.post(
            "/articles", content=payload, headers={"content-type": "application/json"}
        )


def test_the_vocabulary_is_litestars_own():
    from litestar.dto import DTOData

    create = _model_input("write", ("title", "body"))
    data = create.accept({"title": "t"})
    for name in VOCABULARY:
        assert callable(getattr(DTOData, name, None)), name
        assert callable(getattr(data, name, None)), name


@pytest.mark.parametrize("framework", ["fastapi", "litestar"])
def test_a_route_body_and_a_hand_bound_body_create_the_same_row(framework):
    create = _model_input("write", ("title", "body"))

    response = _post(framework, create, b'{"title": "t", "body": "b"}')
    by_hand = create.accept({"title": "t", "body": "b"})

    assert response.status_code in (200, 201), response.text
    assert (
        response.json()["sent"] == by_hand.as_builtins() == {"title": "t", "body": "b"}
    )
    constructed = SeamArticle(title="t", body="b", owner_id=9)
    assert by_hand.create_instance(owner_id=9) == constructed
    assert response.json()["row"] == constructed.model_dump()


@pytest.mark.parametrize("framework", ["fastapi", "litestar"])
def test_an_unlisted_key_is_refused_alike_through_a_route_and_by_hand(framework):
    create = _model_input("write", ("title", "body"))

    response = _post(framework, create, b'{"title": "t", "is_admin": true}')
    with pytest.raises(ValidationError) as refused:
        create.accept({"title": "t", "is_admin": True})

    assert response.status_code in (400, 422)
    [route_error] = response.json()["detail"]
    [hand_error] = refused.value.errors(include_url=False)
    assert route_error["type"] == hand_error["type"] == "extra_forbidden"
    assert route_error["loc"] == list(hand_error["loc"]) == ["is_admin"]


def test_an_update_applied_by_hand_uses_the_same_vocabulary():
    update = _model_input("update", ("title", "body"))
    row = SeamArticle(id=1, title="old", body="kept", owner_id=9)

    data = update.accept(b'{"title": "new"}')
    sent = data.update_instance(row)

    assert data.as_builtins() == {"title": "new"}
    assert sent == {"title": "new"}
    assert (row.title, row.body, row.owner_id) == ("new", "kept", 9)


def test_the_wrong_method_for_the_kind_is_refused_naming_the_fix():
    create = _model_input("write", ("title",)).accept({"title": "t"})
    update = _model_input("update", ("title",)).accept({"title": "t"})

    with pytest.raises(TypeError, match="create_instance"):
        create.update_instance(SeamArticle(id=1, title="old"))
    with pytest.raises(TypeError, match="update_instance"):
        update.create_instance()


# Taylor's "B" (2026-12-07): create_instance writes the server values into the
# JSON body and the model validates the whole row once with
# model_validate_json; a mapping body goes through model_validate.

import datetime as _dt
import enum as _enum
import uuid as _uuid

from pydantic import field_validator, model_validator

AT = _dt.datetime(2026, 3, 1, 15, 0, tzinfo=_dt.UTC)
TOKEN = _uuid.UUID("12345678-1234-5678-1234-567812345678")
SEEN: list = []


class Tier(_enum.Enum):
    GOLD = "gold"


class SeamEvent(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    at: _dt.datetime = Field(strict=True)
    token: _uuid.UUID | None = Field(default=None, strict=True)
    tier: Tier | None = Field(default=None, strict=True)
    owner_id: int = 0

    @field_validator("owner_id")
    @classmethod
    def _sees_earlier_fields(cls, value, info):
        SEEN.append(dict(info.data))
        return value


class SeamShout(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    owner_id: int = 0

    @model_validator(mode="before")
    @classmethod
    def _shout(cls, data):
        SEEN.append(dict(data))
        return {**data, "title": data["title"].upper()}


def _created(data, **server_values):
    try:
        return data.create_instance(**server_values)
    except Exception as error:
        return error


def _input(model, *fields):
    module = importlib.import_module("ferro.model_input")
    return module.ModelInput(model, "write", fields)


RAW = (
    b'{"title": "t", "at": "2026-03-01T15:00:00Z",'
    b' "token": "12345678-1234-5678-1234-567812345678", "tier": "gold"}'
)


def test_json_bytes_and_a_server_value_validate_once_in_json_mode():
    SEEN.clear()
    got = _created(
        _input(SeamEvent, "title", "at", "token", "tier").accept(RAW), owner_id=9
    )
    seen = list(SEEN)

    complete = RAW[:-1] + b', "owner_id": 9}'
    assert got == SeamEvent.model_validate_json(complete)
    assert got == SeamEvent(title="t", at=AT, token=TOKEN, tier=Tier.GOLD, owner_id=9)
    assert seen == [
        {"id": None, "title": "t", "at": AT, "token": TOKEN, "tier": Tier.GOLD}
    ]


def test_a_strict_server_value_is_written_into_the_json_body():
    got = _created(
        _input(SeamEvent, "title").accept(b'{"title": "t"}'), at=AT, owner_id=9
    )

    assert got == SeamEvent(title="t", at=AT, owner_id=9)


def test_a_before_model_validator_sees_and_rewrites_the_whole_row():
    SEEN.clear()
    got = _created(_input(SeamShout, "title").accept(b'{"title": "t"}'), owner_id=9)
    seen = list(SEEN)

    assert seen == [{"title": "t", "owner_id": 9}]
    assert got == SeamShout(title="t", owner_id=9)
    assert got.title == "T"


def test_a_mapping_body_validates_the_merged_row_with_model_validate():
    SEEN.clear()
    data = _input(SeamEvent, "title", "at").accept({"title": "t", "at": AT})
    got = _created(data, owner_id=9)
    seen = list(SEEN)

    assert got == SeamEvent.model_validate({"title": "t", "at": AT, "owner_id": 9})
    assert seen == [{"id": None, "title": "t", "at": AT, "token": None, "tier": None}]
    text = _input(SeamEvent, "title", "at").accept(
        {"title": "t", "at": "2026-03-01T15:00:00Z"}
    )
    refused = _created(text)
    assert isinstance(refused, ValidationError)
    assert refused.errors()[0]["type"] == "datetime_type"


def test_a_server_value_that_cannot_be_written_as_json_is_refused_naming_the_fix():
    data = _input(SeamEvent, "title", "at").accept(
        b'{"title": "t", "at": "2026-03-01T15:00:00Z"}'
    )

    refused = _created(data, owner_id=object())

    assert isinstance(refused, TypeError), refused
    assert "owner_id" in str(refused) and "JSON" in str(refused)
    assert "Fix" in str(refused)


# The server-value rule (Chief of Staff, 2026-12-07, from I-13 and ADR-0067):
# each server value is written into the body exactly as save() writes a value.

import ferro as _ferro
from pydantic import BaseModel as _BaseModel
from pydantic import SecretStr as _SecretStr
from pydantic import field_serializer as _pydantic_field_serializer


class SavedCard(_BaseModel):
    number: str

    @_ferro.field_serializer("number", skip_on_save=True)
    def _mask(self, value):
        return "****" + value[-4:]


class MaskedCard(_BaseModel):
    number: str

    @_pydantic_field_serializer("number")
    def _mask(self, value):
        return "****" + value[-4:]


class SeamVault(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    token: _SecretStr | None = None
    saved: SavedCard | None = None
    masked: MaskedCard | None = None


class SeamAliased(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    owner_id: int = Field(default=0, alias="ownerId")


NUMBER = "4111111111111111"


def test_a_secret_server_value_is_stored_unmasked():
    got = _created(
        _input(SeamVault, "title").accept(b'{"title": "t"}'),
        token=_SecretStr("s3cret"),
    )

    assert not isinstance(got, Exception), got
    assert got.token.get_secret_value() == "s3cret"
    assert got == SeamVault(title="t", token=_SecretStr("s3cret"))


def test_a_nested_server_value_with_a_skip_on_save_serializer_is_stored_whole():
    got = _created(
        _input(SeamVault, "title").accept(b'{"title": "t"}'),
        saved=SavedCard(number=NUMBER),
    )

    assert not isinstance(got, Exception), got
    assert got.saved == SavedCard(number=NUMBER)
    assert got == SeamVault(title="t", saved=SavedCard(number=NUMBER))


def test_a_nested_server_value_whose_serializer_masks_it_is_refused_naming_the_fix():
    refused = _created(
        _input(SeamVault, "title").accept(b'{"title": "t"}'),
        masked=MaskedCard(number=NUMBER),
    )

    assert isinstance(refused, _ferro.DataError), refused
    assert "SeamVault.masked" in str(refused)
    assert "skip_on_save=True" in str(refused)
    assert NUMBER not in str(refused)


def test_a_server_value_for_an_aliased_field_is_written_under_the_key_it_validates_by():
    got = _created(_input(SeamAliased, "title").accept(b'{"title": "t"}'), owner_id=9)

    assert not isinstance(got, Exception), got
    assert got == SeamAliased(title="t", ownerId=9)
