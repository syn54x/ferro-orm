---
description: "The problem body a REST router answers with status 422 when a list request sends a query parameter the list claims but does not read."
---

# Unknown query parameter

The unknown-query-parameter problem is the answer a REST router's list gives when the request sends a query parameter the list claims but does not read. A list reads `filter[<column>]` for each filter, `page[limit]`, `page[after]` and a bare `sort`, and claims every name that holds a bracket. FastAPI and Litestar ignore a parameter a route does not declare, so a misspelt filter would otherwise answer the whole list unfiltered. Here is the list route of the [REST router guide](../../guide/rest-router.md) sent `filter[auther_id]` for `filter[author_id]`:

```python
--8<-- "docs/examples/rest_router_fastapi.py:unknown-query-parameter"
```

It prints:

<!-- prints: rest_router_fastapi.py:unknown-query-parameter -->
```text
422 application/problem+json
{
  "type": "https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/",
  "title": "Unknown query parameter",
  "status": 422,
  "detail": "The query parameter filter[auther_id] is not one this list reads; it reads filter[is_draft], filter[author_id], sort, page[limit] and page[after]. A list claims every query parameter whose name holds a bracket: if the app reads filter[auther_id] itself, rename it without brackets."
}
```

The body is sent as `application/problem+json`, the same on FastAPI and Litestar. Its `detail` names the parameter sent and every parameter the list reads: a `filter[<column>]` for each column of the resource's `filters=`, in that order, then `sort`, `page[limit]` and `page[after]`. Then it names the fix. For a bracketed name, the fix is to rename the app's own parameter without brackets. For a bare filter column, `limit` or `after`, the fix is the spelling the list reads. Here is the same list sent the bare `author_id`:

```python
--8<-- "docs/examples/rest_router_fastapi.py:unknown-bare-name"
```

It prints:

<!-- prints: rest_router_fastapi.py:unknown-bare-name -->
```text
The query parameter author_id is not one this list reads; it reads filter[is_draft], filter[author_id], sort, page[limit] and page[after]. Send it as filter[author_id]; if the app reads author_id itself, rename it, since a list claims its filter columns, limit and after as bare names.
```

| Member | Value |
| --- | --- |
| `type` | `https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/` |
| `title` | `Unknown query parameter` |
| `status` | `422` |
| `detail` | The parameter the list does not read, the parameters it reads, and the fix. |

## When Ferro answers it

- `GET` on the root of a [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] or a [`LitestarRouter`][ferro.rest.litestar.LitestarRouter], on a sub-route's list and on a membership list, before any statement is sent, when the request sends a query parameter whose name holds a bracket and is not one of the list's, such as `filtr[author_id]`, `page[size]`, `filter[title]` for a column `filters=` leaves out, or `ids[]`. It answers the same when the request sends a filter column, `limit` or `after` as a bare name. Every other bare name is the app's, and the list never looks at it.
- [`Resource.page`][ferro.rest.Resource.page] raises it as a [`Problem`][ferro.rest.Problem] for a `filters` name the resource's `filters=` does not list, before any statement is sent, so a route you write that calls it answers this problem too. `page` takes its filters as a Python mapping, so its `detail` names the columns as `filters` keys, then `sort`, `limit` and `after`, its own arguments, and no fix.

Send only the parameters the `detail` lists. To filter on another column, add it to the resource's `filters=`, as the guide's [sorting and filtering](../../guide/rest-router.md#sorting-and-filtering) section shows.
