---
title: A generated DTO takes its runtime type by reference, and a hand walk over annotations works under a closed list
type: pattern
tags: [python, pydantic, validation, convention, gotcha]
related_files:
  - src/ferro/dto.py
  - src/ferro/_dto_source.py
  - tests/test_dto_grid.py
  - tests/test_dto_runtime.py
related_issues: [1042, 1034]
related_prs: [1060]
captured: 2026-12-02
---

# A generated DTO takes its runtime type by reference

**Problem:** a DTO generator that rewrites a column's type into the type a
field checks has to read every annotation shape Pydantic accepts, and each
shape it reads wrong is a field that checks something other than the model.

**Takeaway:** print the type for people and type checkers, take the type the
field checks from the model by reference, and keep any remaining hand walk
under a closed list that refuses what it has not proved.

## What went wrong

The first DTO generator rewrote each column's type: it left validators
behind, took `json_schema_input_type` as the field's type and printed the
result. Review found seven shapes wrong one at a time: an input type under
`| None`, inside a generic `type` alias, on one member of a wider union, on
two members, an alias given itself as its argument (`Id[Id[int | None]]`), a
key through such an alias, and an alias whose parameter has a default. Every
fix was a new branch in the walk, and the next shape was never far away.

## The shape that holds

```python
# articles_dtos.py, written by `ferro dto sync`
class ArticleWrite(BaseModel):
    tags: Tags = column(Article, "tags")
```

- **Printing is split from runtime.** The file prints the column's type as
  the model spells it (`Tags`, imported from the models module), changed only
  at the top: a read key drops `None`, an update field gains `| None`.
- **The runtime type comes by reference.** `column(...)`, `update_column(...)`
  and `read_column(...)` put a `_Runtime` marker in the field's `Annotated`;
  its `__get_pydantic_core_schema__` hands Pydantic the model's own
  annotation. Pydantic builds the schema, so every shape it accepts is right
  by construction, and a change inside an alias needs no new file.
- **Two kinds of validator.** A validator written in a type is part of the
  type and runs on the DTO and again on the model; a `@field_validator` or
  `@model_validator` runs on the model alone. A validator in a type runs on
  the DTO, again as `from_dto` and `patch` check the body reads back, and on
  the model; one that does not return its own output unchanged is refused
  there, naming the fix (`body-read-by-held-values.md`), which the guide
  says.

## The walk that remains

A read DTO still leaves constraints and validators behind, and a write DTO
takes serializers out, so `_Walk` in `src/ferro/dto.py` still reads
annotations. It rebuilds only what `tests/test_dto_grid.py` proves against the
model (place x payload x kind): `Annotated`, unions, `list`, `tuple`, `dict`,
and an alias whose parameters are plain type variables given arguments. Any
item it would have to leave behind elsewhere raises `DtoRefusal` naming the
fix. It has no depth cap: a long chain of aliases is finite and walks to
its end, and an alias whose recursion changes its arguments never reaches
it, because Pydantic cannot define a model over one. A cap would only refuse
a valid chain (a 33-alias one did, through `Model.dtos()`).

## When to apply

- Before writing code that rewrites a Pydantic annotation: ask whether
  Pydantic can do it from a marker in `Annotated` instead.
- When a walk over annotations is unavoidable: list the node kinds it
  rebuilds, prove each in a grid against the model as oracle, and refuse the
  rest. A walk that falls through to "keep it as it is" for an unknown node
  is a silent hole.
- An `Annotated` item that builds its own schema can validate and serialize
  at once (`Base64Bytes`'s encoder). A read side that drops validators must
  keep such an item's serialization: `_SendsAs` does.
