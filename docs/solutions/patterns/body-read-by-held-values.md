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
model, have the body's own class validate a copy of them once more: each
must come back equal to the value as it is held, or the call is refused
naming the fix.

## How it works

`ferro._body.held_values` is the one reader:

- Only the fields the body's class declares are read; a key it allows as an
  extra never reaches the row.
- `ENCODED = (Json, EncodedBytes, EncodedStr)` is the closed list. A type
  holding none of them is handed over as held, a nested model as the
  instance it is. Otherwise `_input` walks the type beside the value and
  writes it back (JSON text for `Json[...]`, the encoded text for
  `Base64Bytes` and any `EncoderProtocol` encoder).
- The guard: `cls.model_validate(copies, by_name=True)` once, over a
  `copy.deepcopy` of each value that is not an immutable atom (a number, a
  string, bytes, a date or time, a `UUID`, a `Decimal`, an enum member, a
  path), and every sent field must compare equal to its held value. A
  validator in a type that does not return its own output unchanged is
  refused, naming its two fixes: return the output unchanged, or move the
  rule to a `@field_validator` on the model. Never name the constructor:
  `Note(title=body.title)` stores the changed value the guard stops.
- **Gotcha: identity is no evidence.** `AfterValidator(bump)` where `bump`
  does `counter.n += 1; return counter` hands back the very object it was
  given, changed. Validating the held value would change the caller's body
  and then compare the object with itself, so `is` and `==` both pass and the
  row stores `n` bumped twice. The copy keeps the held value untouched, and
  a refusal leaves the body as it was.
- Identity is evidence exactly when `copy.deepcopy` hands back the value
  itself (a `ZoneInfo`, a function, a class): the type says it cannot
  change, so the validator saw the very object and the same object back is
  the same value. Any value whose copy is a new object is compared by value,
  and one whose class defines no `__eq__` is refused, naming an `__eq__` or a
  subclass of the type that defines one. A type that copies as itself and
  comes back a different object is refused naming the validator fixes.
- **The boundary:** a value whose `__deepcopy__` returns itself is taken at
  its word as unchangeable, so a mutable class that claims so and a
  validator that changes it in place reach the row changed. No other cell
  is silent, for a value whose type tells the truth about equality and
  copying.
- The comparison walks lists, tuples, dicts and models item by item; a
  leaf's `==` must answer `True` or `False`. A float or Decimal NaN is the
  same value as a NaN of its type, at any depth; no other type gets that
  rule, so a mutable value whose `==` never answers True is refused as
  changed. A Decimal signalling NaN raises on `==`; `compare_total` decides
  it.
- A value that contains itself is refused, naming a value without the loop.
- An iterator (`Iterable[int]` holds a `ValidatorIterator`) anywhere in the
  value (a list item, a union member, a nested model's field) is refused
  before the check, since checking it would consume it: declare the column
  as a `list`. A value `copy.deepcopy` cannot copy is refused naming
  `__deepcopy__`.
- A refusal names the model, the field and the type, never the value: a
  body can hold a secret or a hash.
- `from_dto` keys each value as the model's own validation reads it
  (`model_input`), so a column with a `validation_alias` takes its value;
  one read from an `AliasPath` is refused naming a single key or
  `validate_by_name=True`. `patch` assigns by name and needs neither.

## Keeping the list honest

`tests/test_body_closed_list.py` classifies every public name of
`pydantic.types` and `pydantic.networks` (the same set on the 2.12.0 floor
and the locked version), and fails when Pydantic adds or removes one. Each
sample goes through `held_values` on a one-field body: a value that needs
writing back is handed over as an input that reads back as held, and every
other value is handed over as the object the body holds.

## What it does not cover

The stored row: `save()` itself writes a nested model as its dump (#1067).
A row `from_dto` builds equals the constructor's in memory; a fetch that
differs is the core's, pinned as a strict xfail with its issue.

## Cost

Measured on 2026-12-03 (Python 3.14, pydantic 2.12.5), against the dump
reader it replaced. The check validates the sent fields once more and
deep-copies only a value that is not an atom, so a body of plain columns
pays for the extra validation alone, and a nested model pays for its copy:

| Body | `from_dto` | `patch` |
| --- | --- | --- |
| three plain columns, dump reader | 3.2 µs | 4.9 µs |
| three plain columns, this reader | 5.2 µs | 8.4 µs |
| a nested model and a list, dump reader | 7.5 µs | 9.7 µs |
| a nested model and a list, this reader | 15.5 µs | 18.0 µs |

## When to apply

- When a new reader of a Pydantic object is tempted to dump it: read the
  attributes, and decide what needs writing back by type, under a closed list
  with a test that fails when the library moves.
- When a refusal names a fix: run the fix and check it gives the right value.
