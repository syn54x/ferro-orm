---
title: patch validates by assignment through two validators built from the model's core schema
type: pattern
tags: [python, pydantic, validation, gotcha, invariant]
related_files:
  - src/ferro/_patch.py
  - src/ferro/models.py
  - tests/test_patch_grid.py
  - tests/test_patch.py
related_issues: [1037, 1034]
captured: 2026-12-02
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

A Pydantic object is read by field name, `model_dump(include=<fields set>,
round_trip=True, by_alias=False)`, so a body that dumps by alias still sends
`full_name`. A set field its dump leaves out (`exclude`, `exclude_if` on the
body) and a body with a `@model_serializer` are refused, naming the mapping
to pass instead; neither is ever dropped in silence. Several refused fields are merged into
one `ValidationError`; a custom error keeps its type, message and context.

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
