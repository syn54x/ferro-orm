---
description: "Serve a model's list and get over FastAPI or Litestar from one Resource, with sorting, filtering, a page cursor and problem bodies for errors."
---

# REST router

A REST router serves one model's list and get routes from a `Resource`, the description of how that model is served, on FastAPI or Litestar. You write three lines and the router writes the routes:

```python {test=compile reason="needs the models below and a FastAPI or Litestar app"}
articles = Resource(Article, read=ArticleWithAuthor)
app.include_router(FastAPIRouter(articles, prefix="/articles", tags=["articles"]))  # FastAPI
app = Litestar([LitestarRouter(articles, path="/articles")], plugins=[FerroPlugin()])  # Litestar
```

Both apps answer `GET /articles` with a page of rows and `GET /articles/{id}` with one row, the same answer on each framework.

## The models

This page serves the articles of the [DTOs guide](dtos.md). Each article has an optional author, and the read DTO `ArticleWithAuthor` lists the article's `id` and `title` and nests the author's `AuthorCard`:

=== "Assignment"

    ```python
    --8<-- "docs/examples/dtos.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/dtos_annotated.py:models"
    ```

The read DTO decides what every answer holds: its columns, and the nested author loaded in the same statement. It must list the primary key, since a page resumes from its last row's key.

## The app

A `Resource` takes the model and one of its read DTOs, and holds no web framework. Each framework's router takes the resource and the router's own keywords:

=== "FastAPI"

    ```python
    --8<-- "docs/examples/rest_router_fastapi.py:app"
    ```

=== "Litestar"

    ```python
    --8<-- "docs/examples/rest_router_litestar.py:app"
    ```

`FastAPIRouter` is an `APIRouter` and `LitestarRouter` a Litestar `Router`, so `prefix`, `tags` and `dependencies` on FastAPI, and `path` and `guards` on Litestar, mean what the framework documents. Ferro derives no path or tag from the model. `install(app)` on FastAPI and `FerroPlugin()` on Litestar register the [problem bodies](#problem-bodies) once per app.

## The list

`GET /articles` answers a page of rows ordered by primary key unless the request asks for [another order](#sorting-and-filtering), as `{"items": [...], "next_cursor": ...}`. The requests below go through each framework's `TestClient`, used with `with` so the app's own startup connects Ferro. Ask for two rows, then send the page's `next_cursor` back as `after=`:

```python
--8<-- "docs/examples/rest_router_fastapi.py:list"
```

It prints:

<!-- prints: rest_router_fastapi.py:list -->
```text
{
  "items": [
    {
      "id": 1,
      "title": "Notes on the Analytical Engine",
      "author": {
        "id": 1,
        "name": "Ada Lovelace"
      }
    },
    {
      "id": 2,
      "title": "The Education of a Computer",
      "author": {
        "id": 2,
        "name": "Grace Hopper"
      }
    }
  ],
  "next_cursor": "eyJzb3J0IjpbImlkIl0sInBvc2l0aW9uIjpbMl19"
}
{
  "items": [
    {
      "id": 3,
      "title": "Sketch of a Difference Engine",
      "author": {
        "id": 1,
        "name": "Ada Lovelace"
      }
    },
    {
      "id": 4,
      "title": "An Unsigned Letter",
      "author": null
    }
  ],
  "next_cursor": null
}
```

Each item carries its nested author, or `null` for the unsigned letter. The second page is the last, so its `next_cursor` is `null`. A list answers 50 rows when the request sends no `limit`, and at most 100. A `limit` outside 1 to 100 gets the framework's own validation error, FastAPI's 422 or Litestar's 400, before any row is read. The Litestar app answers each request on this page with the same status, content type and body.

## The get

`GET /articles/{id}` answers one row, the same read DTO the list's items are. The path parameter is named after the primary key and typed as the model types it:

```python
--8<-- "docs/examples/rest_router_fastapi.py:get"
```

It prints:

<!-- prints: rest_router_fastapi.py:get -->
```text
{'id': 1, 'title': 'Notes on the Analytical Engine', 'author': {'id': 1, 'name': 'Ada Lovelace'}}
```

A key no row has answers 404 with the not-found problem body:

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

A key the path cannot parse, such as `/articles/abc`, keeps the framework's own answer: 422 on FastAPI and 404 on Litestar.

## The page cursor

A page cursor is an opaque token. It holds the sort the page was made under and its last row's position, so a client sends it back as it came and never reads inside it. Rows added or deleted between two requests do not shift the next page, since it starts after a position rather than at an offset. A cursor the list did not give out answers 422 with the invalid-cursor problem body:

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
  "detail": "The after= cursor is not one this list gave out."
}
```

The key's value comes back as the read DTO types it, so a `datetime`, `UUID` or `Decimal` key resumes the page exactly where it stopped.

## Sorting and filtering

A resource lists the columns a client may filter and sort on, each as a lambda over the model, the way a DTO lists its columns. The resource in [The app](#the-app) is declared with both:

```python
--8<-- "docs/examples/rest_router_fastapi.py:resource"
```

`filters=` makes each column a query parameter of the list, typed as the model types it, and a row is listed only when it equals every value the request sends. Filters compare by equality only. `sorts=` names the columns `sort=` may order by. Each sort column must be one the read DTO lists, because the page cursor reads its position from the rows the DTO fetches; a resource whose sort column the DTO does not list is refused when it is built, naming the line to add.

`sort=` takes comma-separated column names, each with a leading `-` for descending. The primary key is always allowed and is appended last unless `sort=` names it, so rows that tie on every sort column still come in one fixed order. Ask for Ada's articles by title, descending, one at a time, and send the first page's `next_cursor` back with the same filter and sort:

```python
--8<-- "docs/examples/rest_router_fastapi.py:sorted"
```

It prints:

<!-- prints: rest_router_fastapi.py:sorted -->
```text
{
  "items": [
    {
      "id": 3,
      "title": "Sketch of a Difference Engine",
      "author": {
        "id": 1,
        "name": "Ada Lovelace"
      }
    }
  ],
  "next_cursor": "eyJzb3J0IjpbIi10aXRsZSIsImlkIl0sInBvc2l0aW9uIjpbIlNrZXRjaCBvZiBhIERpZmZlcmVuY2UgRW5naW5lIiwzXX0"
}
{
  "items": [
    {
      "id": 1,
      "title": "Notes on the Analytical Engine",
      "author": {
        "id": 1,
        "name": "Ada Lovelace"
      }
    }
  ],
  "next_cursor": null
}
```

The second page continues after "Sketch of a Difference Engine" in the same order and stays within Ada's articles. The cursor carries the sort it was made under, so a cursor sent with a different `sort=` answers the invalid-cursor problem rather than a page from the wrong order.

A `sort=` column the list does not sort by answers 422 with the invalid-sort problem body. So does a column named twice or an empty one, such as `sort=title,`:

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

FastAPI and Litestar ignore a query parameter a route does not declare, so a misspelt filter would answer the whole list unfiltered. A Ferro list route refuses it instead, with the unknown-query-parameter problem body naming the parameters it reads:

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
  "detail": "The query parameter auther_id is not one this list reads; it reads is_draft, author_id, sort, limit and after."
}
```

A filter value of the wrong type, such as `author_id=abc`, gets the framework's own validation error, FastAPI's 422 or Litestar's 400, before any row is read. A filter column may not be a secret column, whose value a client could find one request at a time, nor be named `sort`, `limit` or `after`, which the list reads itself; the resource refuses either when it is built.

## Problem bodies

Every error Ferro answers is an RFC 9457 problem body sent as `application/problem+json`: a `type` URL to the problem type's page, a `title` that is the same for every answer of that type, the `status`, and a `detail` sentence about this request. Each type has its page under [Problem types](../reference/problems/not-found.md).

The problem bodies need `install(app)` on FastAPI or `FerroPlugin()` on Litestar. Without the registration, a missing row is a 500: FastAPI raises an error naming `ferro.rest.fastapi.install(app)`, and Litestar logs one at `ERROR` on the `ferro.rest` logger naming `Litestar(..., plugins=[FerroPlugin()])`.

A route you write can raise the same bodies: raise a [`Problem`][ferro.rest.Problem], or call the resource's `page` and `get` methods, which the routers call too.

## Sessions

A route reads in the request's current session when one is open, such as the per-request session the row-level security guide's [Web framework middleware](row-level-security.md#web-framework-middleware) opens. Inside that session's transaction, a route reads what the transaction wrote. With no session open, the route opens its own for the request. A read route opens no transaction.

### Requiring the request's session

If your app opens a session around every request, for its row security settings say, build the router with `require_session=True` so a route never runs outside it. The app below opens `engines.session()` around every request, in a `yield` dependency on FastAPI and a middleware on Litestar:

=== "FastAPI"

    ```python {test=compile reason="needs FastAPI and the models above"}
    from fastapi import Depends, FastAPI

    from ferro import engines
    from ferro.rest.fastapi import FastAPIRouter, install


    async def request_session():
        async with engines.session():
            yield


    app = FastAPI(dependencies=[Depends(request_session)])
    app.include_router(FastAPIRouter(articles, prefix="/articles", require_session=True))
    install(app)
    ```

=== "Litestar"

    ```python {test=compile reason="needs Litestar and the models above"}
    from litestar import Litestar
    from litestar.middleware import ASGIMiddleware

    from ferro import engines
    from ferro.rest.litestar import FerroPlugin, LitestarRouter


    class RequestSession(ASGIMiddleware):
        async def handle(self, scope, receive, send, next_app) -> None:
            async with engines.session():
                await next_app(scope, receive, send)


    app = Litestar(
        [LitestarRouter(articles, path="/articles", require_session=True)],
        middleware=[RequestSession()],
        plugins=[FerroPlugin()],
    )
    ```

Every request to `/articles` now runs in the session the app opened. Drop the dependency or the middleware and each request is refused with a `RuntimeError` before any statement is sent, naming the [Web framework middleware](row-level-security.md#web-framework-middleware) recipe. The refusal is a setup mistake rather than a bad request, so it is a server error and not a problem body: FastAPI's `TestClient` raises it, both frameworks answer a deployed client with a 500, and Litestar, which logs a 500 only in debug mode, gets the refusal logged at `ERROR` on the `ferro.rest` logger.

### Serving from another connection

`using=` names the connection a router's own session runs on, such as a second connection registered with `ferro.connect(url, name="reports")`:

=== "FastAPI"

    ```python {test=compile reason="needs FastAPI and a connection named reports"}
    from fastapi import FastAPI

    from ferro.rest.fastapi import FastAPIRouter, install

    app = FastAPI()
    app.include_router(FastAPIRouter(articles, prefix="/articles", using="reports"))
    install(app)
    ```

=== "Litestar"

    ```python {test=compile reason="needs Litestar and a connection named reports"}
    from litestar import Litestar

    from ferro.rest.litestar import FerroPlugin, LitestarRouter

    app = Litestar(
        [LitestarRouter(articles, path="/articles", using="reports")],
        plugins=[FerroPlugin()],
    )
    ```

With no session open, each route opens `engines.session("reports")` and reads there. A route still joins the request's session when one is open, so `using=` only names the connection of a session the router opens itself. A request whose session is on `"reports"` is joined, its open transaction included. A request whose session is on another connection is refused with a `ValueError` naming both connections, because joining it would read from a connection the router does not name, and opening a second session inside it would be refused as soon as it has a transaction open. Fix it by opening the request's session on `"reports"` for these routes, or by dropping `using=` so they run in the request's session.

The examples on this page show HTTP requests and their answers rather than SQL: each route sends one `SELECT` through the read DTO, the kind the [DTOs guide](dtos.md#reading-through-a-read-dto) shows.

## See also

- [API reference](../api/rest.md) for `Resource`, `Page`, `Problem`, `FastAPIRouter` and `LitestarRouter`.
- [Not found](../reference/problems/not-found.md), [Invalid cursor](../reference/problems/invalid-cursor.md), [Invalid sort](../reference/problems/invalid-sort.md) and [Unknown query parameter](../reference/problems/unknown-query-parameter.md), the problem types these routes answer.
