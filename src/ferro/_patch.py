"""How `Model.patch` validates: each sent field once, the model's rules once, no unsent column.

`validate_patch` is the one entry point, and this module is the only one in
Ferro that reads a model's `__pydantic_core_schema__`. From it, it builds two
`pydantic_core.SchemaValidator`s per model, cached until the model's schema
is rebuilt:

- the model's `model-fields` node alone, whose `validate_assignment` runs one
  field's type, constraints, type-level validators and `@field_validator`s,
  with `info.data` holding the rest of the row, and no model validator;
- the model's whole schema with that node swapped for a function that assigns
  each sent field through the first, in field order. One `validate_python` on
  it runs the model's `@model_validator`s once, in Pydantic's order (wrap,
  before, the sent fields, after), on the whole resulting row.

Pydantic does not promise the layout of a core schema. A node this module
does not expect raises `TypeError` naming what it found, and
`tests/test_patch_grid.py` pins the mechanism on the Pydantic floor and the
locked version.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, get_args

from pydantic import ValidationError
from pydantic_core import (
    ErrorType,
    PydanticCustomError,
    SchemaValidator,
    core_schema,
    from_json,
    to_json,
)

if TYPE_CHECKING:
    from .models import Model

_PATCH = "ferro_patch"
"""The validation context key that carries the stored row and the sent names to the swapped node."""

_ROW = "ferro_patch_row"
"""The validation context key that carries the row to a JSON-mode field validator's unsent fields."""

_WRAPPERS = ("function-before", "function-after", "function-wrap", "model")
"""The core schema nodes a model's validators and its `model` node wrap its fields in."""

_OWN = "__ferro_patch_validator__"
"""The class attribute a model keeps its patch validator in, beside the core schema it was built from.

The validator holds the class (its schema names it), so the class owns it:
a cache keyed by the class would keep every patched class alive.
"""

_STANDARD_ERRORS = frozenset(get_args(ErrorType))
"""Pydantic's own error types, which a merged refusal names as they are."""


def validate_patch(
    model_cls: type[Model],
    stored: Mapping[str, Any],
    sent: Mapping[str, Any],
    *,
    extra: Mapping[str, Any] | None = None,
    json_mode: bool = False,
) -> dict[str, Any]:
    """Return the validated value of each sent field, as the model would store it.

    Each sent field is validated once, as an assignment, in the model's
    field order; then the model's `@model_validator`s run once on the row
    the sent fields make with `stored`. No unsent column is validated.

    Args:
        model_cls: The model the row belongs to.
        stored: The instance's current value of each column.
        sent: The new value of each sent column, by field name.
        extra: The instance's extra fields, on a model that allows them, so
            a model validator sees what the instance holds. Defaults to
            none.

    Returns:
        Each sent field's validated value, by field name.

    Raises:
        ValidationError: A sent field or a model validator refuses the row;
            every sent field refused is named, with its own error.
        TypeError: The model's core schema has a layout this module does
            not read; the message names the node it found.
    """
    validated = model_cls.__new__(model_cls)
    try:
        _validator(model_cls).validate_python(
            {**stored, **sent},
            self_instance=validated,
            context={
                _PATCH: (
                    dict(stored),
                    frozenset(sent),
                    None if extra is None else dict(extra),
                    json_mode,
                )
            },
        )
    except ValidationError as refused:
        raise _sent_only(refused, sent) from None
    return {name: validated.__dict__[name] for name in sent}


def _validator(model_cls: type[Model]) -> SchemaValidator:
    """The model's patch validator, built again when the model's schema is."""
    schema = model_cls.__pydantic_core_schema__
    # The class's own attribute: a subclass builds its own.
    cached = model_cls.__dict__.get(_OWN)
    if cached is None or cached[0] is not schema:
        cached = (schema, _build(model_cls, schema))
        setattr(model_cls, _OWN, cached)
    return cached[1]


def _build(model_cls: type[Model], schema: Any) -> SchemaValidator:
    definitions: list[Any] = []
    path: list[Any] = []
    node = schema
    if node["type"] == "definitions":
        definitions = list(node["definitions"])
        node = node["schema"]
    if node["type"] == "definition-ref":  # a model that refers to itself
        node = next(d for d in definitions if d.get("ref") == node["schema_ref"])
    config = None
    while node["type"] in _WRAPPERS:
        if node["type"] == "model":
            config = node.get("config")
        path.append(node)
        node = node["schema"]
    if node["type"] != "model-fields" or not any(n["type"] == "model" for n in path):
        raise TypeError(
            f"patch() cannot read {model_cls.__name__}'s pydantic schema: it "
            "expected the model's validators around a model node around its "
            f"fields, and found {node['type']!r}; patch the row by assigning "
            "its fields and saving it"
        )
    fields = SchemaValidator(
        core_schema.definitions_schema(node, definitions) if definitions else node,
        config,
    )
    order = list(node["fields"])
    title = model_cls.__name__

    def assign_sent(data: Any, info: core_schema.ValidationInfo) -> Any:
        stored, sent, extra, json_mode = info.context[_PATCH]
        if not isinstance(data, dict) or not sent <= data.keys():
            raise ValueError(
                "a before model validator must return the row as a dict holding "
                "every field patch() sends"
            )
        row = dict(stored)
        refusals: list[ValidationError] = []
        for name in order:
            if name not in sent:
                continue
            try:
                if json_mode:
                    row[name] = _json_field(name).validate_json(
                        to_json(
                            {**{n: None for n in order if n != name}, name: data[name]}
                        ),
                        context={**info.context, _ROW: row},
                    )[0][name]
                else:
                    row, _, _ = fields.validate_assignment(
                        row, name, data[name], context=info.context
                    )
            except ValidationError as refused:
                refusals.append(refused)
        if refusals:
            raise _merged(title, refusals)
        return row, extra, set(sent)

    json_fields: dict[str, SchemaValidator] = {}

    def _json_field(name: str) -> SchemaValidator:
        # The model's fields node with `name` last, its alias dropped (the body
        # is keyed by field name), and every other field read from the row
        # unvalidated: one JSON-mode validation runs `name`'s own schema, its
        # validators included, once, with info.data holding the rest of the row.
        if name not in json_fields:
            others = {
                other: {
                    **spec,
                    "schema": core_schema.with_info_plain_validator_function(
                        lambda _value, info, other=other: info.context[_ROW][other]
                    ),
                }
                for other, spec in node["fields"].items()
                if other != name
            }
            own = {
                k: v for k, v in node["fields"][name].items() if k != "validation_alias"
            }
            one = {**node, "fields": {**others, name: own}}
            json_fields[name] = SchemaValidator(
                core_schema.definitions_schema(one, definitions)
                if definitions
                else one,
                config,
            )
        return json_fields[name]

    inner: Any = core_schema.with_info_plain_validator_function(assign_sent)
    for wrapper in reversed(path):
        inner = {**wrapper, "schema": inner}
        inner.pop("ref", None)
    return SchemaValidator(inner, config)


def _merged(title: str, refusals: list[ValidationError]) -> ValidationError:
    """One refusal naming every refused sent field, each error with its type, message and context."""
    if len(refusals) == 1:
        return refusals[0]
    line_errors: list[Any] = []
    for refused in refusals:
        for error in refused.errors(include_url=False):
            kind: Any = error["type"]
            context = error.get("ctx")
            if kind not in _STANDARD_ERRORS:
                # The rendered message stands as the template, so it reads
                # as it did; the context rides along as the error's own.
                kind = PydanticCustomError(kind, error["msg"], context)
                context = None
            line = {"type": kind, "loc": error["loc"], "input": error["input"]}
            if context is not None:
                line["ctx"] = context
            line_errors.append(line)
    return ValidationError.from_exception_data(title, line_errors)


def _sent_only(refused: ValidationError, sent: Mapping[str, Any]) -> ValidationError:
    """The refusal with each error's input cut to what the caller sent.

    An error located at a sent field keeps its input, part of that field's
    value; any other (a model validator's, at the row) gets the sent mapping
    in place of the merged row, so no unsent column leaves in an error.
    """
    line_errors: list[Any] = []
    for error in refused.errors(include_url=False):
        kind: Any = error["type"]
        context = error.get("ctx")
        if kind not in _STANDARD_ERRORS:
            kind = PydanticCustomError(kind, error["msg"], context)
            context = None
        loc = error["loc"]
        given = error["input"] if loc and loc[0] in sent else dict(sent)
        line = {"type": kind, "loc": loc, "input": given}
        if context is not None:
            line["ctx"] = context
        line_errors.append(line)
    return ValidationError.from_exception_data(refused.title, line_errors)


def patch_json(row: Model, raw: bytes) -> frozenset[str]:
    """Prototype: `row.patch` for a JSON body, each sent field validated in JSON mode."""
    return row._apply_patch(from_json(raw), json_mode=True)
