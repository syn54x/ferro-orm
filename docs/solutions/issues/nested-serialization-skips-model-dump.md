---
title: A nested model serializes without calling its model_dump()
type: issue
tags: [python, pydantic, relationships, gotcha]
related_files:
  - src/ferro/_unloaded.py
  - src/ferro/models.py
related_issues: [878, 917, 925]
captured: 2026-11-09
---

# A nested model serializes without calling its model_dump()

An override of `model_dump()` guards only the instance it is called on.

```python
class PlayerOut(BaseModel):
    team: Team

PlayerOut(team=player.team).model_dump()   # never calls Team.model_dump()
TypeAdapter(list[Team]).dump_json([team])  # nor does this, nor a FastAPI response model
```

pydantic-core serializes a nested model, a `TypeAdapter` value and a response
model straight from its `__dict__`, and it skips a field missing from that dict
without raising. So an unloaded instance (ADR-0063), whose `__dict__` holds only
its key, comes out as `{"id": 1}` everywhere but its own `model_dump()` and
`model_dump_json()`.

A guard in every model's core schema was tried (PR #919): a function wrapped
around each model's serializer, refusing an unloaded instance on every path. It
cost about 300 ns per instance on every dump, about twice the cost of dumping a
list of complete instances, and the same function written in C cost almost as
much, since the cost is pydantic-core's function-wrap serializer. It also
replaced a model's own `model_serializer` return schema and raised on a value
that is not a model instance. Issue #925 removed it.

So a refusal in `model_dump()` covers only the instance it is called on, and
Ferro accepts that for the unloaded instance: a nested dump lists its key,
`include()` or `.load()` before the dump gives the row.

## How to recognize

A refusal or redaction that lives in a `model_dump()` override, tested only by
calling `model_dump()` on the instance. Test it nested in a `BaseModel` and
through `TypeAdapter(...).dump_json` too.
