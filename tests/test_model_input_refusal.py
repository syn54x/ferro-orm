"""Whose error a model's refusal of a body is: the client's, or the server's.

```python
classify_refusal(error, 422)
# ClientRefusal(body=..., errors=(... at the keys the client sent ...))
# ServerRefusal(body=..., message="RefusalNote refused values the client did not send, ...")
```

A refused value the client did not send has one of three sources, and the
server error names the fix for each: a server value passed to
`create_instance()`, the code that built the body, or a validator that
derived it from what was sent, named as a candidate. The stored row is never
one: an update validates no stored value it leaves. A refusal of the row as
a whole, with no place, is the client's on a body made by validation and the
code's on a body built in code.

Every framework piece answers a `ClientRefusal` as its own validation
response and a `ServerRefusal` as a server error; this file holds the split
once, without a framework.
"""

from typing import Annotated, Any

import pytest
from pydantic import BaseModel, ConfigDict
from pydantic import (
    AfterValidator,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

import ferro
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


class RefusalOwned(Model):
    __ferro_table__ = "model_input_refusal_owned"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    owner_id: int


class RefusalOwnedCreate(ModelInput[RefusalOwned]):
    title: str


class RefusalTagPage(Model):
    """A page whose field validator derives its tag from the title, through `info.data`."""

    __ferro_table__ = "model_input_refusal_tag_page"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    tag: str = Field(default="", max_length=5, validate_default=True)

    @field_validator("tag", mode="before")
    @classmethod
    def _tag_from_title(cls, value: Any, info: ValidationInfo) -> Any:
        return str(info.data.get("title", value)).lower()


class RefusalTagPageCreate(ModelInput[RefusalTagPage]):
    title: str


class RefusalBusyTagPage(Model):
    """The same page with a model validator that changes nothing."""

    __ferro_table__ = "model_input_refusal_busy_tag_page"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    tag: str = Field(default="", max_length=5, validate_default=True)

    @field_validator("tag", mode="before")
    @classmethod
    def _tag_from_title(cls, value: Any, info: ValidationInfo) -> Any:
        return str(info.data.get("title", value)).lower()

    @model_validator(mode="before")
    @classmethod
    def unrelated(cls, data: Any) -> Any:
        return data


class RefusalBusyTagPageCreate(ModelInput[RefusalBusyTagPage]):
    title: str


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
    " The value at slug came from the model validator "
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
    # Even with a before model validator, which validates the columns it
    # changes, a stored value the update leaves is never validated, so no
    # refusal of an update comes from the stored row.
    row = RefusalPage.model_construct(id=1, title="short", slug="short", owner_id=-1)
    body = _sent(RefusalPageEdit, {"title": "tiny"})
    assert body.update_instance(row) == {"title", "slug"}
    assert (row.slug, row.owner_id) == ("tiny", -1)


def test_a_required_column_nobody_gave_is_a_server_value_to_pass():
    body = _sent(RefusalOwnedCreate, {"title": "t"})
    refusal = classify_refusal(_refusal(lambda: body.create_instance()), 422)
    assert refusal == ServerRefusal(
        body=body,
        message=HEAD.format(model="RefusalOwned", status=422)
        + " The value at owner_id came from the server: fix the server values "
        "passed to RefusalOwnedCreate.create_instance().",
    )


# The tag's default is validated, so it is a candidate beside the validators.
@pytest.mark.parametrize(
    ("form", "candidates"),
    [
        (
            RefusalTagPageCreate,
            "the default of RefusalTagPage.tag, the validator "
            "RefusalTagPage._tag_from_title",
        ),
        (
            RefusalBusyTagPageCreate,
            "the default of RefusalBusyTagPage.tag, the model validator "
            "RefusalBusyTagPage.unrelated, the validator "
            "RefusalBusyTagPage._tag_from_title",
        ),
    ],
    ids=["field-validator", "with-an-unrelated-model-validator"],
)
def test_a_derived_column_names_every_candidate_and_none_as_certain(form, candidates):
    body = _sent(form, {"title": "A Long Title"})
    refusal = classify_refusal(_refusal(lambda: body.create_instance()), 422)
    model = form.dto_model.__name__
    assert refusal == ServerRefusal(
        body=body,
        message=HEAD.format(model=model, status=422)
        + f" The value at tag came from one of: {candidates}. Change that one so it "
        f"gives tag a value {model} accepts.",
    )


@pytest.mark.parametrize("kind", ["create", "update"])
def test_a_refusal_of_the_row_as_a_whole_is_the_clients_on_a_validated_body(kind):
    if kind == "create":
        body = _sent(RefusalNoteCreate, {"title": "bad"})
        error = _refusal(lambda: body.create_instance(owner_id=9))
    else:
        body = _sent(RefusalNoteEdit, {"title": "bad"})
        error = _refusal(lambda: body.update_instance(RefusalNote(id=1, title="t")))
    refusal = classify_refusal(error, 422)
    assert isinstance(refusal, ClientRefusal)
    assert [(e["loc"], e["input"]) for e in refusal.errors] == [((), {"title": "bad"})]


@pytest.mark.parametrize("form", [RefusalNoteTitled, RefusalNoteEdit])
def test_a_refusal_of_the_row_as_a_whole_is_the_codes_on_a_built_body(form):
    if form is RefusalNoteTitled:
        body = RefusalNoteTitled(title="bad")
        error = _refusal(lambda: body.create_instance(owner_id=1))
    else:
        body = RefusalNoteEdit(title="bad")
        error = _refusal(lambda: body.update_instance(RefusalNote(id=1, title="t")))
    assert error.errors()[0]["loc"] == ()
    refusal = classify_refusal(error, 400)
    # The create passed a server value, which may be the one at fault too.
    gave, fix = (
        (
            "the code that built the body and the server gave",
            "RefusalNoteTitled() and to RefusalNoteTitled.create_instance()",
        )
        if form is RefusalNoteTitled
        else ("the code that built the body gave", "RefusalNoteEdit()")
    )
    assert refusal == ServerRefusal(
        body=body,
        message=HEAD.format(model="RefusalNote", status=400)
        + f" The row was refused as a whole, and {gave} its values: fix the "
        f"values passed to {fix}.",
    )


def _strip(value: str) -> str:
    return value.strip()


WrappedTitle = Annotated[str, ferro.AfterValidator(_strip, skip_on_load=True)]


class RefusalMeta(BaseModel):
    """A nested JSON value whose own validator reads `info`."""

    label: str = ""

    @field_validator("label")
    @classmethod
    def _labelled(cls, value: str, info: ValidationInfo) -> str:
        return value


class RefusalWrappedPage(Model):
    """A page whose slug a model validator derives, beside Ferro's load-skipping wrappers."""

    __ferro_table__ = "model_input_refusal_wrapped_page"

    id: int | None = Field(default=None, primary_key=True)
    title: WrappedTitle
    tag: Annotated[str, ferro.BeforeValidator(_strip, skip_on_load=True)] = ""
    meta: RefusalMeta | None = None
    slug: str = Field(default="", max_length=10)

    @model_validator(mode="before")
    @classmethod
    def _slug_from_title(cls, data: Any) -> Any:
        if isinstance(data, dict) and "title" in data:
            return {**data, "slug": str(data["title"]).lower().replace(" ", "-")}
        return data


class RefusalWrappedPageCreate(ModelInput[RefusalWrappedPage]):
    title: WrappedTitle


def test_a_derived_column_names_only_the_users_own_candidates():
    # A wrapper whose function reads no info validates only its own field, and
    # a nested model's validators cannot set a column of this row.
    body = _sent(RefusalWrappedPageCreate, {"title": "A Much Longer Title"})
    refusal = classify_refusal(_refusal(lambda: body.create_instance()), 422)
    assert refusal == ServerRefusal(
        body=body,
        message=HEAD.format(model="RefusalWrappedPage", status=422)
        + " The value at slug came from the model validator "
        "RefusalWrappedPage._slug_from_title. Change "
        "RefusalWrappedPage._slug_from_title so it gives slug a value "
        "RefusalWrappedPage accepts.",
    )


def _too_long() -> str:
    return "far too long a code"


class RefusalMemo(Model):
    __ferro_table__ = "model_input_refusal_memo"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    code: str = Field(default_factory=_too_long, max_length=10, validate_default=True)


class RefusalMemoCreate(ModelInput[RefusalMemo]):
    title: str


class RefusalStrictMemo(Model):
    __ferro_table__ = "model_input_refusal_strict_memo"

    model_config = ConfigDict(validate_default=True)

    id: int | None = Field(default=None, primary_key=True)
    title: str
    rank: int = Field(default=-1, gt=0)


class RefusalStrictMemoCreate(ModelInput[RefusalStrictMemo]):
    title: str


@pytest.mark.parametrize(
    ("form", "key", "source"),
    [
        (RefusalMemoCreate, "code", "RefusalMemo.code's default_factory"),
        (RefusalStrictMemoCreate, "rank", "RefusalStrictMemo.rank's default"),
    ],
    ids=["field", "model-config"],
)
def test_a_refused_default_names_the_default_as_its_source(form, key, source):
    # Nothing could have changed the column, so its value is the default.
    body = _sent(form, {"title": "t"})
    refusal = classify_refusal(_refusal(lambda: body.create_instance()), 422)
    model = form.dto_model.__name__
    assert refusal == ServerRefusal(
        body=body,
        message=HEAD.format(model=model, status=422)
        + f" The value at {key} came from {source}. Change {source} so it gives "
        f"{key} a value {model} accepts.",
    )


class RefusalNormalMemo(Model):
    """A validated default beside a model validator that never touches it."""

    __ferro_table__ = "model_input_refusal_normal_memo"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    code: str = Field(default_factory=_too_long, max_length=10, validate_default=True)

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("title"), str):
            return {**data, "title": data["title"].strip()}
        return data


class RefusalNormalMemoCreate(ModelInput[RefusalNormalMemo]):
    title: str


LambdaTitle = Annotated[str, AfterValidator(lambda value, info: value.strip())]


class RefusalLambdaMemo(Model):
    """A validated default beside an anonymous validator that reads `info`."""

    __ferro_table__ = "model_input_refusal_lambda_memo"

    id: int | None = Field(default=None, primary_key=True)
    title: LambdaTitle
    rank: int = Field(default=-1, gt=0, validate_default=True)


class RefusalLambdaMemoCreate(ModelInput[RefusalLambdaMemo]):
    title: LambdaTitle


# A validated default is a candidate beside every validator that could have set
# the column; neither is named as certain.
@pytest.mark.parametrize(
    ("form", "key", "listed"),
    [
        (
            RefusalNormalMemoCreate,
            "code",
            "the default_factory of RefusalNormalMemo.code, the model validator "
            "RefusalNormalMemo._normalize",
        ),
        (
            RefusalLambdaMemoCreate,
            "rank",
            "the default of RefusalLambdaMemo.rank, a validator in "
            "RefusalLambdaMemo's schema",
        ),
    ],
    ids=["default-and-model-validator", "default-and-anonymous-validator"],
)
def test_a_validated_default_is_listed_beside_the_validators(form, key, listed):
    body = _sent(form, {"title": " hi "})
    refusal = classify_refusal(_refusal(lambda: body.create_instance()), 422)
    model = form.dto_model.__name__
    assert refusal == ServerRefusal(
        body=body,
        message=HEAD.format(model=model, status=422)
        + f" The value at {key} came from one of: {listed}. Change that one so it "
        f"gives {key} a value {model} accepts.",
    )


def _titled(value: str, info: ValidationInfo) -> str:
    return value


InfoTitle = Annotated[str, ferro.AfterValidator(_titled, skip_on_load=True)]


class RefusalBlamePage(Model):
    """A code a model validator derives, beside a validator on the code itself."""

    __ferro_table__ = "model_input_refusal_blame_page"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    code: str = Field(default="", max_length=5)

    @model_validator(mode="before")
    @classmethod
    def _code_from_title(cls, data: Any) -> Any:
        if isinstance(data, dict) and "title" in data:
            return {**data, "code": str(data["title"])}
        return data

    @field_validator("code")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()


class RefusalBlamePageCreate(ModelInput[RefusalBlamePage]):
    title: str


class RefusalInfoWrappedPage(Model):
    """A code a model validator derives, beside a wrapped validator that reads `info`."""

    __ferro_table__ = "model_input_refusal_info_wrapped_page"

    id: int | None = Field(default=None, primary_key=True)
    title: InfoTitle
    code: str = Field(default="", max_length=5)

    @model_validator(mode="before")
    @classmethod
    def _code_from_title(cls, data: Any) -> Any:
        if isinstance(data, dict) and "title" in data:
            return {**data, "code": str(data["title"])}
        return data


class RefusalInfoWrappedPageCreate(ModelInput[RefusalInfoWrappedPage]):
    title: InfoTitle


class RefusalSlugged(Model):
    """A constrained column beside a validator, which Pydantic runs as functions."""

    __ferro_table__ = "model_input_refusal_slugged"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    slug: Annotated[str, AfterValidator(str.strip), Field(max_length=5)] = ""

    @model_validator(mode="before")
    @classmethod
    def _slug(cls, data: Any) -> Any:
        if isinstance(data, dict) and "title" in data:
            return {**data, "slug": str(data["title"])}
        return data


class RefusalSluggedCreate(ModelInput[RefusalSlugged]):
    title: str


class RefusalAliasedPage(Model):
    """A code the model reads at an alias, which a model validator derives."""

    __ferro_table__ = "model_input_refusal_aliased_page"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    code: str = Field(default="", max_length=5, validation_alias="codeKey")

    @model_validator(mode="before")
    @classmethod
    def _code_from_title(cls, data: Any) -> Any:
        if isinstance(data, dict) and "title" in data:
            return {**data, "codeKey": str(data["title"])}
        return data

    @field_validator("code")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()


class RefusalAliasedPageCreate(ModelInput[RefusalAliasedPage]):
    title: str


# Only what the user declared is named; anything else is said in words.
@pytest.mark.parametrize(
    ("form", "key", "who", "change"),
    [
        (
            RefusalBlamePageCreate,
            "code",
            "one of: the model validator RefusalBlamePage._code_from_title, the "
            "validator RefusalBlamePage._lower",
            "Change that validator",
        ),
        (
            RefusalInfoWrappedPageCreate,
            "code",
            "one of: the model validator RefusalInfoWrappedPage._code_from_title, "
            "the validator _titled on RefusalInfoWrappedPage.title",
            "Change that validator",
        ),
        (
            RefusalSluggedCreate,
            "slug",
            "one of: the model validator RefusalSlugged._slug, a validator in "
            "RefusalSlugged's schema",
            "Change that validator",
        ),
        (
            RefusalAliasedPageCreate,
            "codeKey",
            "one of: the model validator RefusalAliasedPage._code_from_title, the "
            "validator RefusalAliasedPage._lower",
            "Change that validator",
        ),
    ],
    ids=["several", "wrapped-reads-info", "constrained-annotated", "aliased"],
)
def test_a_derived_column_names_what_the_user_declared(form, key, who, change):
    body = _sent(form, {"title": "A Long Title"})
    refusal = classify_refusal(_refusal(lambda: body.create_instance()), 422)
    model = form.dto_model.__name__
    assert refusal == ServerRefusal(
        body=body,
        message=HEAD.format(model=model, status=422)
        + f" The value at {key} came from {who}. {change} so it gives {key} a "
        f"value {model} accepts.",
    )
    assert "partial" not in refusal.message
    assert " at 0x" not in refusal.message


class RefusalDefaultedPage(Model):
    """A code with a validated default, which a model validator derives."""

    __ferro_table__ = "model_input_refusal_defaulted_page"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    code: str = Field(default="", max_length=5, validate_default=True)

    @model_validator(mode="before")
    @classmethod
    def _code_from_title(cls, data: Any) -> Any:
        if isinstance(data, dict) and "title" in data:
            return {**data, "code": str(data["title"])}
        return data


class RefusalDefaultedPageCreate(ModelInput[RefusalDefaultedPage]):
    title: str


class RefusalDefaultedPageEdit(ModelUpdate[RefusalDefaultedPage]):
    title: str


# Only a create fills an unsent column with its default, so an update never names it.
@pytest.mark.parametrize(
    ("form", "who", "change"),
    [
        (
            RefusalDefaultedPageCreate,
            "one of: the default of RefusalDefaultedPage.code, the model validator "
            "RefusalDefaultedPage._code_from_title",
            "Change that one",
        ),
        (
            RefusalDefaultedPageEdit,
            "the model validator RefusalDefaultedPage._code_from_title",
            "Change RefusalDefaultedPage._code_from_title",
        ),
    ],
    ids=["create", "update"],
)
def test_a_validated_default_is_a_candidate_on_a_create_only(form, who, change):
    body = _sent(form, {"title": "A Long Title"})
    if form is RefusalDefaultedPageCreate:
        error = _refusal(lambda: body.create_instance())
    else:
        error = _refusal(
            lambda: body.update_instance(RefusalDefaultedPage(id=1, title="t"))
        )
    refusal = classify_refusal(error, 422)
    assert refusal == ServerRefusal(
        body=body,
        message=HEAD.format(model="RefusalDefaultedPage", status=422)
        + f" The value at code came from {who}. {change} so it gives code a value "
        "RefusalDefaultedPage accepts.",
    )


class RefusalDropper(Model):
    """A model whose before validator hands patch() back a broken row."""

    __ferro_table__ = "model_input_refusal_dropper"

    id: int | None = Field(default=None, primary_key=True)
    title: str = ""

    @model_validator(mode="before")
    @classmethod
    def _tidy(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("title") == "drop":
            return {key: value for key, value in data.items() if key != "title"}
        if isinstance(data, dict) and data.get("title") == "list":
            return list(data.items())
        if isinstance(data, dict) and data.get("title") == "none":
            return None  # the forgotten `return data`
        if isinstance(data, dict) and data.get("title") == "int":
            return 1
        return data


class RefusalDropperEdit(ModelUpdate[RefusalDropper]):
    title: str


@pytest.mark.parametrize(
    ("title", "returned"),
    [
        ("drop", "a dict without title"),
        ("list", "a list"),
        ("none", "None"),
        ("int", "an int"),
    ],
)
def test_a_before_validator_that_breaks_the_patch_row_is_the_developers_type_error(
    title, returned
):
    body = _sent(RefusalDropperEdit, {"title": title})
    with pytest.raises(TypeError) as refused:
        body.update_instance(RefusalDropper(id=1, title="t"))
    assert str(refused.value) == (
        "patch() cannot read the row the model validator RefusalDropper._tidy "
        f"returned: it is {returned}, and patch() needs a dict holding every field "
        "it sends. Change RefusalDropper._tidy to return the row it was given as a "
        "dict, with every field in it."
    )
    assert classify_refusal(refused.value, 422) is None
