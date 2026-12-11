---
description: "The problem body a REST router answers with status 404 when no row has the key a request names."
---

# Not found

The not-found problem is the answer a REST router gives when no row has the key a request names. Here is the get route of the [REST router guide](../../guide/rest-router.md) asked for an article that does not exist:

```python
--8<-- "docs/examples/rest_router_fastapi.py:not-found"
```

It prints:

<!-- prints: rest_router_fastapi.py:not-found -->
```text
404 application/problem+json
{
  "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
  "title": "Not found",
  "status": 404,
  "detail": "No Article has the id 99."
}
```

The body is sent as `application/problem+json`, the same on FastAPI and Litestar.

| Member | Value |
| --- | --- |
| `type` | `https://ferro-orm.x54.sh/reference/problems/not-found/` |
| `title` | `Not found` |
| `status` | `404` |
| `detail` | `No <Model> has the <key> <value>.`, naming the model, its primary key and the value the request sent |

## When Ferro answers it

- `GET /{<primary key>}` on a [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] or a [`LitestarRouter`][ferro.rest.litestar.LitestarRouter], when no row has the key.
- [`Resource.get`][ferro.rest.Resource.get] raises it as a [`Problem`][ferro.rest.Problem], so a route you write that calls it answers the same body.
- [`problem_for`][ferro.rest.problem_for] maps a `ModelDoesNotExist` to it.

A key the path cannot parse, such as `/articles/abc` for an integer key, keeps the framework's own answer: 422 on FastAPI and 404 on Litestar.
