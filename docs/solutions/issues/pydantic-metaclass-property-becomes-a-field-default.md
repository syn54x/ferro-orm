---
title: A property on a Pydantic metaclass becomes a same-named field's default
type: issue
tags: [python, pydantic, gotcha]
related_files:
  - src/ferro/reader.py
related_issues: [1098]
related_prs: []
captured: 2026-12-07
---

# A property on a Pydantic metaclass becomes a same-named field's default

A model reader answers `dto_kind` on the class, and a model may have a column
named `dto_kind`:

```python
class Tag(Model):
    id: int | None = Field(default=None, primary_key=True)
    dto_kind: str

TagRead = create_dto("TagRead", Tag, Read(lambda tag: (tag.id, tag.dto_kind)))
TagRead.dto_kind                                  # "read": the class answers
TagRead.model_json_schema()["required"]           # ["id", "dto_kind"]
```

If the class answered `dto_kind` while Pydantic built it, the column would not
be required: it would default to `"read"`.

**Takeaway:** a metaclass property must raise `AttributeError` until the class
is built, and the builder sets what it reads afterwards.

## Why

While it builds a class, Pydantic reads `getattr(cls, field)` for every
annotated field that has no value in the class body
(`pydantic/_internal/_fields.py`, `collect_model_fields`), and whatever comes
back is the field's default. A data descriptor on the metaclass wins that
lookup. Pydantic's "Field name ... shadows an attribute in parent" warning
reads `hasattr(base, field)` the same way, so a base class that answers the
property warns for every such column.

`_record` in `src/ferro/reader.py` reads `__ferro_dto__` from the class's own
`__dict__`, and `reader_from_dto` sets it with `type.__setattr__` after
`types.new_class` returns. `ModelReader` itself never holds one, so it, its
parametrisation `ModelReader[Tag]` and a class mid-build answer none of the
four, and no warning fires.

A side effect to expect: Pydantic deletes each field's `FieldInfo` from the
class after the build with `delattr(cls, field)`, and a read-only property on
the metaclass makes that `delattr` fail silently. So `TagRead.__dict__` keeps a
`FieldInfo` under `dto_kind`. A row still reads its own value, since the
instance `__dict__` wins over a plain class attribute.

## How to recognize

- A column that shares a name with a metaclass property is optional in the
  JSON schema, or holds the property's value on a row built without it.
- `Field name "dto_kind" in "TagRead" shadows an attribute in parent` appears
  while a class is built.
