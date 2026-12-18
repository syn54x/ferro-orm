---
title: AttributeError on __pydantic_extra__ after loading a row (zero-copy hydration)
type: issue
tags: [gotcha, pydantic, bridge, rust, hydration, ffi]
related_files:
  - src/hydration.rs
  - src/ferro/_unloaded.py
  - tests/test_hydration.py
  - tests/test_unloaded_instance.py
related_issues: [1222]
related_prs: [51]
captured: 2026-05-14
---

## Problem

Anything that touches Pydantic’s slot-backed internals on a model instance fails
with `AttributeError: ... has no attribute '__pydantic_extra__'` (or
`__pydantic_private__`) **after** the instance was hydrated by Ferro’s Rust
core (for example `await Model.get(...)`, filtered query results), while the
same code works if the instance was built with `Model(...)`.

Typical stack traces include `dict(instance)` / `BaseModel.__iter__`, or
third-party code that walks return values (for example Prefect’s
`visit_collection`).

## Takeaway

Ferro intentionally bypasses `Model.__init__` for performance (see AGENTS.md
I-2). Pydantic v2 stores several attributes in `__slots__`; **unset** slots do
not behave like missing dict keys — reads raise `AttributeError`. The Rust
hydration paths must assign the same defaults `BaseModel.__init__` would,
including `__pydantic_extra__` (empty dict when `model_config["extra"] ==
"allow"`, otherwise `None`) and `__pydantic_private__`.

`__pydantic_private__` holds `None` only when the class has no private
attribute and does not override `model_post_init` (its
`__pydantic_post_init__` is unset, as on `ferro.Model` itself). Otherwise
three rules hold (#1222):

1. A complete instance a fetch builds runs `model_post_init(None)`, as
   `model_construct` does, which fills each private attribute's default and
   runs the model's own hook. An exception the hook raises fails the fetch.
   A row the session already holds as a complete instance is refreshed in
   place and runs nothing, so its private state is kept.
2. An unloaded instance gets each private attribute's default, through
   Pydantic's `init_private_attributes`, and never runs the model's hook,
   which would read a column the instance does not hold.
3. Filling an unloaded instance in place (an `include()`, `.load()` or a
   later fetch of its row) runs `model_post_init(None)` once. Pydantic fills
   defaults only while the slot is `None`, so the defaults stay and only the
   hook runs. Both fill paths do this: `refresh_model_instance` in
   `src/hydration.rs` (a fetch whose row the session holds) and `fill` in
   `src/ferro/_unloaded.py` (`refresh()` and `.load()`).

`refresh()` reads its row as a projected record (`select()` of every
column), never as a second model instance, so the hook runs only on the
instance the user holds: once on an unloaded one it fills, never on a
complete one, with the identity map on or off. A refresh that fetched a model
instance would run the hook on a copy nobody sees.

## Explanation

The slots are set by `init_handled_slots` in `src/hydration.rs`, which walks
`HANDLED_BASEMODEL_SLOTS`; the post-init hook runs right after it, read once
per fetch from `__pydantic_post_init__`.

## How to recognize

- Failure only on **fetched** / **query-hydrated** instances, not on freshly
  constructed ones.
- Error mentions `__pydantic_extra__` or `__pydantic_private__` inside Pydantic
  or serialization helpers.
- You recently added code that calls `dict(model)`, iterates the model, or runs
  a framework that deep-visits objects.
