---
title: The fetch hot path writes slots generically and checks its column plan per row
type: pattern
tags: [rust, ffi, pyo3, pydantic, performance, invariant]
related_files:
  - src/hydration.rs
  - src/state.rs
  - src/codec.rs
  - src/operations.rs
  - tests/test_fetch_hydration_cost.py
related_issues: [1221]
captured: 2026-12-18
---

## Problem

Fetching 10,000 rows spent most of its time building instances, and most of
that in Python frames the hydrator never needed to enter:

```python
async with engines.session():
    orders = await Order.select().order_by(lambda order: order.id).limit(10_000).all()
```

## Takeaway

Write Pydantic's slots and a `UUID`'s attributes with `object.__setattr__`
(`PyObject_GenericSetAttr` from Rust), and resolve each model's columns once
per fetch, while still comparing every row's column names with that plan.

## Writing slots with `PyObject_GenericSetAttr`

`instance.setattr("__pydantic_fields_set__", ...)` from Rust runs the class's
`__setattr__`. On a Ferro model that is three Python frames: the relation
assignment hook, `Model.__setattr__` with its unloaded check, then Pydantic's
handler. Three slots per row made 30,000 of those trips for 10,000 rows.

Pydantic's own `model_construct` writes the same slots with
`object.__setattr__` (`_object_setattr` in `pydantic/main.py`), so nothing in
Pydantic depends on the chain for them, and no Ferro hook watches them: the
relation hook watches relation names, and the unloaded check guards columns
of an instance that is already unloaded. `crate::state::object_setattr` is
the one wrapper; `init_handled_slots` writes `__dict__` (a fresh dict, built
first and assigned once, as pydantic-core does), `__pydantic_fields_set__`,
`__pydantic_extra__` and `__pydantic_private__` with it, and so do the
record path and `refresh_model_instance`.

`uuid.UUID` needs the same move for another reason: its `__setattr__` refuses
every write, and its `__init__` parses hex in pure Python. A UUID now crosses
from the decoder as its 128 bits (`RustValue::Uuid(u128)`) and is built as
pydantic-core builds one: `UUID.__new__(UUID)`, then `int` and
`is_safe = SafeUUID.unknown` written generically. It equals `UUID(text)` in
`==`, `hash`, `str`, `version` and pickling. Stored text Rust cannot read as
a UUID (`RustValue::UuidText`) still goes through `UUID(text)`, so it raises
the same `ValueError` it always did.

## Why the column plan is checked per row

`ColumnPlan` (in `src/hydration.rs`) and `RowDecoder` (in `src/codec.rs`)
work out each column's codec, interned Python name, converter and place in
declaration order from the first row of the statement, then index every
later row by position. That holds because one statement's rows all carry the
same columns in the same order.

The plan still compares each row's column names with its own before writing
anything (`misfit_column`). The cost is a short string compare per column,
where the old path hashed each name several times. What it buys: if some future path
hands the hydrator rows of mixed shapes, positional indexing would write one
column's value under another column's name with no error, a silent I-2
break. Instead the row is refused with a `RuntimeError` naming the model and
the column, and no index can go out of range (I-3). `RowDecoder` makes the
same comparison and, on a mismatch, looks the codec up by name, so no value
is ever decoded with another column's codec.

## When to apply

- Any new place the hydrator writes a `__pydantic_*` slot or `__dict__`:
  use `object_setattr`, never `Bound::setattr`.
- Any new value type whose Python constructor parses text: carry the parsed
  value through `RustValue` and build the object from it in Rust.
- Any new per-row loop over a statement's rows: resolve per-column facts once
  from the first row, and keep the per-row name check.

Pinned by `tests/test_fetch_hydration_cost.py`, which counts slot writes
through the model's `__setattr__`, `UUID.__init__` calls and enum class calls
on a fetch, and reads the identity map's sweeps and entries through
`_core.identity_map_stats`.
