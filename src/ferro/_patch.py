"""How `Model.patch` validates: each sent field once, the model's rules once, no unsent column.

`validate_patch` is the one entry point, and this module is the only one in
Ferro that reads a model's `__pydantic_core_schema__`: `fields_schema` walks
it to the `model-fields` node, for `validate_patch` and for a model input's
JSON schema. From it, it builds two `pydantic_core.SchemaValidator`s per
model, cached until the model's schema is rebuilt:

- the model's `model-fields` node alone, whose `validate_assignment` runs one
  field's type, constraints, type-level validators and `@field_validator`s,
  with `info.data` holding the rest of the row, and no model validator;
- the model's whole schema with that node swapped for a function that assigns
  each sent field through the first, in field order. One `validate_python` on
  it runs the model's `@model_validator`s once, in Pydantic's order (wrap,
  before, the sent fields, after), on the whole resulting row.

A model validator that changes an unsent column changes the row the patch
makes, so that column is part of what the patch changed: a `before` or
`wrap` validator's new value for it is validated as a sent one is, and an
`after` or `wrap` validator's is kept as it set it. A column patch may
never write (the primary key, a generated column, a frozen field) is
refused through `refuse_carried`.

A refusal reports only what the caller sent. An error located at a sent
field keeps its own input; any other, such as a model validator's at the
row, carries the sent mapping as its input, never the merged row, so a
route that returns `error.errors()` sends no column the client did not.

Pydantic does not promise the layout of a core schema. A node this module
does not expect raises `TypeError` naming what it found, and
`tests/test_patch_grid.py` pins the mechanism on the Pydantic floor and the
locked version.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Literal, get_args

from pydantic import ValidationError
from pydantic_core import ErrorType, PydanticCustomError, SchemaValidator, core_schema

if TYPE_CHECKING:
    from .models import Model

_PATCH = "ferro_patch"
"""The validation context key that carries the stored row and the sent names to the swapped node."""

_WRAPPERS = ("function-before", "function-after", "function-wrap", "model")
"""The core schema nodes a model's validators and its `model` node wrap its fields in."""

_OWN = "__ferro_patch_validator__"
"""The class attribute a model keeps its patch validator in, beside the core schema it was built from.

The validator holds the class (its schema names it), so the class owns it:
a cache keyed by the class would keep every patched class alive.
"""

_STANDARD_ERRORS = frozenset(get_args(ErrorType))
"""Pydantic's own error types, which a merged refusal names as they are."""

_ABSENT = object()
"""A column the stored row does not hold, which no value equals."""


def validate_patch(
    model_cls: type[Model],
    stored: Mapping[str, Any],
    sent: Mapping[str, Any],
    *,
    refuse_carried: Callable[[str, Literal["before", "after"]], None],
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the validated value of each column the patch changes, as the model would store it.

    Each sent field is validated once, as an assignment, in the model's
    field order; then the model's `@model_validator`s run once on the row
    the sent fields make with `stored`. An unsent column is validated only
    when a `before` or `wrap` model validator gives it a new value.

    Args:
        model_cls: The model the row belongs to.
        stored: The instance's current value of each column.
        sent: The new value of each sent column, by field name.
        refuse_carried: Called with an unsent column a model validator
            changed, and `"before"` (it changed the input, before the
            fields are validated) or `"after"` (it changed the validated
            row); raises when patch may not write that column.
        extra: The instance's extra fields, on a model that allows them, so
            a model validator sees what the instance holds. Defaults to
            none.

    Returns:
        Each sent field's validated value, and each unsent column's whose
            value a model validator changed, by field name in field order.

    Raises:
        ValidationError: A sent field or a model validator refuses the row;
            every sent field refused is named, with its own error. An
            error at a sent field keeps its own input; any other carries
            `dict(sent)`, so no unsent column leaves in a refusal.
        TypeError: The model's core schema has a layout this module does
            not read, the message naming the node it found; or
            `refuse_carried` refused a column.
    """
    validated = model_cls.__new__(model_cls)
    # A copy, so a validator that changes a stored value in place changes the
    # copy, which the comparison below then sees, and never the instance.
    held = copy.deepcopy(dict(stored))
    try:
        _validator(model_cls).validate_python(
            {**held, **sent},
            self_instance=validated,
            context={
                _PATCH: (
                    held,
                    frozenset(sent),
                    None if extra is None else dict(extra),
                    refuse_carried,
                )
            },
        )
    except ValidationError as refused:
        raise _rebuilt(refused.title, [refused], sent) from None
    changed: dict[str, Any] = {}
    for name in model_cls.model_fields:
        value = validated.__dict__.get(name, _ABSENT)
        if name in sent:
            changed[name] = value
        elif value is not _ABSENT and not _same(value, stored.get(name, _ABSENT)):
            refuse_carried(name, "after")
            changed[name] = value
    return changed


def fields_schema(
    model_cls: type[Model], *, reader: str, fix: str
) -> tuple[Any, list[Any], list[Any]]:
    """Return the model's `model-fields` node, the definitions it may refer to, and the nodes around it.

    The nodes around it, outermost first, are the model's validators and
    its `model` node. A model that refers to itself reaches its fields
    through a reference to its own definition, which is followed.

    Args:
        model_cls: The model whose core schema to read.
        reader: What reads it, as the refusal names it, such as `patch()`.
        fix: What to do instead, as the refusal names it.

    Raises:
        TypeError: The schema has a layout this function does not read;
            the message names the node it found, then `fix`.
    """
    definitions: list[Any] = []
    path: list[Any] = []
    node = model_cls.__pydantic_core_schema__
    if node["type"] == "definitions":
        definitions = list(node["definitions"])
        node = node["schema"]
    if node["type"] == "definition-ref":  # a model that refers to itself
        node = next(d for d in definitions if d.get("ref") == node["schema_ref"])
    while node["type"] in _WRAPPERS:
        path.append(node)
        node = node["schema"]
    if node["type"] != "model-fields" or not any(n["type"] == "model" for n in path):
        raise TypeError(
            f"{reader} cannot read {model_cls.__name__}'s pydantic schema: it "
            "expected the model's validators around a model node around its "
            f"fields, and found {node['type']!r}; {fix}"
        )
    return node, definitions, path


def _same(value: Any, stored: Any) -> bool:
    """Whether a validated value is the stored one; a comparison that cannot answer is a change."""
    if value is stored:
        return True
    try:
        return bool(value == stored)
    except Exception:
        return False


def _validator(model_cls: type[Model]) -> SchemaValidator:
    """The model's patch validator, built again when the model's schema is."""
    schema = model_cls.__pydantic_core_schema__
    # The class's own attribute: a subclass builds its own.
    cached = model_cls.__dict__.get(_OWN)
    if cached is None or cached[0] is not schema:
        cached = (schema, _build(model_cls))
        setattr(model_cls, _OWN, cached)
    return cached[1]


def _build(model_cls: type[Model]) -> SchemaValidator:
    node, definitions, path = fields_schema(
        model_cls,
        reader="patch()",
        fix="patch the row by assigning its fields and saving it",
    )
    config = next(n.get("config") for n in path if n["type"] == "model")
    fields = SchemaValidator(
        core_schema.definitions_schema(node, definitions) if definitions else node,
        config,
    )
    order = list(node["fields"])
    title = model_cls.__name__

    def assign_sent(data: Any, info: core_schema.ValidationInfo) -> Any:
        stored, sent, extra, refuse_carried = info.context[_PATCH]
        if not isinstance(data, dict) or not sent <= data.keys():
            raise ValueError(
                "a before model validator must return the row as a dict holding "
                "every field patch() sends"
            )
        row = dict(stored)
        refusals: list[ValidationError] = []
        for name in order:
            if name not in sent:
                # A before or wrap validator gave an unsent column a new value.
                if name not in data or _same(data[name], stored.get(name, _ABSENT)):
                    continue
                refuse_carried(name, "before")
            try:
                row, _, _ = fields.validate_assignment(
                    row, name, data[name], context=info.context
                )
            except ValidationError as refused:
                refusals.append(refused)
        if refusals:
            raise _rebuilt(title, refusals)
        return row, extra, set(sent)

    inner: Any = core_schema.with_info_plain_validator_function(assign_sent)
    for wrapper in reversed(path):
        inner = {**wrapper, "schema": inner}
        inner.pop("ref", None)
    return SchemaValidator(inner, config)


def _rebuilt(
    title: str,
    refusals: list[ValidationError],
    sent: Mapping[str, Any] | None = None,
) -> ValidationError:
    """One refusal holding every error of `refusals`, each with its type, loc, message and context.

    With `sent`, each error's input is cut to what the caller sent: an
    error located at a sent field keeps its input, part of that field's
    value, and any other (a model validator's, at the row) carries the
    sent mapping in place of the merged row.
    """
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
            loc = error["loc"]
            given = error["input"]
            if sent is not None and not (loc and loc[0] in sent):
                given = dict(sent)
            line = {"type": kind, "loc": loc, "input": given}
            if context is not None:
                line["ctx"] = context
            line_errors.append(line)
    return ValidationError.from_exception_data(title, line_errors)
