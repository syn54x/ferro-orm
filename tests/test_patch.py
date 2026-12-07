"""Proof (#1097, #1072): a refused patch reports only what the caller sent."""

import pytest
from pydantic import ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError

from ferro import Field, Model, clear_registry, reset_engine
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


def _item(mode: str):
    class Item(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str
        starts: int = 0
        ends: int = 10
        is_admin: bool = False
        owner_id: int = 0

        if mode == "after":

            @model_validator(mode="after")
            def ordered(self):
                if self.ends < self.starts:
                    raise ValueError("ends must not be before starts")
                return self

        elif mode == "before":

            @model_validator(mode="before")
            @classmethod
            def ordered(cls, data):
                if data.get("ends", 10) < data.get("starts", 0):
                    raise ValueError("ends must not be before starts")
                return data

        elif mode == "wrap":

            @model_validator(mode="wrap")
            @classmethod
            def ordered(cls, data, handler):
                if data.get("ends", 10) < data.get("starts", 0):
                    raise ValueError("ends must not be before starts")
                return handler(data)

        elif mode == "custom":

            @model_validator(mode="after")
            def ordered(self):
                if self.ends < self.starts:
                    raise PydanticCustomError(
                        "order", "ends {ends} is before starts", {"ends": self.ends}
                    )
                return self

        elif mode == "field":

            @field_validator("ends")
            @classmethod
            def ordered(cls, ends: int, info: ValidationInfo) -> int:
                if ends < info.data["starts"]:
                    raise ValueError("ends must not be before starts")
                return ends

    return Item(id=1, title="hello", starts=1, is_admin=True, owner_id=7)


@pytest.mark.parametrize(
    ("mode", "loc", "kind", "expected_input"),
    [
        ("after", (), "value_error", {"ends": -1}),
        ("before", (), "value_error", {"ends": -1}),
        ("wrap", (), "value_error", {"ends": -1}),
        ("custom", (), "order", {"ends": -1}),
        ("field", ("ends",), "value_error", -1),
    ],
)
def test_a_refused_patch_carries_only_what_was_sent(mode, loc, kind, expected_input):
    row = _item(mode)
    with pytest.raises(ValidationError) as refusal:
        row.patch({"ends": -1})

    (error,) = refusal.value.errors(include_url=False)
    assert error["loc"] == loc
    assert error["type"] == kind
    assert "ends must not be before starts" in error["msg"] or kind == "order"
    if kind == "order":
        assert error["ctx"] == {"ends": -1}
        assert error["msg"] == "ends -1 is before starts"
    assert error["input"] == expected_input
    dumped = refusal.value.json(include_url=False)
    assert "hello" not in dumped and "is_admin" not in dumped and "owner_id" not in dumped
    assert row.ends == 10  # the refusal left the instance as it was
