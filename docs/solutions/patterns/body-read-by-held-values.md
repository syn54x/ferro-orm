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

- A set field the body's DTO does not list is refused, naming the fields it
  lists: a key the class took as an extra, or a field a subclass of a
  generated DTO adds (the DTO is the class in the MRO that defines
  `__ferro_dto__` itself, found with no resolve).
- A nested model or dataclass instance the model refuses as one of
  another class is refused as the reader's own `TypeError`, naming the
  field, where in it, the column's own class or a mapping as the fix. The
  reader does not predict which classes a type takes (a mapping, a
  `from_attributes` model, a before-validator, a nested field's own class
  all take more than the type names). It hands the value over, and when
  every entry of `patch`'s `ValidationError` is of type `model_type` or
  `dataclass_type` with the very object the body held as its `input`,
  `refuse_foreign_instance` turns it into the refusal; otherwise the
  model's error stands, whole. One entry alone proves nothing: a union
  reports it for each member the instance is not, also when another member
  is its class and refused it for another reason, which leaves an entry of
  another type. So a foreign instance that arrives beside another error
  shows the model's error first, and the refusal once that error is gone.
  A foreign nested instance in a union that also has a non-class member
  (`Shade | int`, `Shade | list[int]`) gets the model's own
  `ValidationError`, because Pydantic reports that member's entry too and
  the reader translates only when every entry is a foreign-instance entry. `from_dto` needs no such step: a generated write
  DTO checks each field with the column's own type, so the guard refuses a
  foreign instance first.
- **Gotcha: a prediction from the type misses.** Walking the column's type
  for the classes it takes refused a mapping holding the column class's own
  field class, a model under an `Any` field and a `list[dict]`, and missed
  a `deque`. Pydantic's error entries (the same on 2.12.0 and 2.12.5) give
  the exact answer at the exact location, in every container and union.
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
- **One answer to "which types sit inside this type".** `_components` gives
  a type's direct parts: `Annotated`'s base, a generic's arguments, an
  alias's value, the fields of a dataclass, TypedDict, NamedTuple or model,
  and `Any` for a container with no arguments. `_types_within` walks them,
  remembering only classes and aliases, as the objects themselves. The
  encoded-type check and the iterator scan read it, each decided once per
  class. Gotcha: a memo of visited types kept
  by `id()` skips a later type that reuses a freed address (a class's field
  hints are fresh objects), so the answer, and the cache holding it, can be
  wrong. `tests/test_type_shapes.py` runs one list of shapes over every
  walk of a column's type.
- An iterator (`Iterable[int]` holds a `ValidatorIterator`) anywhere in the
  value (a list item, a union member, a nested model's field) is refused
  before the check, since checking it would consume it: declare the column
  as a `list`. The value is scanned only where its type could hold one (an
  `Iterable`, `Any`, a type variable, or a type the walk cannot read),
  decided once per body class. A value `copy.deepcopy` cannot copy is
  refused naming `__deepcopy__`.
- The check takes a plain `True` from `==` as the same value, and walks
  item by item only otherwise, to decide a NaN, a non-bool answer or a
  raising `==`, and to name the reason.
- A refusal names the model, the field and the type, never the value: a
  body can hold a secret or a hash. None is chained to the error it
  replaces, since a `ValidationError`'s text carries the input.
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
| three plain columns, this reader | 4.6 µs | 6.1 µs |
| a nested model and a list, dump reader | 7.5 µs | 9.7 µs |
| a nested model and a list, this reader | 9.5 µs | 11.1 µs |

A large body pays per item for the copy and the second validation. Measured
the same way, best of three, `from_dto` only (the constructor alone takes
7 ms and under 0.1 ms):

| Body | before the scan and `==` were narrowed | now |
| --- | --- | --- |
| a `list[str]` column of 1,000,000 items | 474 ms | 43 ms |
| an `Any` column of 100,000 small dicts | 180 ms | 130 ms |

## When to apply

- When a new reader of a Pydantic object is tempted to dump it: read the
  attributes, and decide what needs writing back by type, under a closed list
  with a test that fails when the library moves.
- When a refusal names a fix: run the fix and check it gives the right value.
