"""A model input's JSON schema as OpenAPI components, for every framework piece.

The body is the component named after its DTO, and each definition nested in
it is `<Name>-In`, titled `<Name>-In`, so a response's definition of the same
class never shares its name or title. This module imports no web framework,
and it holds the one wording of a schema-name clash.
"""

from collections.abc import Iterable
from typing import Any

from pydantic import TypeAdapter

from ferro.model_input import _ModelBody

_PREFIX = "#/components/schemas/"


def _relinked(node: Any, refs: dict[str, str]) -> Any:
    """Copy a schema, pointing each `$ref` and discriminator mapping at its component."""
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "$ref" and value in refs:
                out[key] = refs[value]
            elif key == "mapping" and isinstance(value, dict):
                out[key] = {tag: refs.get(ref, ref) for tag, ref in value.items()}
            else:
                out[key] = _relinked(value, refs)
        return out
    if isinstance(node, list):
        return [_relinked(value, refs) for value in node]
    return node


def input_components(model_input: type[_ModelBody[Any]]) -> dict[str, dict[str, Any]]:
    """Return the OpenAPI components that document one model input's body.

    Args:
        model_input: A model input class, the write or the update form.

    Returns:
        The body under the class's `dto_name`, then each definition nested in
            it under `<Name>-In`, titled `<Name>-In`, with every reference on
            those components and no `$defs` left.
    """
    schema = dict(TypeAdapter(model_input).json_schema())
    defs = schema.pop("$defs", {})
    refs = {f"#/$defs/{name}": f"{_PREFIX}{name}-In" for name in defs}
    components = {model_input.dto_name: _relinked(schema, refs)}
    for name, nested in defs.items():
        components[f"{name}-In"] = {**_relinked(nested, refs), "title": f"{name}-In"}
    return components


def owner_of_body(model_input: type[_ModelBody[Any]]) -> str:
    """Name a model input's body as a clash message names it."""
    return f"the body of the DTO {model_input.dto_name} on {model_input.dto_model.__name__}"


def owner_of_nested(class_name: str, within: str) -> str:
    """Name a class nested in another owner as a clash message names it."""
    return f"the class {class_name} nested in {within}"


def owner_of_class(cls: type) -> str:
    """Name an application's class by module and qualified name."""
    return f"the class {cls.__module__}.{cls.__qualname__}"


def clash_message(name: str, first: str, second: str) -> str:
    """Word the refusal of two different schemas under one OpenAPI name."""
    return (
        f"The OpenAPI schema name {name!r} belongs to two different schemas: {first}, "
        f"and {second}. Rename one of them: a DTO in its model's __ferro_dtos__, "
        "a class where it is defined."
    )


class SchemaNameClash(Exception):
    """Two different schemas under one OpenAPI component name.

    Attributes:
        name: The component name both schemas claim.
        first: The owner that claimed it first.
        second: The owner whose schema differs.
    """

    def __init__(self, name: str, first: str, second: str) -> None:
        super().__init__(clash_message(name, first, second))
        self.name = name
        self.first = first
        self.second = second


def collect_input_components(
    model_inputs: Iterable[type[_ModelBody[Any]]],
) -> dict[str, dict[str, Any]]:
    """Merge the components of several model inputs' bodies.

    Args:
        model_inputs: Model input classes; one given twice is documented once.

    Returns:
        Every body's components, each name once.

    Raises:
        SchemaNameClash: Two different schemas fall under one name.
    """
    merged: dict[str, dict[str, Any]] = {}
    owners: dict[str, str] = {}
    for model_input in model_inputs:
        body = owner_of_body(model_input)
        for name, schema in input_components(model_input).items():
            # A DTO's name is an identifier, so only a nested name holds "-In".
            owner = (
                body
                if name == model_input.dto_name
                else owner_of_nested(name.removesuffix("-In"), body)
            )
            if name in merged and merged[name] != schema:
                raise SchemaNameClash(name, owners[name], owner)
            merged.setdefault(name, schema)
            owners.setdefault(name, owner)
    return merged
