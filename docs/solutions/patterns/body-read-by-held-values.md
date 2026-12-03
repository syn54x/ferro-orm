---
title: A body is read by the values it holds, walked back to input only for a closed list, and checked by its own class
type: pattern
tags: [python, pydantic, validation, gotcha, invariant]
related_files:
  - src/ferro/_body.py
  - src/ferro/models.py
  - tests/test_body_grid.py
  - tests/test_body_closed_list.py
  - tests/test_body.py
related_issues: [1042, 1034, 1067]
captured: 2026-12-03
---

# A body is read by the values it holds

**Problem:** `from_dto` and `patch` used to read a DTO as its dump. A dump is
the output form, not the value: a nested model's field serializer stored a
masked card number and an `exclude=True` field was lost, with no error, and
each guard added for one dump fault (a nested alias, an excluded field) left
the next.

**Takeaway:** read each field's attribute. Write a held value back to its
input form only where its type holds one of a closed list of Pydantic types
whose held value is not valid input, and before handing the values to the
model, have the body's own class validate them once more: each must come
back as it is held, or the call is refused naming the fix.

## How it works

`ferro._body.held_values` is the one reader:

- Only the fields the body's class declares are read; a key it allows as an
  extra never reaches the row.
- `ENCODED = (Json, EncodedBytes, EncodedStr)` is the closed list. A type
  holding none of them is handed over as held, a nested model as the
  instance it is. Otherwise `_input` walks the type beside the value and
  writes it back (JSON text for `Json[...]`, the encoded text for
  `Base64Bytes` and any `EncoderProtocol` encoder).
- The guard: `cls.model_validate(values)` once, and every sent field must be
  `is` or `==` its held value. A validator in a type that does not return its
  own output unchanged is refused, naming its two fixes: return the output
  unchanged, or move the rule to a `@field_validator` on the model. Never
  name the constructor: `Note(title=body.title)` stores the changed value
  the guard stops.

## Keeping the list honest

`tests/test_body_closed_list.py` classifies every public name of
`pydantic.types` and `pydantic.networks` (the same set on the 2.12.0 floor
and the locked version), and fails when Pydantic adds or removes one. It
proves the samples needing write-back are exactly the list.

## What it does not cover

The stored row: `save()` itself writes a nested model as its dump (#1067).
A row `from_dto` builds equals the constructor's in memory; a fetch that
differs is the core's, pinned as a strict xfail with its issue.

## When to apply

- When a new reader of a Pydantic object is tempted to dump it: read the
  attributes, and decide what needs writing back by type, under a closed list
  with a test that fails when the library moves.
- When a refusal names a fix: run the fix and check it gives the right value.
