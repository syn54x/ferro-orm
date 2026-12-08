"""Whose error a model's refusal of a body is: the client's, or the server's.

```python
classify_refusal(error, 422)
# ClientRefusal(body=..., errors=(... at the keys the client sent ...))
# ServerRefusal(body=..., message="RefusalNote refused values the client did not send, ...")
```

A refused value the client did not send has one of three sources, and the
server error names the fix for each: a server value passed to
`create_instance()`, the code that built the body, or a model validator that
derived it from what was sent. The stored row is never one: an update
validates no stored value it leaves.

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


class RefusalPage(Model):
    __ferro_table__ = "model_input_refusal_page"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    slug: str = Field(default="", max_length=10)
    owner_id: int = Field(default=1, gt=0)

    @model_validator(mode="before")
    @classmethod
    def _slug_from_title(cls, data: Any) -> Any:
        if isinstance(data, dict) and "title" in data:
            return {**data, "slug": str(data["title"]).lower().replace(" ", "-")}
        return data


class RefusalPageCreate(ModelInput[RefusalPage]):
    title: str


class RefusalPageEdit(ModelUpdate[RefusalPage]):
    title: str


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


HEAD = (
    "{model} refused values the client did not send, so Ferro answers this as a "
    "server error rather than show them to the client in a {status}."
)
DERIVED = (
    " The value at slug was set by the model validator "
    "RefusalPage._slug_from_title. Change RefusalPage._slug_from_title so it "
    "gives slug a value RefusalPage accepts."
)


def _server_message(status: int) -> str:
    return HEAD.format(model="RefusalNote", status=status) + (
        " The value at owner_id came from the server: fix the server values "
        "passed to RefusalNoteCreate.create_instance()."
    )


@pytest.mark.parametrize("status", [422, 400])
def test_a_refused_server_value_makes_the_whole_refusal_the_servers(status):
    # The client's title is refused too, and still nothing is shown to it.
    body = _sent(RefusalNoteCreate, {"title": "long"})
    error = _refusal(lambda: body.create_instance(owner_id=-9))
    assert len(error.errors()) == 2

    refusal = classify_refusal(error, status)

    assert refusal == ServerRefusal(body=body, message=_server_message(status))


@pytest.mark.parametrize("form", [RefusalNoteTitled, RefusalNoteEdit])
def test_a_body_built_by_keyword_in_code_is_the_servers_naming_its_constructor(form):
    if form is RefusalNoteTitled:
        body = RefusalNoteTitled(title="long")
        error = _refusal(lambda: body.create_instance())
    else:
        body = RefusalNoteEdit(title="long")
        error = _refusal(lambda: body.update_instance(RefusalNote(id=1, title="t")))
    refusal = classify_refusal(error, 422)
    assert refusal == ServerRefusal(
        body=body,
        message=HEAD.format(model="RefusalNote", status=422)
        + " The value at title came from the code that built the body: fix the "
        f"values passed to {form.__name__}().",
    )


def test_a_body_built_in_code_stays_the_servers_when_validated_again():
    built = RefusalNoteTitled(title="long")
    again = TypeAdapter(RefusalNoteTitled).validate_python(built)
    refusal = classify_refusal(_refusal(lambda: again.create_instance()), 422)
    assert isinstance(refusal, ServerRefusal)
    assert refusal.body is again


def test_a_column_a_model_validator_derives_on_create_names_the_validator():
    body = _sent(RefusalPageCreate, {"title": "A Much Longer Title"})
    refusal = classify_refusal(_refusal(lambda: body.create_instance()), 422)
    assert refusal == ServerRefusal(
        body=body, message=HEAD.format(model="RefusalPage", status=422) + DERIVED
    )


def test_a_column_a_model_validator_derives_on_update_names_the_validator():
    body = _sent(RefusalPageEdit, {"title": "A Much Longer Title"})
    row = RefusalPage(id=1, title="short")
    refusal = classify_refusal(_refusal(lambda: body.update_instance(row)), 400)
    assert refusal == ServerRefusal(
        body=body, message=HEAD.format(model="RefusalPage", status=400) + DERIVED
    )


def test_a_server_value_and_a_derived_column_each_name_their_fix():
    body = _sent(RefusalPageCreate, {"title": "A Much Longer Title"})
    error = _refusal(lambda: body.create_instance(owner_id=-9))
    refusal = classify_refusal(error, 422)
    assert isinstance(refusal, ServerRefusal)
    assert (
        refusal.message
        == HEAD.format(model="RefusalPage", status=422)
        + (
            " The value at owner_id came from the server: fix the server values "
            "passed to RefusalPageCreate.create_instance()."
        )
        + DERIVED
    )


def test_an_update_never_validates_a_stored_value_it_leaves():
    # So no refusal of an update comes from the stored row.
    row = RefusalNote.model_construct(id=1, title="far too long", rank=1, owner_id=-1)
    body = _sent(RefusalNoteEdit, {"rankNo": 2})
    assert body.update_instance(row) == {"rank"}
