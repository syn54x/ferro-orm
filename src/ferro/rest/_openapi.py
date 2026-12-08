"""A DTO class's JSON schema as OpenAPI components, for every framework piece.

A model input's body or a reader's response is the component named after its
DTO. Each definition nested in a body is `<Name>-In` and each one nested in a
response is `<Name>-Out`, titled the same, so a body and a response never
share a nested component. Each component carries its owner, the words a
clash message names it by. This module imports no web framework, and it
holds the one wording of a schema-name clash.
"""

from collections.abc import Iterable
from typing import Any, NamedTuple

from pydantic import TypeAdapter

from ferro.model_input import _ModelBody
from ferro.reader import ModelReader

REF_PREFIX = "#/components/schemas/"
"""What an OpenAPI reference to a component starts with."""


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


class Component(NamedTuple):
    """One OpenAPI component a DTO class is documented by."""

    name: str
    """The component's name in the document."""
    schema: dict[str, Any]
    """Its JSON schema, every reference pointing at a component."""
    owner: str
    """What it documents, as a clash message names it."""


def dto_components(
    dto_class: type[_ModelBody[Any]] | type[ModelReader[Any]],
) -> list[Component]:
    """Return the OpenAPI components that document one DTO class.

    Args:
        dto_class: A model input class, whose body is documented as it is
            validated, or a model reader class, whose response is documented
            as it is serialised.

    Returns:
        The top component under the class's `dto_name`, then each definition
            nested in it under `<Name>-In` for a body or `<Name>-Out` for a
            response, titled the same, with every reference on those
            components and no `$defs` left.
    """
    if issubclass(dto_class, ModelReader):
        mode, side, top = "serialization", "Out", owner_of_response(dto_class)
    else:
        mode, side, top = "validation", "In", owner_of_body(dto_class)
    schema = dict(TypeAdapter(dto_class).json_schema(mode=mode))
    defs = schema.pop("$defs", {})
    refs = {f"#/$defs/{name}": f"{REF_PREFIX}{name}-{side}" for name in defs}
    return [
        Component(dto_class.dto_name, _relinked(schema, refs), top),
        *(
            Component(
                f"{name}-{side}",
                {**_relinked(nested, refs), "title": f"{name}-{side}"},
                owner_of_nested(name, top),
            )
            for name, nested in defs.items()
        ),
    ]


def owner_of_body(model_input: type[_ModelBody[Any]]) -> str:
    """Name a model input's body as a clash message names it."""
    return f"the body of the DTO {model_input.dto_name} on {model_input.dto_model.__name__}"


def owner_of_response(reader: type[ModelReader[Any]]) -> str:
    """Name a reader's response as a clash message names it."""
    return f"the response of the reader {reader.dto_name}"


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
        for name, schema, owner in dto_components(model_input):
            if name in merged and merged[name] != schema:
                raise SchemaNameClash(name, owners[name], owner)
            merged.setdefault(name, schema)
            owners.setdefault(name, owner)
    return merged
