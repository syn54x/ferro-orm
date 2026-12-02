---
title: __ferro_columns__ is keyed by column name, which is a field's alias
type: issue
tags: [python, pydantic, schema, gotcha, dto]
related_files:
  - src/ferro/columns.py
  - src/ferro/ir/compiler.py
  - src/ferro/dto.py
related_issues: [1034, 1042]
related_prs: [1055]
captured: 2026-12-02
---

# `__ferro_columns__` is keyed by column name, which is a field's alias

**Problem:** `Model.__ferro_columns__[name]` looked up by a field's name misses
a field declared with an alias, because the column specs are keyed by the
names Pydantic's JSON schema gives the properties.

**Takeaway:** go from a field to its column through
`ferro.columns.column_name(field_name, field_info)` (or
`field_names_by_column(model)` the other way), never by indexing
`__ferro_columns__` with a field name.

```python
class Account(Model):
    id: int | None = Field(default=None, primary_key=True)
    token: SecretStr = Field(alias="tok")

list(Account.__ferro_columns__)   # ['id', 'tok']
Account.__ferro_columns__["token"]  # KeyError
```

`build_column_specs` walks `model_json_schema()["properties"]`, whose keys
are each field's validation alias, else its alias, else its name. Before
#1042 it also read each field's options and annotation by that key, so an
aliased field lost its `Field()` options (`primary_key`, `unique`, the
secret class). It now finds each property's field through
`field_names_by_column`, and the compiler publishes `__ferro_pk__` as the
key's field name. A DTO rule reads a field's column once, through
`ferro.dto._column_facts`. `__ferro_generated__` is keyed by field name.

Aliased columns are not supported end to end yet: `save()` writes a field's
own name while the table's column is the alias, so an aliased model fails
to save, and a generated column with an alias fails at class definition
(`generated.py` reads the specs by field name).

## How to recognize

A per-column rule that holds for `token: SecretStr` but not for
`token: SecretStr = Field(alias="tok")`, or a bare `KeyError` naming a field
from code that indexes `__ferro_columns__`.
