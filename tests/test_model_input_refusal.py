"""Whose error a model's refusal of a body is: the client's, or the server's.

```python
classify_refusal(error, 422)
# ClientRefusal(body=..., errors=(... at the keys the client sent ...))
# ServerRefusal(body=..., message="RefusalNote refused values the client did not send, ...")
```

Every framework piece answers a `ClientRefusal` as its own validation
response and a `ServerRefusal` as a server error; this file holds the split
once, without a framework.
"""

from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError, model_validator

from ferro import Field, Model, ModelInput, ModelUpdate
from ferro.model_input import ClientRefusal, ServerRefusal, classify_refusal


class RefusalNote(Model):
    __ferro_table__ = "model_input_refusal_note"

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=3)
    rank: int = Field(default=1, gt=0, alias="rankNo")
    owner_id: int = Field(default=1, gt=0)

    @model_validator(mode="after")
    def _title_allowed(self) -> "RefusalNote":
        if self.title == "bad":
            raise ValueError("title and owner disagree")
        return self


class RefusalNoteCreate(ModelInput[RefusalNote]):
    title: str
    rank: int


class RefusalNoteTitled(ModelInput[RefusalNote]):
    title: str


class RefusalNoteEdit(ModelUpdate[RefusalNote]):
    title: str
    rank: int


def _sent(form: type, values: dict[str, Any]) -> Any:
    """A body made by validation, as a framework makes the client's."""
    return TypeAdapter(form).validate_python(values)


def _refusal(call: Any) -> ValidationError:
    with pytest.raises(ValidationError) as refused:
        call()
    return refused.value


def test_an_error_that_is_no_model_refusal_is_none():
    assert classify_refusal(ValueError("x"), 422) is None
    constructed = _refusal(lambda: RefusalNote(title="long"))
    assert classify_refusal(constructed, 422) is None


@pytest.mark.parametrize(
    ("sent", "loc", "value"),
    [
        ({"title": "long"}, ("title",), "long"),
        # create_instance names an aliased field by its alias, the key sent.
        ({"title": "t", "rankNo": -5}, ("rankNo",), -5),
    ],
    ids=["field", "alias"],
)
def test_a_refused_value_the_client_sent_is_the_clients_at_its_key(sent, loc, value):
    body = _sent(RefusalNoteCreate, sent)
    error = _refusal(lambda: body.create_instance(owner_id=9))

    refusal = classify_refusal(error, 422)

    assert isinstance(refusal, ClientRefusal)
    assert refusal.body is body
    assert [(e["loc"], e["input"]) for e in refusal.errors] == [(loc, value)]


def test_an_update_names_the_key_sent_for_a_field_refused_by_name():
    body = _sent(RefusalNoteEdit, {"rankNo": -5})
    row = RefusalNote(id=1, title="t")
    refusal = classify_refusal(_refusal(lambda: body.update_instance(row)), 422)
    assert isinstance(refusal, ClientRefusal)
    assert [(e["loc"], e["input"]) for e in refusal.errors] == [(("rankNo",), -5)]


def test_a_listed_field_the_client_left_out_is_the_clients_missing_field():
    body = _sent(RefusalNoteCreate, {})
    refusal = classify_refusal(_refusal(lambda: body.create_instance()), 400)
    assert isinstance(refusal, ClientRefusal)
    assert [(e["type"], e["loc"], e["input"]) for e in refusal.errors] == [
        ("missing", ("title",), {})
    ]


def test_a_cross_field_refusal_shows_only_what_the_client_sent():
    body = _sent(RefusalNoteCreate, {"title": "bad"})
    error = _refusal(lambda: body.create_instance(owner_id=9))
    # The model's own error holds the whole row it validated, server values too.
    assert error.errors()[0]["input"]["owner_id"] == 9

    refusal = classify_refusal(error, 422)

    assert isinstance(refusal, ClientRefusal)
    assert [(e["loc"], e["input"]) for e in refusal.errors] == [((), {"title": "bad"})]


def _server_message(status: int) -> str:
    return (
        "RefusalNote refused values the client did not send, at owner_id, so they "
        "came from the server. Ferro answers this as a server error rather than "
        f"show them to the client in a {status}. Fix the server values passed to "
        "RefusalNoteCreate.create_instance()."
    )


@pytest.mark.parametrize("status", [422, 400])
def test_a_refused_server_value_makes_the_whole_refusal_the_servers(status):
    # The client's title is refused too, and still nothing is shown to it.
    body = _sent(RefusalNoteCreate, {"title": "long"})
    error = _refusal(lambda: body.create_instance(owner_id=-9))
    assert len(error.errors()) == 2

    refusal = classify_refusal(error, status)

    assert refusal == ServerRefusal(body=body, message=_server_message(status))


def test_a_body_built_by_keyword_in_code_is_the_servers():
    body = RefusalNoteTitled(title="long")
    refusal = classify_refusal(_refusal(lambda: body.create_instance()), 422)
    assert isinstance(refusal, ServerRefusal)
    assert refusal.message.startswith(
        "RefusalNote refused values the client did not send, at title,"
    )


def test_a_body_built_in_code_stays_the_servers_when_validated_again():
    built = RefusalNoteTitled(title="long")
    again = TypeAdapter(RefusalNoteTitled).validate_python(built)
    refusal = classify_refusal(_refusal(lambda: again.create_instance()), 422)
    assert isinstance(refusal, ServerRefusal)
    assert refusal.body is again
