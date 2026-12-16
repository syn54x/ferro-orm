---
description: "The problem body a REST router answers with status 422 when a list request's page[after] cursor is not one the list gave out."
---

# Invalid cursor

The invalid-cursor problem is the answer a REST router's list gives when the `page[after]` cursor is not one the list gave out as `next_cursor`. Here is the list route of the [REST router guide](../../guide/rest-router.md) sent a made-up cursor:

```python
--8<-- "docs/examples/rest_router_fastapi.py:invalid-cursor"
```

It prints:

<!-- prints: rest_router_fastapi.py:invalid-cursor -->
```text
422 application/problem+json
{
  "type": "https://ferro-orm.x54.sh/reference/problems/invalid-cursor/",
  "title": "Invalid cursor",
  "status": 422,
  "detail": "The page[after] cursor is not one this list gave out."
}
```

The body is sent as `application/problem+json`, the same on FastAPI and Litestar.

| Member | Value |
| --- | --- |
| `type` | `https://ferro-orm.x54.sh/reference/problems/invalid-cursor/` |
| `title` | `Invalid cursor` |
| `status` | `422` |
| `detail` | `The page[after] cursor is not one this list gave out.` |

## When Ferro answers it

- `GET` on the root of a [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] or a [`LitestarRouter`][ferro.rest.litestar.LitestarRouter], when `page[after]` does not decode as a page cursor, or was made under a different sort than the list's.
- [`Resource.page`][ferro.rest.Resource.page] raises it as a [`Problem`][ferro.rest.Problem] for the same cursors passed as its `after` argument, so a route you write that calls it answers the same body.

Send back the `next_cursor` of the previous page exactly as it came. The [page cursor](../../guide/rest-router.md#the-page-cursor) section of the guide says what a cursor holds.
