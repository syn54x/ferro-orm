"""How `Model.patch` and `Model.from_dto` validate a row: field rules on what they write, model rules on the whole row.

```python {test=compile reason="a fetched row of a model the reference prelude does not declare"}
post = await Post.get(1)        # its title was saved before max_length=5
post.patch({"views": 1})        # the stored title is kept, not checked
post.patch({"title": "Longer"}) # ValidationError: the sent title is checked
```

The row is validated through a validator built once per model from the
model's own schema, in two places:

- each field's schema is wrapped by `_patch_field`, so a column the patch
  does not write keeps its stored value, unchecked, and a row saved before
  a rule was tightened can still be patched; a written column is validated
  as the model validates it, its type and constraints included;
- each `@field_validator` a write or update DTO runs (see
  `ferro.dto.carried_validators`) is wrapped by `_carried_step`, which
  skips it for a value that came on a generated DTO of the model, since the
  DTO already ran it and running it twice would change a transformed value
  twice.

Model validators run as the model runs them, on the whole row.
"""

from __future__ import annotations

import copy
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import ValidationInfo
from pydantic_core import SchemaValidator, core_schema

from .dto import carried_validators

if TYPE_CHECKING:
    from .models import Model

_PLAN = "ferro_patch_plan"
"""The validation context key that holds a patch's `PatchPlan`."""


@dataclass(frozen=True)
class PatchPlan:
    """Which columns a validation writes, and which of them a DTO already validated."""

    written: frozenset[str]
    """The columns written; any other keeps its value unchecked."""
    from_dto: frozenset[str] = frozenset()
    """The written columns whose value a generated DTO of the model carried."""


def validate_patch[M: Model](
    model_cls: type[M], row: dict[str, Any], plan: PatchPlan
) -> M:
    """Validate `row` as `model_cls` under `plan`, and return the new instance.

    Raises:
        ValidationError: A written column breaks its field's rules, or the
            row breaks a model validator.
    """
    validated = model_cls.__new__(model_cls)
    _validator(model_cls).validate_python(
        row, self_instance=validated, context={_PLAN: plan}
    )
    return validated


_VALIDATORS: weakref.WeakKeyDictionary[type, tuple[object, SchemaValidator]] = (
    weakref.WeakKeyDictionary()
)
"""Each model's patch validator, with the model schema it was built from."""


def _validator(model_cls: type[Model]) -> SchemaValidator:
    """The model's patch validator, built again when the model's schema was rebuilt."""
    schema = model_cls.__pydantic_core_schema__
    cached = _VALIDATORS.get(model_cls)
    if cached is not None and cached[0] is schema:
        return cached[1]
    patched = copy.deepcopy(schema)
    model, fields = own_fields(patched, model_cls)
    for name, model_field in fields.items():
        carried = {
            validator.func for validator in carried_validators(model_cls, name).values()
        }
        _skip_carried(model_field["schema"], name, carried)
        # Inside a field's default, which marks the field as one a row may omit.
        holder = model_field
        if holder["schema"]["type"] == "default":
            holder = holder["schema"]
        holder["schema"] = core_schema.with_info_wrap_validator_function(
            partial(_patch_field, name), holder["schema"]
        )
    validator = SchemaValidator(patched, model.get("config"))
    _VALIDATORS[model_cls] = (schema, validator)
    return validator


def own_fields(schema: Any, model_cls: type) -> tuple[Any, dict[str, Any]]:
    """Return a model's own `model` schema and its `model-fields` entries.

    The shape relied on is pydantic-core's: a model's schema is its `model`
    schema, under any `function-*` model validators and inside `definitions`
    or a `definition-ref`, and the `model` schema holds a `model-fields`
    schema keyed by field name. `tests/test_patch.py` pins it.

    Raises:
        LookupError: The schema holds no `model` schema of `model_cls`.
    """
    definitions: dict[str, Any] = {}
    model = None
    node = schema
    while True:
        kind = node.get("type") if isinstance(node, dict) else None
        if kind == "definitions":
            definitions.update({item["ref"]: item for item in node["definitions"]})
            node = node["schema"]
        elif kind == "definition-ref":
            node = definitions[node["schema_ref"]]
        elif kind == "model" and node.get("cls") is model_cls:
            model = node
            node = node["schema"]
        elif kind == "model-fields" and model is not None:
            return model, node["fields"]
        elif kind is not None and kind.startswith("function-") and "schema" in node:
            node = node["schema"]
        else:
            raise LookupError(
                f"the pydantic-core schema of {model_cls.__name__} no longer has "
                f"the shape patch reads (a {kind!r} schema where a model was "
                "expected); patch needs updating for this pydantic version"
            )


def _skip_carried(node: Any, name: str, carried: set[Any]) -> None:
    """Wrap each of `carried`'s validator schemas in `node` with `_carried_step`."""
    if isinstance(node, list):
        for item in node:
            _skip_carried(item, name, carried)
        return
    if not isinstance(node, dict):
        return
    function = node.get("function")
    # A plain validator is the field's whole type check, so it always runs.
    if (
        node.get("type") in ("function-before", "function-after", "function-wrap")
        and isinstance(function, dict)
        and function.get("function") in carried
    ):
        mode = node["type"].removeprefix("function-")
        node["function"] = {
            "type": "with-info",
            "function": partial(_carried_step, mode, function["function"], name),
        }
    for key, value in node.items():
        if key != "function":
            _skip_carried(value, name, carried)


def _carried_step(mode: str, func: Callable[..., Any], name: str, *args: Any) -> Any:
    """Run a carried field validator, or skip it for a value a generated DTO carried.

    A carried validator takes no `info`, so it is called with the value (and
    the handler, in wrap mode) alone.
    """
    if mode == "wrap":
        value, handler, info = args
        if _from_dto(info, name):
            return handler(value)
        return func(value, handler)
    value, info = args
    if _from_dto(info, name):
        return value
    return func(value)


def _from_dto(info: ValidationInfo, name: str) -> bool:
    plan = _plan(info)
    return plan is not None and name in plan.from_dto


def _plan(info: ValidationInfo) -> PatchPlan | None:
    context = info.context
    return context.get(_PLAN) if isinstance(context, Mapping) else None


def _patch_field(
    name: str, value: Any, handler: Callable[[Any], Any], info: ValidationInfo
) -> Any:
    """Validate one column of a row, or keep it unchecked when the row does not write it."""
    plan = _plan(info)
    if plan is not None and name not in plan.written:
        return value
    return handler(value)


def generated_dto_kind(model_cls: type, sent: object) -> str | None:
    """Return `"read"`, `"write"` or `"update"` when `sent` is a DTO sync wrote for `model_cls`.

    The marker is read from the object's exact class, so a subclass of a
    generated DTO, which may retype a field, is not one.
    """
    marker = type(sent).__dict__.get("__ferro_dto__")
    if not (isinstance(marker, tuple) and len(marker) == 2):
        return None
    model, name = marker
    declared = model_cls.__dict__.get("__ferro_dtos__")
    wrapper = declared.get(name) if isinstance(declared, dict) else None
    return getattr(wrapper, "kind", None) if model is model_cls else None
