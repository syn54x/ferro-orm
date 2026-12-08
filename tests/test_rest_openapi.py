"""A model input's body as OpenAPI components, read by every framework piece.

```python
input_components(ArticleCreate)
# {"ArticleCreate": {...}, "Card-In": {...}, "Cat-In": {...}, "Dog-In": {...}}
```
"""

import subprocess
import sys
from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel
from pydantic import Field as PydanticField

from ferro import Field, Model, ModelInput
from ferro.rest._openapi import (
    SchemaNameClash,
    clash_message,
    collect_input_components,
    input_components,
    owner_of_body,
    owner_of_class,
)


class Card(BaseModel):
    number: str


class Cat(BaseModel):
    kind: Literal["cat"]
    lives: int


class Dog(BaseModel):
    kind: Literal["dog"]
    good: bool


class OpenApiArticle(Model):
    __ferro_table__ = "rest_openapi_article"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    card: Card
    pet: Annotated[Cat | Dog, PydanticField(discriminator="kind")]


class ArticleCreate(ModelInput[OpenApiArticle]):
    title: str
    card: Card
    pet: Cat | Dog


def _every(node: Any, key: str) -> list[Any]:
    """Every value held under `key` at any depth."""
    if isinstance(node, dict):
        found = [node[key]] if key in node else []
        return found + [v for value in node.values() for v in _every(value, key)]
    if isinstance(node, list):
        return [v for value in node for v in _every(value, key)]
    return []


def test_a_bodys_nested_definitions_are_in_components_on_their_own_names():
    components = input_components(ArticleCreate)
    assert list(components) == ["ArticleCreate", "Card-In", "Cat-In", "Dog-In"]
    for name in ("Card-In", "Cat-In", "Dog-In"):
        assert components[name]["title"] == name
    assert sorted(set(_every(components, "$ref"))) == [
        "#/components/schemas/Card-In",
        "#/components/schemas/Cat-In",
        "#/components/schemas/Dog-In",
    ]
    assert components["ArticleCreate"]["properties"]["pet"]["discriminator"] == {
        "mapping": {
            "cat": "#/components/schemas/Cat-In",
            "dog": "#/components/schemas/Dog-In",
        },
        "propertyName": "kind",
    }
    assert _every(components, "$defs") == []


class _Elsewhere:
    class Card(BaseModel):
        serial: int


class OpenApiShop(Model):
    __ferro_table__ = "rest_openapi_shop"

    id: int | None = Field(default=None, primary_key=True)
    card: _Elsewhere.Card


class ShopCreate(ModelInput[OpenApiShop]):
    card: _Elsewhere.Card


def test_one_dto_given_twice_is_one_set_of_components():
    assert collect_input_components([ArticleCreate, ArticleCreate]) == (
        input_components(ArticleCreate)
    )


def test_two_different_schemas_under_one_name_are_refused_naming_both_owners():
    with pytest.raises(SchemaNameClash) as clash:
        collect_input_components([ArticleCreate, ShopCreate])
    assert str(clash.value) == (
        "The OpenAPI schema name 'Card-In' belongs to two different schemas: the class "
        "Card nested in the body of the DTO ArticleCreate on OpenApiArticle, and the class Card "
        "nested in the body of the DTO ShopCreate on OpenApiShop. Rename one of them: a DTO in "
        "its model's __ferro_dtos__, a class where it is defined."
    )
    assert clash.value.name == "Card-In"


def test_a_clash_with_an_app_class_names_it_by_module_and_qualified_name():
    app_class = type("ArticleCreate", (), {"__module__": "app.schemas"})
    message = clash_message(
        "ArticleCreate", owner_of_body(ArticleCreate), owner_of_class(app_class)
    )
    assert message == (
        "The OpenAPI schema name 'ArticleCreate' belongs to two different schemas: "
        "the body of the DTO ArticleCreate on OpenApiArticle, and the class "
        "app.schemas.ArticleCreate. Rename one of them: a DTO in its model's "
        "__ferro_dtos__, a class where it is defined."
    )


def _python(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )


def test_the_shared_module_imports_no_web_framework():
    blocked = (
        'import sys; sys.modules["fastapi"] = None; sys.modules["litestar"] = None; '
    )
    assert _python(blocked + "import ferro.rest._openapi").returncode == 0
    plain = _python(
        'import sys, ferro; print("fastapi" in sys.modules, "litestar" in sys.modules)'
    )
    assert plain.stdout.split() == ["False", "False"], plain.stderr


def test_the_fastapi_piece_without_fastapi_names_the_extra():
    result = _python(
        'import sys; sys.modules["fastapi"] = None; import ferro; import ferro.rest.fastapi'
    )
    raised = result.stderr.strip().splitlines()[-1]
    assert raised.startswith("ImportError: "), result.stderr
    assert 'pip install "ferro-orm[fastapi]"' in raised
