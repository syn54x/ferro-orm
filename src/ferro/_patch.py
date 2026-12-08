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

A validator that changes an unsent column changes the row the patch makes,
so that column is part of what the patch changed. Four things can: a model
validator, a validator that receives `info` (a sent field's validator
reaches the unsent stored values through `info.data`), a type whose own
core schema does the same, and an overridden `model_post_init`. A class
whose core schema holds none of them changes only its sent fields, and its
patch copies and compares nothing; `_reaches_unsent` decides that once per
schema. On any other, validation runs over a deep copy of the stored row,
and each unsent column whose result differs from the stored value is kept:
a `before` or `wrap` model validator's new input for it is validated as a
sent value is. A column patch never writes (`never_written`: the primary
key, a generated column, a frozen field) is refused instead.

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
from collections.abc import Mapping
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
"""The class attribute a model keeps its patch validator in, with the schema it was built from and whether it reaches unsent columns.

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
        extra: The instance's extra fields, on a model that allows them, so
            a model validator sees what the instance holds. Defaults to
            none.

    Returns:
        Each sent field's validated value, and each unsent column's that a
            validator changed, by field name in field order.

    Raises:
        ValidationError: A sent field or a model validator refuses the row;
            every sent field refused is named, with its own error. An
            error at a sent field keeps its own input; any other carries
            `dict(sent)`, so no unsent column leaves in a refusal.
        TypeError: The model's core schema has a layout this module does
            not read, the message naming the node it found; or a validator
            changed a column patch never writes, the message naming it.
    """
    validator, reaches_unsent = _validator(model_cls)
    validated = model_cls.__new__(model_cls)
    # A copy, so a validator that changes a stored value in place changes the
    # copy, which the comparisons with `stored` then see, never the instance.
    held = copy.deepcopy(dict(stored)) if reaches_unsent else dict(stored)
    try:
        validator.validate_python(
            {**held, **sent},
            self_instance=validated,
            context={
                _PATCH: (
                    held,
                    stored,
                    frozenset(sent),
                    None if extra is None else dict(extra),
                )
            },
        )
    except ValidationError as refused:
        raise _rebuilt(refused.title, [refused], sent) from None
    changed: dict[str, Any] = {}
    for name in model_cls.model_fields:
        if name in sent:
            changed[name] = validated.__dict__[name]
        elif reaches_unsent:
            value = validated.__dict__.get(name, _ABSENT)
            if value is not _ABSENT and not _same(value, stored.get(name, _ABSENT)):
                _refuse_carried(model_cls, name, "after")
                changed[name] = value
    return changed


def never_written(model_cls: type[Model], name: str) -> str | None:
    """Return why `patch` never writes column `name`, or `None` when it may.

    Args:
        model_cls: The model the column belongs to.
        name: The column's field name.

    Returns:
        The reason, a noun phrase that reads after "it is", such as "the
            primary key, which patch never changes"; `None` for a column
            `patch` may write.
    """
    if name == model_cls.__ferro_pk__:
        return "the primary key, which patch never changes"
    inputs = model_cls.__ferro_generated__.get(name)
    if inputs is not None:
        return (
            f"a generated column the database computes from {', '.join(sorted(inputs))}"
        )
    field = model_cls.model_fields.get(name)
    if field is not None and field.frozen:
        return "a frozen field, which keeps the value the instance was built with"
    return None


def _refuse_carried(
    model_cls: type[Model], name: str, phase: Literal["before", "after"]
) -> None:
    """Refuse an unsent column a validator changed in a patch, when patch never writes it."""
    reason = never_written(model_cls, name)
    if reason is None:
        return
    who, change = changing_validators(model_cls, phase)
    raise TypeError(
        f"patch() cannot keep {model_cls.__name__}.{name}, which {who} changed: it "
        f"is {reason}. {change} to leave {name} as it is."
    )


def changing_validators(
    model_cls: type[Model], phase: Literal["before", "after"]
) -> tuple[str, str]:
    """Name what may have changed a column the caller did not set, as candidates.

    Every candidate is named and none as certain: a single one gets the
    definite wording, several are "one of".

    Args:
        model_cls: The model whose validators to name.
        phase: `"before"` for a change made to the input (a `before` or
            `wrap` model validator, or a validator that receives `info`),
            `"after"` for one made to the built row (an `after` or `wrap`
            model validator, a validator that receives `info`, or
            `model_post_init`).

    Returns:
        Who changed it, such as "the model validator Page._slug", and the
            sentence that starts the fix, such as "Change Page._slug".
    """
    found = [
        (name, model) for name, phases, model in _changers(model_cls) if phase in phases
    ]
    names = [name for name, _ in found]
    kind = "model validator" if all(model for _, model in found) else "validator"
    if len(names) == 1:
        return f"the {kind} {names[0]}", f"Change {names[0]}"
    if names:
        return f"one of the {kind}s {', '.join(names)}", "Change that validator"
    return "a validator", "Change the validator"


_PHASES = {
    "before": ("before",),
    "after": ("after",),
    "wrap": ("before", "after"),
    "plain": ("before",),
}
"""The phases a model validator of each mode can change a column in."""


def _changers(model_cls: type[Model]) -> list[tuple[str, tuple[str, ...], bool]]:
    """Everything the model's validation runs that can change a column it was not sent.

    Each is named by the model's own name for it where it has one, with the
    phases it can change a column in and whether it is a model validator,
    the model's own validators in the order it declares them. A model
    validator can, as can `model_post_init` (the `model` node's
    `post_init`) and any validator that receives `info`, whose `info.data`
    holds the unsent values. A validator without `info` sees only its own
    field's value. Read from the whole core schema, so a validator a type's
    own `__get_pydantic_core_schema__` adds counts too.
    """
    _, _, path = fields_schema(
        model_cls,
        reader="patch()",
        fix="patch the row by assigning its fields and saving it",
    )
    model = model_cls.__name__
    decorators = model_cls.__pydantic_decorators__
    declared = [
        (name, decorator.func)
        for group in (decorators.model_validators, decorators.field_validators)
        for name, decorator in group.items()
    ]
    own = {
        id(getattr(func, "__func__", func)): (index, f"{model}.{name}")
        for index, (name, func) in enumerate(declared)
    }

    def named(function: Any) -> tuple[int, str]:
        raw = getattr(function, "__func__", function)
        return own.get(id(raw), (len(own), getattr(raw, "__qualname__", repr(raw))))

    found: dict[str, tuple[int, tuple[str, ...], bool]] = {}
    for node in path:
        if node["type"] != "model":
            index, name = named(node["function"]["function"])
            mode = node["type"].removeprefix("function-")
            found[name] = (index, _PHASES[mode], True)
        elif node.get("post_init"):
            found[f"{model}.{node['post_init']}"] = (len(own) + 1, ("after",), False)
    pending: list[Any] = [model_cls.__pydantic_core_schema__]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            function = node.get("function")
            if isinstance(function, dict) and function.get("type") == "with-info":
                index, name = named(function["function"])
                found.setdefault(name, (index, ("before", "after"), False))
            pending.extend(node.values())
        elif isinstance(node, (list, tuple)):
            pending.extend(node)
    ordered = sorted(found.items(), key=lambda item: (item[1][0], item[0]))
    return [(name, phases, model) for name, (_, phases, model) in ordered]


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


def _validator(model_cls: type[Model]) -> tuple[SchemaValidator, bool]:
    """The model's patch validator and whether it reaches unsent columns, built again when the model's schema is."""
    schema = model_cls.__pydantic_core_schema__
    # The class's own attribute: a subclass builds its own.
    cached = model_cls.__dict__.get(_OWN)
    if cached is None or cached[0] is not schema:
        cached = (schema, _build(model_cls), _reaches_unsent(model_cls))
        setattr(model_cls, _OWN, cached)
    return cached[1], cached[2]


def _reaches_unsent(model_cls: type[Model]) -> bool:
    """Whether anything the model's validation runs can change a column it was not sent."""
    return bool(_changers(model_cls))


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
        held, stored, sent, extra = info.context[_PATCH]
        if not isinstance(data, dict) or not sent <= data.keys():
            raise ValueError(
                "a before model validator must return the row as a dict holding "
                "every field patch() sends"
            )
        row = dict(held)
        refusals: list[ValidationError] = []
        for name in order:
            if name not in sent:
                # A before or wrap validator gave an unsent column a new value,
                # or changed the held copy of its stored one in place.
                if name not in data or _same(data[name], stored.get(name, _ABSENT)):
                    continue
                _refuse_carried(model_cls, name, "before")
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
