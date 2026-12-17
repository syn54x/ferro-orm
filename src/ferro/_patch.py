"""How `Model.patch` validates: each sent field once, the model's rules once, no unsent column.

`validate_patch` is the entry point for `patch()`, `validate_update` for a
query's `update()`, and this module is the only one in Ferro that reads a
model's `__pydantic_core_schema__`: `fields_schema` walks it to the
`model-fields` node, for both and for a model input's JSON schema. From it,
it builds two `pydantic_core.SchemaValidator`s per model, cached until the
model's schema is rebuilt:

- the model's `model-fields` node alone, whose `validate_assignment` runs one
  field's type, constraints, type-level validators and `@field_validator`s,
  with `info.data` holding the rest of the row, and no model validator.
  `validate_update` uses it alone, over a row of the update's own values,
  since an update has no stored row;
- the model's whole schema with that node swapped for a function that assigns
  each sent field through the first, in field order. One `validate_python` on
  it runs the model's `@model_validator`s once, in Pydantic's order (wrap,
  before, the sent fields, after), on the whole resulting row.

A validator that changes an unsent column changes the row the patch makes,
so that column is part of what the patch changed. Two questions follow, and
they need opposite errors, so two functions answer them:

- `_copies`, a safety gate, asks whether anything could change an unsent
  column: a model validator, an overridden `model_post_init`, or any function
  that receives `info` anywhere in the compiled schema, its definitions
  included (a sent field's validator reaches the unsent stored values through
  `info.data`). It over-counts. When it answers yes, validation runs over a
  deep copy of the stored row and each unsent column whose result differs
  from the stored value is kept: a `before` or `wrap` model validator's new
  input for it is validated as a sent value is. A column patch never writes
  (`never_written`: the primary key, a generated column, a frozen field) is
  refused instead.
- `blame`, for a refusal's fix, names what could have changed a column, and
  under-counts: only what the user declared (the model's decorators, the
  function behind a Ferro load-skipping wrapper, an overridden
  `model_post_init`, and on a create the column's validated default). Any
  other function it could have been is "a validator in the model's schema",
  never a repr.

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
import functools
from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, NoReturn, get_args

from pydantic import ValidationError
from pydantic_core import ErrorType, PydanticCustomError, SchemaValidator, core_schema

if TYPE_CHECKING:
    from .models import Model

_PATCH = "ferro_patch"
"""The validation context key that carries the stored row and the sent names to the swapped node."""

_READER = "patch()"
_FIX = "patch the row by assigning its fields and saving it"
"""How a refusal of a schema patch cannot read names patch() and its fix."""

_WRAPPERS = ("function-before", "function-after", "function-wrap", "model")
"""The core schema nodes a model's validators and its `model` node wrap its fields in."""

_OWN = "__ferro_patch_validator__"
"""The class attribute a model keeps its validators in, with the schema they were built from, whether the patch validator copies the stored row, and the field order.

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
    _, validator, copies, _ = _validators(model_cls)
    validated = model_cls.__new__(model_cls)
    # A copy, so a validator that changes a stored value in place changes the
    # copy, which the comparisons with `stored` then see, never the instance.
    held = copy.deepcopy(dict(stored)) if copies else dict(stored)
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
        elif copies:
            value = validated.__dict__.get(name, _ABSENT)
            if value is not _ABSENT and not _same(value, stored.get(name, _ABSENT)):
                _refuse_carried(model_cls, name, "after", sent)
                changed[name] = value
    return changed


def validate_update(model_cls: type[Model], sent: Mapping[str, Any]) -> dict[str, Any]:
    """Return each value a query's `update()` sets, validated as an assignment by its field.

    Each sent field is validated once, in the model's field order, as the
    constructor validates it: its type, its constraints, its type-level
    validators and the model's `@field_validator`s for it. A field
    validator's `info.data` holds only the sent fields validated before
    it. An update has no row, so the model's `@model_validator`s and
    `model_post_init` do not run; `patch()` is the update that runs them.

    Args:
        model_cls: The model whose rows the query updates.
        sent: The new value of each column the update sets, by field name.

    Returns:
        Each sent field's validated value, by field name in field order.

    Raises:
        ValidationError: A field refuses its value, a frozen field among
            them (`frozen_field`); every refused field is named, with its
            own error and the value given as its input.
        TypeError: The model's core schema has a layout this module does
            not read, the message naming the node it found.
    """
    fields, _, _, order = _validators(model_cls)
    row: dict[str, Any] = {}
    refusals: list[ValidationError] = []
    for name in order:
        if name not in sent:
            continue
        try:
            row, _, _ = fields.validate_assignment(row, name, sent[name])
        except ValidationError as refused:
            refusals.append(refused)
    if refusals:
        raise _rebuilt(model_cls.__name__, refusals, sent)
    return {name: row[name] for name in order if name in sent}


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
    model_cls: type[Model],
    name: str,
    phase: Literal["before", "after"],
    sent: Iterable[str],
) -> None:
    """Refuse an unsent column a validator changed in a patch, when patch never writes it."""
    reason = never_written(model_cls, name)
    if reason is None:
        return
    who, change = blame(model_cls, phase, name, sent=frozenset(sent))
    raise TypeError(
        f"patch() cannot keep {model_cls.__name__}.{name}, which {who} changed: it "
        f"is {reason}. {change} to leave {name} as it is."
    )


def _refuse_broken_row(model_cls: type[Model], data: Any, sent: list[str]) -> NoReturn:
    """Refuse the row a before model validator handed patch(), naming that validator."""
    if isinstance(data, dict):
        returned = f"a dict without {', '.join(n for n in sent if n not in data)}"
    elif data is None:
        returned = "None"
    else:
        kind = type(data).__name__
        returned = f"{'an' if kind[0] in 'aeiou' else 'a'} {kind}"
    who, change = blame(model_cls, "before")
    raise TypeError(
        f"patch() cannot read the row {who} returned: it is {returned}, and "
        "patch() needs a dict holding every field it sends. "
        f"{change} to return the row it was given as a dict, with every field in it."
    )


class Blame(NamedTuple):
    """What could have changed a value, worded for a refusal."""

    who: str
    """Who changed it, such as "the model validator Page._slug" or "one of: ..."."""
    change: str
    """The sentence that starts the fix, such as "Change Page._slug"."""


_PHASES = {"before": ("before",), "after": ("after",), "wrap": ("before", "after")}
"""The phases a model validator of each mode can change a column in."""

_NESTED = ("model", "dataclass")
"""The core schema nodes of a nested value, whose validators see only that value."""

_REFUSAL_READER = "A model input's refusal"
_REFUSAL_FIX = (
    "declare the request body as a Pydantic class of your own and build the row "
    "from its values with the model's constructor"
)
"""How a refusal of a schema a model input's refusal cannot read names its reader and its fix."""

_DEFAULTS = ("default", "default_factory")


def blame(
    model_cls: type[Model],
    phase: Literal["before", "after", "refused"],
    column: str | None = None,
    *,
    create: bool = False,
    sent: frozenset[str] = frozenset(),
) -> Blame:
    """Name what could have changed a value, none as certain, and only what the user declared.

    The model's decorators, the function behind a Ferro load-skipping
    wrapper, an overridden `model_post_init` and, on a create, the column's
    validated default are named; any other function it could have been is
    "a validator in the model's schema", never a repr.

    Args:
        model_cls: The model whose validation changed it.
        phase: `"before"` for a change patch() found in its input, `"after"`
            for one in the row it built, both to a column it never
            validated; `"refused"` for a value the model refused.
        column: The column's field name; `None` for the row as a whole,
            which only a model validator hands on.
        create: Whether the row is a new one, which fills an unsent column
            with its default. Defaults to an existing row.
        sent: The fields a patch sent, for `"before"` and `"after"`: patch()
            validates only those, so a field validator elsewhere never ran.
            Defaults to none.

    Returns:
        Who changed it, and the sentence that starts the fix.

    Raises:
        TypeError: The model's core schema has a layout this module does
            not read.
    """
    from .validators import wrapped

    model = model_cls.__name__
    reader, fix = (
        (_REFUSAL_READER, _REFUSAL_FIX) if phase == "refused" else (_READER, _FIX)
    )
    node, definitions, path = fields_schema(model_cls, reader=reader, fix=fix)
    when = "before" if phase == "refused" else phase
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
    found: dict[tuple[str, str], int] = {}
    anonymous = False
    if create and phase == "refused" and column is not None:
        default = _validated_default(model_cls, column)
        if default is not None:
            found[(default, f"{model}.{column}")] = -1
    for wrapper in path:
        if wrapper["type"] == "model":
            if when == "after" and wrapper.get("post_init"):
                hook = ("post-init hook", f"{model}.{wrapper['post_init']}")
                found[hook] = len(own)
        elif when in _PHASES[wrapper["type"].removeprefix("function-")]:
            raw = _raw(wrapper["function"]["function"])
            if id(raw) in own:
                index, name = own[id(raw)]
                found[("model validator", name)] = index
            else:
                anonymous = True
    for field, schema in node["fields"].items() if column is not None else ():
        for function, reads_info in _functions(schema, definitions):
            if phase == "refused":
                # Every field of the body was validated, the refused one included.
                if not (reads_info or field == column):
                    continue
            elif not (reads_info and field in sent):
                # patch() validated only the sent fields; one reading `info` reaches the rest.
                continue
            raw = _raw(function)
            user = wrapped(function)
            written = getattr(user.function, "__qualname__", "") if user else ""
            if id(raw) in own:
                index, name = own[id(raw)]
                found[("validator", name)] = index
            elif written and not written.endswith("<lambda>"):
                found[("validator", f"{written} on {model}.{field}")] = len(own) + 1
            elif user is not None or not _pydantics(function):
                anonymous = True
    named = sorted(found, key=lambda entry: (found[entry], entry[1]))
    return _worded(model, named, anonymous)


def _worded(model: str, named: list[tuple[str, str]], anonymous: bool) -> Blame:
    """Word the candidates `blame` found, the declared ones by name."""
    unnamed = f"a validator in {model}'s schema"
    if not named:
        return Blame(unnamed, "Change that validator")
    if len(named) == 1 and not anonymous:
        kind, name = named[0]
        if kind in _DEFAULTS:
            return Blame(f"{name}'s {kind}", f"Change {name}'s {kind}")
        return Blame(f"the {kind} {name}", f"Change {name}")
    kinds = {kind for kind, _ in named}
    if len(kinds) == 1 and not anonymous and not kinds & set(_DEFAULTS):
        names = ", ".join(name for _, name in named)
        return Blame(f"one of the {kinds.pop()}s {names}", "Change that validator")
    phrases = [
        f"the {kind} of {name}" if kind in _DEFAULTS else f"the {kind} {name}"
        for kind, name in named
    ]
    if anonymous:
        phrases.append(unnamed)
    if kinds & set(_DEFAULTS):
        change = "Change that one"
    elif "post-init hook" in kinds:
        change = "Change that validator or hook"
    else:
        change = "Change that validator"
    return Blame(f"one of: {', '.join(phrases)}", change)


def _raw(function: Any) -> Any:
    """The plain function a bound method runs."""
    return getattr(function, "__func__", function)


def _pydantics(function: Any) -> bool:
    """Whether a validator function is Pydantic's or Ferro's own, such as a constraint check."""
    inner = _raw(function.func if isinstance(function, functools.partial) else function)
    module = getattr(inner, "__module__", None) or ""
    return module.startswith(("pydantic", "ferro."))


def _functions(schema: Any, definitions: list[Any]) -> Iterator[tuple[Any, bool]]:
    """Each validator function in a field's schema, and whether it reads `info`.

    A shared definition is followed once; a nested model's validators see
    only the nested value, so none is read. A Ferro load-skipping wrapper
    always takes `info`, so it is read as the user's function it runs.
    """
    from .validators import wrapped

    shared = {d.get("ref"): d for d in definitions}
    followed: set[str] = set()
    pending: list[Any] = [schema]
    while pending:
        item = pending.pop()
        if isinstance(item, (list, tuple)):
            pending.extend(item)
            continue
        if not isinstance(item, dict) or item.get("type") in _NESTED:
            continue
        ref = item.get("schema_ref") if item.get("type") == "definition-ref" else None
        if ref is not None and ref not in followed:
            followed.add(ref)
            pending.append(shared.get(ref))
        function = item.get("function")
        if isinstance(function, dict):
            user = wrapped(function["function"])
            reads_info = (
                user.takes_info
                if user is not None
                else function.get("type") == "with-info"
            )
            yield function["function"], reads_info
        pending.extend(item.values())


def _validated_default(model_cls: type[Model], name: str) -> str | None:
    """The default of field `name` the model validates, `"default"` or `"default_factory"`; `None` when it validates none.

    A default the model does not validate cannot be the value it refused.
    """
    field = model_cls.model_fields.get(name)
    if field is None or field.is_required():
        return None
    validates = field.validate_default
    if validates is None:
        validates = model_cls.model_config.get("validate_default", False)
    if not validates:
        return None
    return "default_factory" if field.default_factory is not None else "default"


def _copies(model_cls: type[Model], path: list[Any]) -> bool:
    """Whether anything the model's validation runs could change a column it was not sent.

    A safety gate, so it over-counts: any model validator, an overridden
    `model_post_init`, or any function anywhere in the compiled schema,
    definitions included, that receives `info`.
    """
    if any(wrapper["type"] != "model" or wrapper.get("post_init") for wrapper in path):
        return True
    pending: list[Any] = [model_cls.__pydantic_core_schema__]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            function = item.get("function")
            if isinstance(function, dict) and function.get("type") == "with-info":
                return True
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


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


def _validators(
    model_cls: type[Model],
) -> tuple[SchemaValidator, SchemaValidator, bool, list[str]]:
    """The model's fields validator, its patch validator, whether that copies the stored row, and the field order.

    Built again when the model's schema is.
    """
    schema = model_cls.__pydantic_core_schema__
    # The class's own attribute: a subclass builds its own.
    cached = model_cls.__dict__.get(_OWN)
    if cached is None or cached[0] is not schema:
        node, definitions, path = fields_schema(model_cls, reader=_READER, fix=_FIX)
        config = next(n.get("config") for n in path if n["type"] == "model")
        fields = SchemaValidator(
            core_schema.definitions_schema(node, definitions) if definitions else node,
            config,
        )
        order = list(node["fields"])
        cached = (
            schema,
            fields,
            _build(model_cls, fields, order, path),
            _copies(model_cls, path),
            order,
        )
        setattr(model_cls, _OWN, cached)
    return cached[1], cached[2], cached[3], cached[4]


def _build(
    model_cls: type[Model],
    fields: SchemaValidator,
    order: list[str],
    path: list[Any],
) -> SchemaValidator:
    config = next(n.get("config") for n in path if n["type"] == "model")
    title = model_cls.__name__

    def assign_sent(data: Any, info: core_schema.ValidationInfo) -> Any:
        held, stored, sent, extra = info.context[_PATCH]
        if not isinstance(data, dict) or not sent <= data.keys():
            # The developer's validator broke patch()'s row: never the client's.
            _refuse_broken_row(
                model_cls, data, [name for name in order if name in sent]
            )
        row = dict(held)
        refusals: list[ValidationError] = []
        for name in order:
            if name not in sent:
                # A before or wrap validator gave an unsent column a new value,
                # or changed the held copy of its stored one in place.
                if name not in data or _same(data[name], stored.get(name, _ABSENT)):
                    continue
                _refuse_carried(model_cls, name, "before", sent)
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
