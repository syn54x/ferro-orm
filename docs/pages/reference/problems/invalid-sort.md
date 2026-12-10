---
description: "The problem body a REST router answers with status 422 when a list request's sort= names a column the list does not sort by."
---

# Invalid sort

The invalid-sort problem is the answer a REST router's list gives when `sort=` names a column the list does not sort by. Here is the list route of the [REST router guide](../../guide/rest-router.md), which sorts by `title` and the key, asked to sort by `body`:

```python
--8<-- "docs/examples/rest_router_fastapi.py:invalid-sort"
```

It prints:

<!-- prints: rest_router_fastapi.py:invalid-sort -->
```text
422 application/problem+json
{
  "type": "https://ferro-orm.x54.sh/reference/problems/invalid-sort/",
  "title": "Invalid sort",
  "status": 422,
  "detail": "The sort= column body is not one this list sorts by; it sorts by title and id."
}
```

The body is sent as `application/problem+json`, the same on FastAPI and Litestar. Its `detail` names what was sent and every column the list sorts by.

| Member | Value |
| --- | --- |
| `type` | `https://ferro-orm.x54.sh/reference/problems/invalid-sort/` |
| `title` | `Invalid sort` |
| `status` | `422` |
| `detail` | What `sort=` held that the list refuses, and the columns it sorts by. |

## When Ferro answers it

- `GET` on the root of a [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] or a [`LitestarRouter`][ferro.rest.litestar.LitestarRouter], when `sort=` names a column that is neither in the resource's `sorts=` nor its primary key, names a column twice, or holds an empty column, as `sort=` or `sort=title,`.
- [`Resource.page`][ferro.rest.Resource.page] raises it as a [`Problem`][ferro.rest.Problem] for the same `sort` text, before any statement is sent, so a route you write that calls it answers the same body.

Send `sort=` as comma-separated column names the list sorts by, each once, with a leading `-` for descending. The guide's [sorting and filtering](../../guide/rest-router.md#sorting-and-filtering) section shows how a resource lists them.
