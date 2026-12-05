"""Every JSON-stored field shape, in both declaration styles, reads back as built.

One table of shapes times one round trip (connect, save, fetch) on both
databases. The column's type and the adapter a fetch validates through are
both read from the field's stored form (`_stored_form` in
`src/ferro/columns.py`), so a shape added here is held on both at once (I-2).
"""

from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel, BeforeValidator, Json

import ferro
from ferro import Field, Model

pytestmark = pytest.mark.backend_matrix


class MxShade(BaseModel):
    width: int


class MxCat(BaseModel):
    kind: Literal["cat"] = "cat"
    lives: int


class MxDog(BaseModel):
    kind: Literal["dog"] = "dog"
    barks: bool


def same(value):
    return value


SHADE = MxShade(width=3)
CAT, DOG = MxCat(lives=9), MxDog(barks=True)

# name -> (annotation, Field() options, the values to build with)
SHAPES: dict[str, tuple[Any, dict[str, Any], list[Any]]] = {
    "model": (MxShade, {}, [SHADE]),
    "nullable-model": (MxShade | None, {"default": None}, [SHADE, None]),
    "validated": (
        Annotated[
            list[MxShade],
            BeforeValidator(same, json_schema_input_type=str | list[MxShade]),
        ],
        {},
        [[SHADE]],
    ),
    "validated-in-union": (
        Annotated[
            list[MxShade],
            BeforeValidator(same, json_schema_input_type=str | list[MxShade]),
        ]
        | None,
        {"default": None},
        [[SHADE], None],
    ),
    "json": (Json[list[MxShade]], {}, ['[{"width": 3}]']),
    "nullable-json": (
        Json[list[MxShade]] | None,
        {"default": None},
        ['[{"width": 3}]', None],
    ),
    "list": (list[MxShade], {}, [[SHADE], []]),
    "nullable-list": (list[MxShade] | None, {"default": None}, [[SHADE], None]),
    "dict": (dict[str, MxShade], {}, [{"a": SHADE}]),
    "union": (MxCat | MxDog, {}, [CAT, DOG]),
    "union-reversed": (MxDog | MxCat, {}, [CAT, DOG]),
    "nullable-union": (MxCat | MxDog | None, {"default": None}, [CAT, DOG, None]),
    "discriminated": (MxCat | MxDog, {"discriminator": "kind"}, [CAT, DOG]),
    "nullable-discriminated": (
        MxCat | MxDog | None,
        {"default": None, "discriminator": "kind"},
        [DOG, None],
    ),
    "list-of-union": (list[MxCat | MxDog], {}, [[CAT, DOG]]),
    "scalar-or-model": (int | MxShade, {}, [7, SHADE]),
    "model-or-scalar": (MxShade | int, {}, [7, SHADE]),
    "nullable-scalar-or-model": (
        int | MxShade | None,
        {"default": None},
        [7, SHADE, None],
    ),
}


def declare(index: int, style: str, annotation: Any, options: dict[str, Any]):
    name = f"Mx{index}{style.title()}"
    if style == "assignment":
        annotations = {"id": int | None, "value": annotation}
        values = {
            "id": Field(default=None, primary_key=True),
            "value": Field(**options),
        }
    else:
        options = dict(options)
        default = options.pop("default", ...)
        annotations = {
            "id": Annotated[int | None, Field(primary_key=True)],
            "value": Annotated[annotation, Field(**options)],
        }
        values = {"id": None} | ({} if default is ... else {"value": default})
    namespace = {"__module__": __name__, "__annotations__": annotations, **values}
    return type(Model)(name, (Model,), namespace)


MODELS = {
    (shape, style): declare(index, style, annotation, options)
    for index, (shape, (annotation, options, _)) in enumerate(SHAPES.items())
    for style in ("assignment", "annotated")
}

CASES = [
    pytest.param(MODELS[shape, style], value, id=f"{shape}-{style}-{position}")
    for shape, (_, _, values) in SHAPES.items()
    for style in ("assignment", "annotated")
    for position, value in enumerate(values)
]


@pytest.mark.parametrize(("model", "value"), CASES)
def test_the_column_is_json(model, value):
    assert model.__ferro_columns__["value"].logical_type == "json"


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "value"), CASES)
async def test_a_json_stored_field_reads_back_as_built(db_url, model, value):
    await ferro.connect(db_url, auto_migrate=True)
    built = model(value=value)
    async with ferro.engines.session():
        await built.save()
    async with ferro.engines.session():
        fetched = await model.get(built.id)
    assert fetched.value == built.value
    assert type(fetched.value) is type(built.value)
    assert fetched == built
