---
title: Assigning onto a copied FieldInfo loses the default on Pydantic 2.12.0
type: issue
tags: [python, pydantic, gotcha, dto]
related_files:
  - src/ferro/dto.py
related_issues: [1034, 1039, 1042]
related_prs: [1055]
captured: 2026-12-02
---

# Assigning onto a copied FieldInfo loses the default on Pydantic 2.12.0

**Problem:** a field definition built by copying the model's `FieldInfo` and
assigning `default` (or `default_factory`) onto the copy works on recent
Pydantic, but on the 2.12.0 floor the class that uses it is built with the
default gone, so every update DTO field came out required.

**Takeaway:** never assign onto a copied `FieldInfo`. Build a new one through
`Field(**attributes)` inside `Annotated[Any, *metadata, Field(...)]` and
`FieldInfo.from_annotation`, as `ferro.dto._rebuilt` does.

```python
copied = copy(model.model_fields["title"])
copied.default_factory = _unset        # lost on 2.12.0 when the class is built

# what ferro.dto does instead
attributes = {name: getattr(declared, name) for name in _FIELD_ATTRIBUTES}
FieldInfo.from_annotation(Annotated[Any, *metadata, Field(**attributes, default_factory=_unset)])
```

Pydantic merges a field's `FieldInfo` items when the model class is built,
and on 2.12.0 that merge reads the attributes a `FieldInfo` was constructed
with, not ones assigned later. `_FIELD_ATTRIBUTES` lists every `Field()`
argument a `FieldInfo` keeps as an attribute, read from `Field`'s own
signature, so a new Pydantic argument is carried without a code change.

## How to recognize

An update DTO, or any class built from `ferro.dto.column` /
`update_column`, passes the suite on the latest Pydantic but reports a field
as required on the floor job
(`uv run --with pydantic==2.12.0 pytest tests/test_cli_dto_update.py`).
