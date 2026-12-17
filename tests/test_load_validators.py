"""A validator declared `skip_on_load=True` runs once, never on a fetch (#1077).

A fetch builds a nested model by validating the stored JSON, which runs the
model's validators a second time. Ferro's validator wrappers take
`skip_on_load=True` to leave one out of that load; without it a write whose
value the validator would change or reject on the way back is refused.
"""

import hashlib
import re
from pathlib import Path
from typing import Annotated, Any

import pydantic
import pytest
from pydantic import BaseModel, TypeAdapter, ValidationInfo

import ferro
from ferro import Field, Model

pytestmark = pytest.mark.backend_matrix

HASHED = "7110eda4"


def _hash(pin: str) -> str:
    return hashlib.sha1(pin.encode()).hexdigest()[:8]


class LvAccount(BaseModel):
    pin: str

    @ferro.field_validator("pin", skip_on_load=True)
    @classmethod
    def hash_pin(cls, pin: str) -> str:
        return _hash(pin)


class LvFieldBefore(BaseModel):
    pin: str

    @ferro.field_validator("pin", mode="before", skip_on_load=True)
    @classmethod
    def hash_pin(cls, pin: str, info: ValidationInfo) -> str:
        return _hash(pin)


class LvFieldWrap(BaseModel):
    pin: str

    @ferro.field_validator("pin", mode="wrap", skip_on_load=True)
    @classmethod
    def hash_pin(cls, pin: str, handler: Any) -> str:
        return _hash(handler(pin))


class LvFieldPlain(BaseModel):
    pin: str

    @ferro.field_validator("pin", mode="plain", skip_on_load=True)
    @classmethod
    def hash_pin(cls, pin: str) -> str:
        return _hash(pin)


class LvModelBefore(BaseModel):
    pin: str

    @ferro.model_validator(mode="before", skip_on_load=True)
    @classmethod
    def hash_pin(cls, data: Any) -> Any:
        return {**data, "pin": _hash(data["pin"])}


class LvModelAfter(BaseModel):
    pin: str

    @ferro.model_validator(mode="after", skip_on_load=True)
    def hash_pin(self) -> "LvModelAfter":
        self.pin = _hash(self.pin)
        return self


class LvModelWrap(BaseModel):
    pin: str

    @ferro.model_validator(mode="wrap", skip_on_load=True)
    @classmethod
    def hash_pin(cls, data: Any, handler: Any, info: ValidationInfo) -> Any:
        model = handler(data)
        model.pin = _hash(model.pin)
        return model


class LvBefore(BaseModel):
    pin: Annotated[str, ferro.BeforeValidator(_hash, skip_on_load=True)]


class LvAfter(BaseModel):
    pin: Annotated[str, ferro.AfterValidator(_hash, skip_on_load=True)]


class LvPlain(BaseModel):
    pin: Annotated[str, ferro.PlainValidator(_hash, skip_on_load=True)]


class LvWrap(BaseModel):
    pin: Annotated[
        str,
        ferro.WrapValidator(
            lambda pin, handler: _hash(handler(pin)), skip_on_load=True
        ),
    ]


class LvWallet(Model):
    id: int | None = Field(default=None, primary_key=True)
    account: LvAccount


class LvForms(Model):
    id: int | None = Field(default=None, primary_key=True)
    field_after: LvAccount
    field_before: LvFieldBefore
    field_wrap: LvFieldWrap
    field_plain: LvFieldPlain
    model_before: LvModelBefore
    model_after: LvModelAfter
    model_wrap: LvModelWrap
    before: LvBefore
    after: LvAfter
    plain: LvPlain
    wrap: LvWrap


class LvHolder(BaseModel):
    inner: LvAccount


class LvPlaces(Model):
    id: int | None = Field(default=None, primary_key=True)
    listed: list[LvAccount] = []
    named: dict[str, LvAccount] = {}
    maybe: LvAccount | None = None
    held: LvHolder | None = None


class LvCount(BaseModel):
    doubled: Annotated[
        int, ferro.PlainValidator(lambda n: int(n) * 2, skip_on_load=True)
    ]


class LvCounter(Model):
    id: int | None = Field(default=None, primary_key=True)
    count: LvCount


class LvHashedTwice(BaseModel):
    pin: str

    @pydantic.field_validator("pin")
    @classmethod
    def hash_pin(cls, pin: str) -> str:
        return _hash(pin)


class LvFourOnly(BaseModel):
    pin: str

    @pydantic.field_validator("pin")
    @classmethod
    def hash_pin(cls, pin: str) -> str:
        if len(pin) != 4:
            raise ValueError("a pin has four characters")
        return _hash(pin)


class LvTwice(Model):
    id: int | None = Field(default=None, primary_key=True)
    account: LvHashedTwice


class LvRejecting(Model):
    id: int | None = Field(default=None, primary_key=True)
    account: LvFourOnly


FORMS = [name for name in LvForms.model_fields if name != "id"]


@pytest.mark.asyncio
async def test_a_validator_skipped_on_load_runs_once(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    wallet = LvWallet(id=1, account=LvAccount(pin="1234"))
    assert wallet.account.pin == HASHED
    async with ferro.engines.session():
        await wallet.save()
    async with ferro.engines.session():
        fetched = await LvWallet.get(1)
    assert fetched.account == wallet.account
    assert fetched.account.pin == HASHED


@pytest.mark.asyncio
async def test_every_validator_form_is_skipped_on_load(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    saved = LvForms(id=1, **{name: {"pin": "1234"} for name in FORMS})
    async with ferro.engines.session():
        await saved.save()
    async with ferro.engines.session():
        fetched = await LvForms.get(1)
    for name in FORMS:
        assert getattr(saved, name).pin == HASHED, name
        assert getattr(fetched, name) == getattr(saved, name), name


@pytest.mark.asyncio
async def test_a_validator_is_skipped_wherever_the_model_sits(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    account = LvAccount(pin="1234")
    saved = LvPlaces(
        id=1,
        listed=[account],
        named={"main": account},
        maybe=account,
        held=LvHolder(inner=account),
    )
    async with ferro.engines.session():
        await saved.save()
    async with ferro.engines.session():
        fetched = await LvPlaces.get(1)
    for name in ("listed", "named", "maybe", "held"):
        assert getattr(fetched, name) == getattr(saved, name), name
    assert fetched.held.inner.pin == HASHED


def _info_free(pin: str) -> str:
    return _hash(pin)


def _with_info(pin: str, info: ValidationInfo) -> str:
    return f"{info.mode}:{_hash(pin)}"


def _field_form(module: Any, function: Any) -> type[BaseModel]:
    takes_info = function is _with_info

    class Form(BaseModel):
        pin: str

        if takes_info:

            @module.field_validator("pin")
            @classmethod
            def hash_pin(cls, pin: str, info: ValidationInfo) -> str:
                return function(pin, info)

        else:

            @module.field_validator("pin")
            @classmethod
            def hash_pin(cls, pin: str) -> str:
                return function(pin)

    return Form


def _model_form(module: Any, function: Any) -> type[BaseModel]:
    takes_info = function is _with_info

    class Form(BaseModel):
        pin: str

        if takes_info:

            @module.model_validator(mode="after")
            def hash_pin(self, info: ValidationInfo) -> Any:
                self.pin = function(self.pin, info)
                return self

        else:

            @module.model_validator(mode="after")
            def hash_pin(self) -> Any:
                self.pin = function(self.pin)
                return self

    return Form


def _annotated_form(name: str):
    def form(module: Any, function: Any) -> type[BaseModel]:
        if name == "WrapValidator":
            if function is _with_info:
                marker = module.WrapValidator(
                    lambda pin, handler, info: function(handler(pin), info)
                )
            else:
                marker = module.WrapValidator(
                    lambda pin, handler: function(handler(pin))
                )
        else:
            marker = getattr(module, name)(function)

        class Form(BaseModel):
            pin: Annotated[str, marker]

        return Form

    return form


@pytest.mark.parametrize(
    "form",
    [
        _field_form,
        _model_form,
        _annotated_form("BeforeValidator"),
        _annotated_form("AfterValidator"),
        _annotated_form("PlainValidator"),
        _annotated_form("WrapValidator"),
    ],
    ids=[
        "field_validator",
        "model_validator",
        "BeforeValidator",
        "AfterValidator",
        "PlainValidator",
        "WrapValidator",
    ],
)
@pytest.mark.parametrize("function", [_info_free, _with_info], ids=["plain", "info"])
def test_a_wrapper_without_skip_on_load_validates_as_pydantics_own(form, function):
    ours, theirs = form(ferro, function), form(pydantic, function)
    built = ours(pin="1234")
    assert built.pin == theirs(pin="1234").pin
    assert built.pin.endswith(HASHED)

    class LvParity(Model):
        id: int | None = Field(default=None, primary_key=True)
        account: ours  # ty: ignore[invalid-type-form]

    load = LvParity._hydration_converters["account"][1]
    loaded = load({"pin": "1234"})
    assert loaded.pin.endswith(HASHED), "the validator ran on the load"
    assert loaded.pin == TypeAdapter(theirs).validate_json('{"pin": "1234"}').pin
    if function is _with_info:
        assert loaded.pin.startswith("json:"), "a load is read as JSON"


@pytest.mark.parametrize(
    "validate",
    [
        lambda: LvAccount.model_validate({"pin": "1234"}),
        lambda: LvAccount(pin="1234"),
        lambda: TypeAdapter(LvAccount).validate_python(
            {"pin": "1234"}, context={"x": 1}
        ),
        lambda: TypeAdapter(LvAccount).validate_python({"pin": "1234"}, context={}),
    ],
    ids=["model_validate", "constructor", "own-context", "empty-context"],
)
def test_only_ferros_load_skips_the_validator(validate):
    assert validate().pin == HASHED


@pytest.mark.asyncio
async def test_a_skipped_plain_validator_leaves_the_declared_type_to_validate(db_url):
    await ferro.connect(db_url, auto_migrate=True)
    saved = LvCounter(id=1, count={"doubled": "2"})
    assert saved.count.doubled == 4
    async with ferro.engines.session():
        await saved.save()
    async with ferro.engines.session():
        assert (await LvCounter.get(1)).count.doubled == 4


@pytest.mark.parametrize(
    ("model", "account"),
    [(LvTwice, LvHashedTwice), (LvRejecting, LvFourOnly)],
    ids=["changes", "rejects"],
)
@pytest.mark.asyncio
async def test_a_validator_that_would_run_twice_refuses_the_save(
    db_url, model, account
):
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        with pytest.raises(ferro.DataError) as refused:
            await model(id=1, account=account(pin="1234")).save()
        assert await model.all() == []
    message = str(refused.value)
    assert f"{model.__name__}.account would not read back" in message
    assert "skip_on_load=True" in message


def test_one_module_owns_the_load_marker():
    for name in (
        "field_validator",
        "model_validator",
        "BeforeValidator",
        "AfterValidator",
        "PlainValidator",
        "WrapValidator",
    ):
        assert name in ferro.__all__
        assert getattr(ferro, name).__module__ == "ferro.validators"
    source = Path(ferro.__file__).parent
    naming = {
        path.name
        for path in source.rglob("*.py")
        if re.search(r"\bLOADING\b", path.read_text())
    }
    assert naming == {"_stored_json.py", "validators.py"}
