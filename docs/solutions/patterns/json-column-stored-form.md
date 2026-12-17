---
title: A JSON column's stored form has one owner
type: pattern
tags: [python, pydantic, schema, invariant]
related_files:
  - src/ferro/_stored_json.py
  - src/ferro/_bind_payload.py
  - src/ferro/columns.py
  - src/ferro/metaclass.py
  - src/ferro/serializers.py
  - src/ferro/validators.py
related_issues: [1064, 1067, 1077]
captured: 2026-12-04
---

## Problem

`save()` wrote a nested model under its field names (`{"max_width": 3}`),
`update()` and a `default_factory` default wrote it under its aliases
(`{"maxWidth": 3}`), and a fetch read aliases only, so a row `save()` wrote
could not be fetched.

## Takeaway

A JSON column stores a nested model under its **field names**, and
`src/ferro/_stored_json.py` is the only module that writes or reads that form.

## Explanation

```python
class Shade(BaseModel):
    max_width: int = Field(alias="maxWidth")

class Lit(Model):
    id: int | None = Field(default=None, primary_key=True)
    shade: Shade

await Lit(shade=Shade(maxWidth=3)).save()   # the row holds {"max_width": 3}
```

An alias is the name Pydantic uses for input and for
`model_dump(by_alias=True)`. The database goes by the field name, as it does
for the model's own columns. The other direction cannot work:
`validation_alias=` and `AliasChoices` have no spelling a dump can write, and
`serialization_alias=` dumps a key validation refuses.

`src/ferro/_stored_json.py` holds the pair:

- `stored_json(value)` is the document a `.merge()` patch in an `update()`
  recipe and a `default_factory` default store.
- `stored_fields(instance, exclude=...)` is the dump `save()`,
  `bulk_create()` and a query `update()` literal bind. An `update()` literal
  is validated by its field first, and `update_stored_payload` dumps the
  validated values over an instance that holds only them, so the literal
  stores what `save()` would.
- `read_stored_json(adapter)` is the hydration converter of a JSON column. It
  validates with `by_alias=True, by_name=True`, so a document under field
  names loads, and so does one stored under aliases before this rule.

Both writers pass the save marker `SAVING` as the dump's context, which
`ferro.serializers` reads to leave a serializer declared `skip_on_save=True`
out of the stored form. A write whose stored form would not read back equal
to the value held is refused by `refuse_changed_stored_form`
(`src/ferro/_bind_payload.py`, AGENTS.md I-19). Equal is as the column's type
reads it (`_same`): a model by its fields and extras, never its private
attributes, and a list given for a `set` or `tuple` column by its items.

`read_stored_json` passes the load marker `LOADING` as the validation's
context, which `ferro.validators` reads to leave a validator declared
`skip_on_load=True` out of a load. The read-back of a write goes through the
same reader, so a fetch and the refusal cannot disagree.

## When to apply

- A new writer of a JSON document (a new write path, a default, a backfill)
  calls `stored_json` or `stored_fields`.
- A new reader calls `read_stored_json`.
- A new write path that sets a JSON column also calls
  `refuse_changed_stored_form` with the value held and the value stored.
- A second `model_dump` or `to_json` of a nested model for storage, or a
  second `validate_python` of a stored document, is the mistake to avoid. The
  `to_json` in `_canonical_wire_value` is the scalar cascade of AGENTS.md I-13
  and is not a document writer.
