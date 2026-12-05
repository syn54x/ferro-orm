"""A Ferro model validates a body as a plain Pydantic model does.

```python
class Event(Model):
    id: int | None = Field(default=None, primary_key=True)
    at: datetime = Field(strict=True)

Event.model_validate_json('{"at": "2026-03-01T15:00:00Z"}')
# Event(id=None, at=datetime.datetime(2026, 3, 1, 15, 0, tzinfo=TzInfo(0)))
```

Validation never runs `Model.__init__`, so JSON stays in JSON mode, where a
strict field takes its JSON spelling. The constructor's refusals move: a
generated column is a `generated_column` error at its key, and a relation or
retired name is Pydantic's own `extra_forbidden`. Each test declares its own
models in an empty registry.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from ferro import (
    Field,
    Forward,
    Model,
    Relation,
    clear_registry,
    fn,
    reset_engine,
)
from ferro.metaclass import generated_refusal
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


class Mood(Enum):
    CALM = "calm"
    BRISK = "brisk"


# Each kind, and a JSON body a plain Pydantic model takes for it.
STRICT_KINDS: list[tuple[Any, str]] = [
    (datetime, '"2026-03-01T15:00:00Z"'),
    (date, '"2026-03-01"'),
    (timedelta, '"PT90S"'),
    (UUID, '"12345678-1234-5678-1234-567812345678"'),
    (bytes, '"ferris"'),
    (Mood, '"brisk"'),
    (Decimal, '"12.50"'),
    (tuple[int, int], "[1, 2]"),
    (set[int], "[1, 2]"),
]


@pytest.mark.parametrize(
    ("kind", "value"), STRICT_KINDS, ids=[str(kind) for kind, _ in STRICT_KINDS]
)
def test_a_strict_field_validates_from_json_as_on_a_plain_pydantic_model(kind, value):
    class Reading(Model):
        id: int | None = Field(default=None, primary_key=True)
        v: kind = Field(strict=True)  # ty: ignore[invalid-type-form]

    class Plain(BaseModel):
        v: kind = Field(strict=True)  # ty: ignore[invalid-type-form]

    body = f'{{"v": {value}}}'

    assert Reading.model_validate_json(body).v == Plain.model_validate_json(body).v


def test_a_strict_model_validates_from_json_alone_and_in_a_type_adapter():
    class Payment(Model):
        model_config = ConfigDict(strict=True)

        id: int | None = Field(default=None, primary_key=True)
        at: datetime
        amount: Decimal
        token: UUID

    body = (
        '{"at": "2026-03-01T15:00:00Z", "amount": "12.50", '
        '"token": "12345678-1234-5678-1234-567812345678"}'
    )

    alone = Payment.model_validate_json(body)
    (listed,) = TypeAdapter(list[Payment]).validate_json(f"[{body}]")

    for payment in (alone, listed):
        assert isinstance(payment.at, datetime)
        assert isinstance(payment.amount, Decimal)
        assert isinstance(payment.token, UUID)


def _declare_transaction() -> type[Model]:
    class Transaction(Model):
        id: int | None = Field(default=None, primary_key=True)
        amount_minor: int
        direction: int = Field(
            generated=lambda transaction: fn.sign(transaction.amount_minor)
        )

    return Transaction


def test_a_generated_column_in_a_validated_body_is_refused_naming_the_fix():
    Transaction = _declare_transaction()

    for validate in (
        lambda: Transaction.model_validate_json('{"amount_minor": -5, "direction": 1}'),
        lambda: Transaction.model_validate({"amount_minor": -5, "direction": 1}),
    ):
        with pytest.raises(ValidationError) as refused:
            validate()

        (error,) = refused.value.errors()
        assert error["loc"] == ("direction",)
        assert error["type"] == "generated_column"
        assert error["msg"].startswith(generated_refusal(Transaction, "direction"))
        assert error["msg"].endswith("; drop direction from the input")


@pytest.mark.parametrize("annotation", [int | None, int], ids=["optional", "required"])
@pytest.mark.parametrize("where", ["config", "field"])
def test_validate_default_never_runs_the_generated_refusal_on_an_absent_key(
    where, annotation
):
    # The default is Ferro's placeholder until a save reads the value back.
    config = ConfigDict(validate_default=True) if where == "config" else ConfigDict()
    validate_default = {"validate_default": True} if where == "field" else {}

    class Transaction(Model):
        model_config = config

        id: int | None = Field(default=None, primary_key=True)
        amount_minor: int
        direction: annotation = Field(  # ty: ignore[invalid-type-form]
            generated=lambda transaction: fn.sign(transaction.amount_minor),
            **validate_default,
        )

    for build in (
        lambda: Transaction(amount_minor=-5),
        lambda: Transaction.model_validate({"amount_minor": -5}),
        lambda: Transaction.model_validate_json('{"amount_minor": -5}'),
    ):
        assert build().direction is None

    with pytest.raises(TypeError, match="drop direction= from the call"):
        Transaction(amount_minor=-5, direction=1)
    for validate in (
        lambda: Transaction.model_validate({"amount_minor": -5, "direction": 1}),
        lambda: Transaction.model_validate_json('{"amount_minor": -5, "direction": 1}'),
    ):
        with pytest.raises(ValidationError) as refused:
            validate()
        (error,) = refused.value.errors()
        assert (error["loc"], error["type"]) == (("direction",), "generated_column")


def test_a_relation_or_retired_name_in_a_validated_body_is_an_extra_input():
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        handle: str
        team_id: int = Field(foreign_key=Team)
        nickname: str | None = Field(default=None, retired=True)

        team: Relation[Team] = Forward("team_id")

    for body, key in (
        ('{"handle": "ferris", "team_id": 1, "team": {"id": 1}}', "team"),
        ('{"handle": "ferris", "team_id": 1, "nickname": "crab"}', "nickname"),
    ):
        with pytest.raises(ValidationError) as refused:
            Player.model_validate_json(body)

        (error,) = refused.value.errors()
        assert error["type"] == "extra_forbidden"
        assert error["loc"] == (key,)


def test_model_and_field_validators_run_as_on_a_plain_pydantic_model():
    seen: list[dict[str, Any]] = []

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        handle: str
        joined: date

        @model_validator(mode="before")
        @classmethod
        def _fill_handle(cls, data: Any) -> Any:
            return {"handle": "ferris", **data}

        @field_validator("joined")
        @classmethod
        def _record(cls, value: date, info: Any) -> date:
            seen.append(dict(info.data))
            return value

    player = Player.model_validate({"id": 7, "joined": "2026-03-01"})

    assert player.handle == "ferris"
    assert seen == [{"id": 7, "handle": "ferris"}]


def test_a_subclass_init_of_its_own_still_runs_on_validation():
    calls: list[dict[str, Any]] = []

    class Player(Model):
        id: int | None = Field(default=None, primary_key=True)
        handle: str

        def __init__(self, **data: Any) -> None:
            calls.append(data)
            super().__init__(**data)

    Player.model_validate({"handle": "ferris"})

    assert calls == [{"handle": "ferris"}]


def test_validation_leaves_the_instance_and_json_schema_as_the_constructor_does():
    class Team(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Transaction(Model):
        id: int | None = Field(default=None, primary_key=True)
        amount_minor: int
        direction: int = Field(
            generated=lambda transaction: fn.sign(transaction.amount_minor)
        )
        team_id: int | None = Field(default=None, foreign_key=Team)

        team: Relation[Team | None] = Forward("team_id")

    transaction = Transaction.model_validate_json('{"amount_minor": -5, "team_id": 1}')

    assert transaction.__pydantic_extra__ is None
    assert list(transaction.model_dump()) == [
        "id",
        "amount_minor",
        "direction",
        "team_id",
    ]
    assert transaction.model_fields_set == {"amount_minor", "team_id"}

    schema = Transaction.model_json_schema()
    assert list(schema["properties"]) == ["id", "amount_minor", "direction", "team_id"]

    clear_registry()
    REGISTRY.reset_for_test()

    class Team(Model):  # noqa: F811 - the same model, declared again for the plain twin
        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Transaction(Model):  # noqa: F811
        id: int | None = Field(default=None, primary_key=True)
        amount_minor: int
        direction: int = Field(default=None)
        team_id: int | None = Field(default=None, foreign_key=Team)

        team: Relation[Team | None] = Forward("team_id")

    plain = Transaction.model_json_schema()["properties"]["direction"]
    assert schema["properties"]["direction"] == plain
