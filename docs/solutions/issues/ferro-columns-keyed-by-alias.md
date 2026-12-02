---
title: __ferro_columns__ is keyed by a field's alias, which hides the field
type: issue
tags: [python, pydantic, schema, gotcha, dto]
related_files:
  - src/ferro/columns.py
  - src/ferro/dto.py
related_issues: [1034, 1042, 1056]
related_prs: [1055]
captured: 2026-12-02
---

# `__ferro_columns__` is keyed by a field's alias, which hides the field

**Problem:** `Model.__ferro_columns__[name]` looked up by a field's name misses
a field declared with an alias, and the spec it holds for that field has
lost the field's `Field()` options.

**Takeaway:** a column is named after its field. Never read a per-field fact
from `__ferro_columns__` by field name; ask `ferro.columns.field_facts(model,
field_name)`, the one derivation the schema compile builds each spec with.

```python
class Account(Model):
    id: int | None = Field(default=None, primary_key=True)
    token: SecretStr = Field(alias="tok")

list(Account.__ferro_columns__)                     # ['id', 'tok']
Account.__ferro_columns__["tok"].secret_class       # None: the secret is lost
```

`build_column_specs` walks `model_json_schema()["properties"]`, read with
Pydantic's default `by_alias=True`, so each key is the field's validation
alias, else its alias. It then reads the field's annotation and options by
that key, finds nothing for an aliased field, and builds a spec without its
secret class, `primary_key`, `unique` or `nullable` option. The table that
`save()` writes names the field, so an aliased model does not save either.
#1056 fixes the key on `main`.

The DTO resolver and the schema compile read one derivation of a column's
key, nullability and secret type: `ferro.columns.field_facts`, by field name.
`build_column_specs` calls it for each column it compiles, and every
per-column DTO rule (secret, key, nullability) reads it through
`ferro.dto._column_facts`, which adds only the generated-column inputs. Asked
by field name, it gives an aliased field its declared options, whatever
`__ferro_columns__` is keyed by.

## How to recognize

A per-column rule that holds for `token: SecretStr` but not for
`token: SecretStr = Field(alias="tok")`, or a bare `KeyError` naming a field
from code that indexes `__ferro_columns__`.
