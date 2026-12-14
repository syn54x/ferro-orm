---
description: "The problem body a REST router answers with status 409 when a write repeats a unique value or leaves a foreign key naming a row that does not exist."
---

# Conflict

The conflict problem is the answer a REST router gives when a write conflicts with another row: it repeats a unique value, it names a row that does not exist through a foreign key, or another row's foreign key blocks a delete. Here is the authors route of the [REST router guide](../../guide/rest-router.md#conflicts) sent an email another author already has:

```python
--8<-- "docs/examples/rest_router_fastapi.py:conflict"
```

It prints:

<!-- prints: rest_router_fastapi.py:conflict -->
```text
409 application/problem+json
{
  "type": "https://ferro-orm.x54.sh/reference/problems/conflict/",
  "title": "Conflict",
  "status": 409,
  "detail": "Another Author already has this email.",
  "field": "email"
}
```

The body is sent as `application/problem+json`, the same on FastAPI and Litestar, and on SQLite and Postgres.

| Member | Value |
| --- | --- |
| `type` | `https://ferro-orm.x54.sh/reference/problems/conflict/` |
| `title` | `Conflict` |
| `status` | `409` |
| `detail` | One of the sentences below, naming the model and the field |
| `field` | The field the conflict is about, when there is exactly one; left out otherwise |

| Conflict | `detail` |
| --- | --- |
| A unique value of one field, the primary key included | `Another <Model> already has this <field>.` |
| A unique value across several fields | `Another <Model> already has these values.` |
| A foreign key naming a row that does not exist, or a parent the resource's parent rule hides | `The <field> names a <Target> that does not exist.` |
| A delete another row's foreign key blocks | `This change would leave a reference to a row that does not exist.` |

## When Ferro answers it

- `POST` on the root and `PATCH /{<primary key>}` of a [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] or a [`LitestarRouter`][ferro.rest.litestar.LitestarRouter], when the row repeats a unique value or its foreign key names a row that does not exist. A key with a parent rule is checked through the parent's resource before the save, so a parent that does not exist and one the rule hides answer the same `detail` and `field`, ahead of any unique value or check the same body breaks. A client cannot tell a hidden parent from a missing one.
- `DELETE /{<primary key>}` on either router, when another row's foreign key still names the row and does not let it go.
- [`Resource.create`][ferro.rest.Resource.create], [`Resource.update`][ferro.rest.Resource.update] and [`Resource.delete`][ferro.rest.Resource.delete] raise it as a [`Problem`][ferro.rest.Problem], so a route you write that calls them answers the same body.
- [`problem_for`][ferro.rest.problem_for] maps a `UniqueViolationError` or a `ForeignKeyViolationError` to it. Pass `from_delete=True` for a foreign-key error your own delete raised, as `Resource.delete` does.

`field` is set only when the conflict is about exactly one field of the model written to, and the body never names the constraint, the table or a value. A unique value across several fields, and a blocked delete, name no field: a delete's foreign-key error means another row still points at the deleted one, even when that row is of the same model. The write is rolled back, so nothing is saved.
