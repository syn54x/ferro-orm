"""How `Model.patch` validates a row: field rules on what it writes, model rules on the whole row.

```python {test=compile reason="a fetched row of a model the reference prelude does not declare"}
post = await Post.get(1)        # its title was saved before max_length=5
post.patch({"views": 1})        # the stored title is kept, not checked
post.patch({"title": "Longer"}) # ValidationError: the sent title is checked
```

A patch validates the stored row with the sent values merged in, through a
validator built once per model from the model's own schema, in which each
field's schema is wrapped by `_patch_field`:

- a column the patch does not write keeps its stored value, unchecked, so a
  row saved before a rule was tightened can still be patched;
- a column sent as a plain value is validated as the model validates it;
- a column sent on a DTO `ferro dto sync` wrote for the model has already
  run the field's rules on the DTO, so only the field validators the DTO
  left to the model (those that take `info`) run again.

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
from pydantic._internal._config import ConfigWrapper
from pydantic_core import SchemaValidator, core_schema

if TYPE_CHECKING:
    from .models import Model

_PLAN = "ferro_patch_plan"
"""The validation context key that holds a patch's `PatchPlan`."""


@dataclass(frozen=True)
class PatchPlan:
    """Which columns a patch writes, and which of them a DTO already validated."""

    written: frozenset[str]
    """The columns the patch writes."""
    from_dto: frozenset[str] = frozenset()
    """The written columns whose value a generated DTO of the model validated."""


def validate_patch(
    model_cls: type[Model], row: dict[str, Any], plan: PatchPlan
) -> Model:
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
    fields = _own_fields(patched, model_cls, {})
    for name, model_field in fields.items():
        # Inside a field's default, which marks the field as one a row may omit.
        holder = model_field
        if holder["schema"]["type"] == "default":
            holder = holder["schema"]
        holder["schema"] = core_schema.with_info_wrap_validator_function(
            partial(_patch_field, model_cls, name), holder["schema"]
        )
    config = ConfigWrapper(model_cls.model_config).core_config(model_cls.__name__)
    validator = SchemaValidator(patched, config)
    _VALIDATORS[model_cls] = (schema, validator)
    return validator


def _own_fields(
    schema: Any, model_cls: type, definitions: dict[str, Any]
) -> dict[str, Any]:
    """The model's own `model-fields` entries, found through its validators and definitions."""
    kind = schema["type"]
    if kind == "definitions":
        definitions = {
            **definitions,
            **{item["ref"]: item for item in schema["definitions"]},
        }
        return _own_fields(schema["schema"], model_cls, definitions)
    if kind == "definition-ref":
        return _own_fields(definitions[schema["schema_ref"]], model_cls, definitions)
    if kind == "model-fields":
        return schema["fields"]
    if kind == "model" and schema["cls"] is not model_cls:
        raise LookupError(f"the schema of {model_cls.__name__} is not its own")
    return _own_fields(schema["schema"], model_cls, definitions)


def _patch_field(
    model_cls: type[Model],
    name: str,
    value: Any,
    handler: Callable[[Any], Any],
    info: ValidationInfo,
) -> Any:
    """Validate one field of a patched row as the patch's plan says."""
    context = info.context
    plan = context.get(_PLAN) if isinstance(context, Mapping) else None
    if plan is None or (name in plan.written and name not in plan.from_dto):
        return handler(value)
    if name not in plan.written:
        return value
    return _left_to_model(model_cls, name, value, info)


def _left_to_model(
    model_cls: type[Model], name: str, value: Any, info: ValidationInfo
) -> Any:
    """Run on a DTO's value the field validators the DTO left to the model, as pydantic chains them.

    Pydantic wraps a field's schema in each validator in declaration order,
    so the last declared is outermost: a before validator declared later
    runs earlier, an after validator declared later runs later.
    """
    from .dto import _validators_left_to_model

    def unchanged(current: Any) -> Any:
        return current

    call: Callable[[Any], Any] = unchanged
    for validator in _validators_left_to_model(model_cls, name).values():
        call = _wrapped(validator.info.mode, validator.func, call, info)
    return call(value)


def _wrapped(
    mode: str,
    func: Callable[..., Any],
    inner: Callable[[Any], Any],
    info: ValidationInfo,
) -> Callable[[Any], Any]:
    if mode == "before":
        return lambda value: inner(func(value, info))
    if mode == "after":
        return lambda value: func(inner(value), info)
    if mode == "wrap":
        return lambda value: func(value, inner, info)
    return lambda value: func(value, info)
