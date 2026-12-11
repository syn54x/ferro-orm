---
description: "The problem body a REST router answers with status 422 when a list request sends a query parameter the list does not read."
---

# Unknown query parameter

The unknown-query-parameter problem is the answer a REST router's list gives when the request sends a query parameter the list does not read. FastAPI and Litestar ignore such a parameter, so a misspelt filter would otherwise answer the whole list unfiltered. Here is the list route of the [REST router guide](../../guide/rest-router.md) sent `auther_id` for `author_id`:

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
  "detail": "The query parameter auther_id is not one this list reads; it reads is_draft, author_id, sort, limit and after. If a check of this route reads it, declare it as a query parameter of a dependency the router's context= function takes: a list leaves the query parameters its dependencies declare to them."
}
```

The body is sent as `application/problem+json`, the same on FastAPI and Litestar. Its `detail` names the parameter sent and every parameter the list reads: the resource's filter columns, then `sort`, `limit` and `after`. A router's list then names the fix for a parameter a check reads from the query string itself, which the list cannot see: declare it as a query parameter of a dependency the router's `context=` function takes.

| Member | Value |
| --- | --- |
| `type` | `https://ferro-orm.x54.sh/reference/problems/unknown-query-parameter/` |
| `title` | `Unknown query parameter` |
| `status` | `422` |
| `detail` | The parameter the list does not read, the parameters it reads, and on a router's list the fix for a parameter a check reads undeclared. |

## When Ferro answers it

- `GET` on the root of a [`FastAPIRouter`][ferro.rest.fastapi.FastAPIRouter] or a [`LitestarRouter`][ferro.rest.litestar.LitestarRouter], when the request sends a query parameter other than the resource's filter columns, `sort`, `limit` and `after`, and other than one the route's dependencies read: on FastAPI those given to the app, to `include_router` or to the router, a query-string security scheme such as `APIKeyQuery`, and the `context=` function; on Litestar those the `context=` function takes, at any layer. A check that reads the query string itself, such as a Litestar guard, declares nothing, so its reads are not among them: declare the value as a query parameter of a dependency the router's `context=` function takes. A FastAPI dependency that takes its values as a query parameter model, `params: Annotated[KeyParams, Query()]`, is not counted yet either, so the list answers its fields with this problem: declare each of those fields as a plain `Query()` parameter of the dependency instead. The fix is tracked in [ferro-orm issue 1181](https://github.com/syn54x/ferro-orm/issues/1181).
- [`Resource.page`][ferro.rest.Resource.page] raises it as a [`Problem`][ferro.rest.Problem] for a `filters` name the resource's `filters=` does not list, before any statement is sent, so a route you write that calls it answers the same body without the router's last sentence: `page` sees only the filters its caller passes, so it names no dependency fix.

Send only the parameters the `detail` lists. To filter on another column, add it to the resource's `filters=`, as the guide's [sorting and filtering](../../guide/rest-router.md#sorting-and-filtering) section shows.
