---
title: patch validates by assignment through two validators built from the model's core schema
type: pattern
tags: [python, pydantic, validation, gotcha, invariant]
related_files:
  - src/ferro/_patch.py
  - src/ferro/models.py
  - tests/test_patch_grid.py
  - tests/test_patch.py
related_issues: [1097, 1072, 1074, 1037, 1034]
captured: 2026-12-07
---

# patch validates by assignment through two validators built from the model's core schema

**Problem:** Pydantic has no public call that validates several fields of an
existing instance as assignments and then runs the model validators once.
Validating the whole row re-runs every validator on every stored column, so
a transforming type (`Base64Bytes`, `Json[...]`) decodes a stored value
again and a row saved before a rule was tightened cannot be patched at all.

**Takeaway:** `ferro._patch.validate_patch` is the one place that reads a
model's `__pydantic_core_schema__`. Keep it that way, and let
`tests/test_patch_grid.py` tell you when a Pydantic release moves the layout.

## How it works

From the model's core schema, `_build` takes the `model-fields` node and
makes two `SchemaValidator`s:

- the node alone: `validate_assignment(row, name, value)` runs one field's
  type, constraints, type-level validators and `@field_validator`s, with
  `info.data` holding the rest of the row, and no model validator;
- the whole schema with that node swapped for a plain function that assigns
  each sent field through the first, in field order. One `validate_python`
  on it runs the model validators once, in Pydantic's order.

The swapped function reads the stored row, the sent names and the
instance's extras from the validation context key `ferro_patch`. Each class
keeps its validator in its own `__ferro_patch_validator__`: the validator
holds the class (its schema names it), so a cache keyed by the class would
keep every patched class alive.

## patch takes a mapping and nothing else

`row.patch({"ends": 20})` takes the fields to change as a mapping, such as
the JSON object a client sent. A Pydantic object is refused with
`TypeError`, naming the fix (pass its fields as a dict), and so is anything
else that is not a mapping. Ferro never reads a validated object back as
input: Epic #1034 did, and each review round found another value a first
class had processed that was no longer valid input for the model (JSON
text held as a list, base64 text held as bytes, a masking serializer). With
a mapping, the model is the only validator.

## A refusal reports only what was sent

```python
row = await Item.get(1)          # title "hello", starts 1, is_admin True
row.patch({"ends": -1})          # a @model_validator: ends must not be before starts
# error.errors()[0]["input"] == {"ends": -1}, never the stored row
```

A model validator runs over the merged row, so Pydantic gives its error the
whole row as `input`. A route that returns `error.errors()` to the client
would then send every column, including ones no DTO lists, such as
`is_admin` (#1072). `validate_patch` rebuilds the refusal through
`_rebuilt`: an error whose `loc` starts at a sent field keeps its own input,
which is part of the value the caller sent, and any other error carries
`dict(sent)`. The same function merges several refused sent fields into one
`ValidationError`. Each error keeps its `type`, `loc`, `msg` and `ctx`; a
custom error type is rebuilt as a `PydanticCustomError` whose template is
the rendered message, so it reads as it did.

## What it costs

- The layout of a core schema is not a promised interface. A node `_build`
  does not expect (a custom `__get_pydantic_core_schema__` that wraps the
  model in a `chain`, say) raises `TypeError` naming the node. The grid runs
  on the Pydantic floor and the locked version in CI.
- A `mode="wrap"` model validator gets a dict, where Pydantic's own
  assignment passes the old instance; a `mode="before"` one's edits to an
  unsent column are dropped.
- A `@field_validator` on an unsent column does not run, the same gap as
  Pydantic's validated assignment: a rule over two columns is a
  `@model_validator`.

## When to apply

- Before reading `__pydantic_core_schema__` anywhere else: add the need to
  `ferro._patch` instead, so one module and one grid carry the risk.
- When a Pydantic upgrade breaks `tests/test_patch_grid.py`: read the new
  layout around the `model-fields` node and extend `_WRAPPERS` or `_build`;
  never fall back to whole-row validation in silence.
- When a new path rebuilds a `ValidationError` from patch: send it through
  `_rebuilt` with the sent mapping, so no stored column leaves in an error.
