---
description: "The problem body a REST router answers with status 422 when the database refuses a value a write sends, or a new row falls outside the rows the resource serves."
---

# Invalid value

The invalid-value problem is the answer a REST router gives when a write passes the model's own validation and the database still refuses one of its values: a check fails, a `NOT NULL` column gets no value, or a value cannot be stored. A create whose new row the resource's own `where` would hide answers it too. Here is the articles route of the [REST router guide](../../guide/rest-router.md#conflicts), which serves published articles only, sent a draft:

```python
--8<-- "docs/examples/rest_router_fastapi.py:outside"
```

It prints:

<!-- prints: rest_router_fastapi.py:outside -->
```text
422 application/problem+json
{
  "type": "https://ferro-orm.x54.sh/reference/problems/invalid-value/",
  "title": "Invalid value",
  "status": 422,
  "detail": "The new Article is outside the rows this resource serves."
}
```

The body is sent as `application/problem+json`, the same on FastAPI and Litestar, and on SQLite and Postgres.

| Member | Value |
| --- | --- |
| `type` | `https://ferro-orm.x54.sh/reference/problems/invalid-value/` |
| `title` | `Invalid value` |
| `status` | `422` |
| `detail` | One of the sentences below, naming the model and the field |
| `field` | The field the refused value belongs to, when the database names exactly one; left out otherwise |

| Refusal | `detail` |
| --- | --- |
| A check on one field (`Field(db_check=True)`) | `The <field> of this <Model> fails a check.` |
| A table check of `__ferro_checks__` | `This <Model> fails a check.` |
| A `NOT NULL` column | `The <field> of this <Model> must not be null.` |
| A value the database cannot store, such as a computed overflow | `A value of this <Model> cannot be stored.` |
| A new row outside the resource's `where` | `The new <Model> is outside the rows this resource serves.` |

## When Ferro answers it

- `POST` on the root of a [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] or a [`LitestarRouter`][ferro.rest.litestar.LitestarRouter], when the database refuses a value of the new row, or the row is outside the resource's `where`.
- [`Resource.create`][ferro.rest.Resource.create] raises it as a [`Problem`][ferro.rest.Problem], so a route you write that calls it answers the same body.
- [`problem_for`][ferro.rest.problem_for] maps a `CheckViolationError`, a `NotNullViolationError` or a `DataError` to it.

A table check names no field, since it may read several. A value the model's own validation refuses never reaches the database: it keeps the framework's own answer, FastAPI's 422 or Litestar's 400. The write is rolled back, so nothing is saved.
