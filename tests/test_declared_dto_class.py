"""A DTO declared as a class is checked once, whatever form it is declared on.

`class FolioCard(ModelReader[Folio])`, `class FolioCard(ModelInput[Folio])`
and `class FolioCard(ModelUpdate[Folio])` pass the same checks, and each
refusal names the class line or the class field to change: a declared class
has no lambda to edit.
"""

import dataclasses
from typing import Any, ClassVar, TypeVar

import pytest
from pydantic import BaseModel, TypeAdapter

from ferro import (
    Field,
    Model,
    ModelInput,
    ModelReader,
    ModelUpdate,
    Read,
    Update,
    Write,
    create_dto,
    fn,
)


class Folio(Model):
    __ferro_dtos__ = {"FolioPublic": Read(lambda folio: (folio.id,))}

    id: int | None = Field(default=None, primary_key=True)
    title: str = ""
    body: str = ""
    views: int = Field(default=0, frozen=True)
    word_count: int = Field(generated=lambda folio: fn.length(folio.body))


class FolioStamp:
    pass


class FolioShade(BaseModel):
    width: int


FolioT = TypeVar("FolioT")


class FolioReadParent(ModelReader[Folio]):
    id: int


class FolioWriteParent(ModelInput[Folio]):
    title: str


class FolioUpdateParent(ModelUpdate[Folio]):
    title: str


FORMS = {
    "ModelReader": (ModelReader, "reads", "model reader", FolioReadParent),
    "ModelInput": (ModelInput, "takes", "model input", FolioWriteParent),
    "ModelUpdate": (ModelUpdate, "takes", "model input", FolioUpdateParent),
}
OWN_CLASS = {
    "ModelReader": (
        "For a value that is not a column, write a class of your own and fill it "
        "from the reader's rows."
    ),
    "ModelInput": (
        "To accept a value that is not a column, write a class of your own and "
        "hand its column values to the input, as "
        "TypeAdapter(FolioCard).validate_python(values)."
    ),
}
OWN_CLASS["ModelUpdate"] = OWN_CLASS["ModelInput"]


def _refusal_of(form: str, source: str) -> str:
    base, _, _, parent = FORMS[form]
    scope: dict[str, Any] = {
        form: base,
        "Folio": Folio,
        "FolioStamp": FolioStamp,
        "FolioShade": FolioShade,
        "FolioT": FolioT,
        "FolioParent": parent,
        "ClassVar": ClassVar,
    }
    with pytest.raises(TypeError) as refused:
        exec(source, scope)
    return str(refused.value)


def _expected(form: str, case: str) -> tuple[str, str]:
    """The class `case` declares on `form`, and the refusal it gets."""
    _, verb, noun, _ = FORMS[form]
    line = "id: int" if form == "ModelReader" else "title: str"
    fix = (
        f"declare it as class FolioCard({form}[<Model>]), with the Model whose "
        f"columns it {verb} in place of <Model>."
    )
    not_a_column = (
        "FolioCard.{key} is {what}, which is not a column of Folio: a "
        f"{noun} lists its model's columns by annotation and nothing else. "
        f"{OWN_CLASS[form]}"
    )
    cases = {
        "no-model": (
            f"class FolioCard({form}):\n    {line}\n",
            f"class FolioCard({form}) names no model: {fix}",
        ),
        **{
            case: (
                f"class FolioCard({form}[{bound}]):\n    {line}\n",
                f"class FolioCard({form}[{bound}]) binds {bound}, which is not a "
                f"Model: {fix}",
            )
            for case, bound in (
                ("not-a-model", "int"),
                ("a-pydantic-model", "FolioShade"),
                ("a-type-variable", "FolioT"),
            )
        },
        "second-base": (
            f"class FolioCard({form}[Folio], FolioStamp):\n    {line}\n",
            f"class FolioCard({form}[Folio], FolioStamp) has a second base, "
            f"FolioStamp: declare it as class FolioCard({form}[Folio]), and write a "
            "class of your own for what is not a column.",
        ),
        "subclass": (
            f"class FolioCard(FolioParent):\n    {line}\n",
            f"class FolioCard({FORMS[form][3].__name__}) subclasses "
            f"{FORMS[form][3].__name__}, a {noun}: declare it as class "
            f"FolioCard({form}[Folio]) and list each column it {verb}.",
        ),
        "method": (
            f"class FolioCard({form}[Folio]):\n    {line}\n"
            "    def shout(self):\n        return 1\n",
            not_a_column.format(key="shout", what="a method"),
        ),
        "attribute": (
            f"class FolioCard({form}[Folio]):\n    {line}\n    limit = 3\n",
            not_a_column.format(key="limit", what="an attribute"),
        ),
        "classvar": (
            f"class FolioCard({form}[Folio]):\n    {line}\n"
            "    limit: ClassVar[int] = 3\n",
            not_a_column.format(key="limit", what="a ClassVar"),
        ),
        "no-column": (
            f'class FolioCard({form}[Folio]):\n    """Only a docstring."""\n',
            f"class FolioCard({form}[Folio]) lists no column: declare each column "
            f"it {verb} by annotation, such as `{line}`.",
        ),
        "misspelled": (
            f"class FolioCard({form}[Folio]):\n    titel: str\n",
            f"FolioCard.titel {verb} folio.titel, but Folio has no column 'titel'. "
            "Did you mean folio.title? A DTO lists its model's own columns only: "
            "remove FolioCard.titel, or write that class yourself.",
        ),
        "taken-name": (
            f"class FolioPublic({form}[Folio]):\n    {line}\n",
            f"class FolioPublic({form}[Folio]) takes the name FolioPublic, which "
            "Folio.__ferro_dtos__ already declares: give the class another name",
        ),
    }
    return cases[case]


CASES = [
    "taken-name",
    "no-model",
    "not-a-model",
    "a-pydantic-model",
    "a-type-variable",
    "second-base",
    "subclass",
    "method",
    "attribute",
    "classvar",
    "no-column",
    "misspelled",
]


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("form", list(FORMS))
def test_a_declared_class_is_refused_naming_its_class_line_or_field(form, case):
    source, message = _expected(form, case)

    refusal = _refusal_of(form, source)

    assert refusal == message
    assert "lambda" not in refusal


UNCHANGED = "and list it in a Write DTO to set it on a new row"


@pytest.mark.parametrize(
    ("form", "line", "message"),
    [
        (
            "ModelInput",
            "word_count: int",
            "FolioCard.word_count takes folio.word_count, a generated column the "
            "database computes, which a client cannot set: remove "
            "FolioCard.word_count, and list it in a Read DTO to send it out",
        ),
        (
            "ModelUpdate",
            "word_count: int",
            "FolioCard.word_count takes folio.word_count, a generated column the "
            "database computes, which a client cannot set: remove "
            "FolioCard.word_count, and list it in a Read DTO to send it out",
        ),
        (
            "ModelUpdate",
            "id: int | None",
            "FolioCard.id takes folio.id, Folio's primary key, which an update "
            f"never changes: remove FolioCard.id, {UNCHANGED}",
        ),
        (
            "ModelUpdate",
            "views: int",
            "FolioCard.views takes folio.views, a frozen field, which an update "
            f"never changes: remove FolioCard.views, {UNCHANGED}",
        ),
    ],
    ids=["write-generated", "update-generated", "update-key", "update-frozen"],
)
def test_a_column_the_form_never_takes_is_refused_naming_the_class_field(
    form, line, message
):
    refusal = _refusal_of(form, f"class FolioCard({form}[Folio]):\n    {line}\n")

    assert refusal == message


def test_a_declared_reader_names_the_field_to_add_for_an_order_key():
    class FolioHeading(ModelReader[Folio]):
        id: int
        title: str

    query = (
        FolioHeading.where(lambda folio: folio.id > 0)
        .order_by(lambda folio: folio.body)
        .order_by(lambda folio: folio.id)
    )

    with pytest.raises(ValueError) as refused:
        query.position_of(FolioHeading(id=1, title="t"))

    assert str(refused.value) == (
        "position_of() cannot read order key folio.body from a FolioHeading row: "
        "FolioHeading does not list folio.body. Fix it: declare `body: str` on "
        "FolioHeading, or pass the position tuple to after() or before()"
    )


BASE = (
    "{base} is the base a DTO is declared on, not a DTO: take one from "
    "Model.dtos(), make one with create_dto(name, Model, {declaration}(...)), or "
    "declare one, as class {example}({form}[Article])"
)


@pytest.mark.parametrize(
    ("ask", "message"),
    [
        (
            lambda: ModelReader.dto_kind,
            BASE.format(
                base="ModelReader",
                declaration="Read",
                example="ArticleCard",
                form="ModelReader",
            ),
        ),
        (
            lambda: ModelReader[Folio].dto_name,
            BASE.format(
                base="ModelReader[Folio]",
                declaration="Read",
                example="ArticleCard",
                form="ModelReader",
            ),
        ),
        (
            lambda: TypeAdapter(ModelInput[Folio]),
            BASE.format(
                base="ModelInput",
                declaration="Write",
                example="ArticleDraft",
                form="ModelInput",
            ),
        ),
        (
            lambda: ModelUpdate.dto_kind,
            BASE.format(
                base="ModelUpdate",
                declaration="Update",
                example="ArticleEdit",
                form="ModelUpdate",
            ),
        ),
    ],
    ids=["reader", "parametrized-reader", "input-adapter", "update"],
)
def test_a_form_itself_names_the_dto_to_declare_on_it(ask, message):
    with pytest.raises(AttributeError) as refused:
        ask()

    assert str(refused.value) == message


@pytest.mark.parametrize(
    ("form", "declaration", "line"),
    [
        ("ModelReader", Read(lambda folio: (folio.id,)), "id: int"),
        ("ModelInput", Write(lambda folio: (folio.title,)), "title: str"),
        ("ModelUpdate", Update(lambda folio: (folio.title,)), "title: str"),
    ],
)
def test_a_dto_record_says_whether_a_class_declared_it(form, declaration, line):
    scope: dict[str, Any] = {form: FORMS[form][0], "Folio": Folio}
    exec(f"class FolioNamed({form}[Folio]):\n    {line}\n", scope)
    made = create_dto("FolioNamed", Folio, declaration).__ferro_dto__

    declared = scope["FolioNamed"].__ferro_dto__
    assert (declared.declared, made.declared) == (True, False)
    assert declared != made
    assert declared == dataclasses.replace(made, declared=True)
    assert repr(declared) == repr(made).removesuffix(")") + ", declared=True)"
