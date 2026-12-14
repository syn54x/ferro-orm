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
  "detail": "The query parameter auther_id is not one this list reads; it reads is_draft, author_id, sort, limit and after. If a check of this route reads it, declare it as a query parameter of a dependency the router's context= function takes: a list leaves the query parameters its dependencies declare to them."
}
```

A filter value of the wrong type, such as `author_id=abc`, gets the framework's own validation error, FastAPI's 422 or Litestar's 400, before any row is read. A filter column may not be a secret column, whose value a client could find one request at a time, nor be named `sort`, `limit` or `after`, which the list reads itself; the resource refuses either when it is built.

A query parameter the route's own dependencies declare is theirs, not an unknown one: an `?api_key=` a dependency checks, or a `?tenant=` the router's `context=` function reads, reaches them, on a sub-route's list too. On FastAPI a list accepts a dependency's own `Query()` parameters and the name of a security scheme FastAPI reads from the query string, such as `APIKeyQuery(name="api_key")`, whether the dependency is given to the app, to `include_router` or to the router. A FastAPI dependency that takes its values as a query parameter model, `params: Annotated[KeyParams, Query()]`, is not counted yet, so the list answers its fields with the unknown-query-parameter 422. Declare each of those fields as a plain `Query()` parameter of the dependency instead. The fix is tracked in [ferro-orm issue 1181](https://github.com/syn54x/ferro-orm/issues/1181). On Litestar a list accepts the query parameters of a dependency at any layer that the router's `context=` function takes, since Litestar runs only the dependencies something takes. A filter column with the name of such a parameter would read the same value, so the app refuses to start, naming the route and the parameter, whichever level the dependency is given at.

A check that reads the request's query string itself declares no parameter, so a list cannot know it reads one, and answers the unknown-query-parameter problem for it, the same on both frameworks, naming the fix: declare the value as a query parameter of a dependency the router's `context=` function takes. That covers a FastAPI dependency that reads `request.query_params` and a Litestar guard. On Litestar, a check that reads a query parameter is a dependency the router's `context=` function takes, not a guard.

## Request context

A route often needs values from the request, such as the signed-in author whose articles it serves. The router takes them from `context=`, a function your framework resolves the way it resolves any dependency, returning a dict. The app in this section and the next two serves each author their own published articles, and its context function reads the author from the app's own `current_user` dependency:

=== "FastAPI"

    ```python
    --8<-- "docs/examples/rest_router_fastapi.py:context"
    ```

=== "Litestar"

    ```python
    --8<-- "docs/examples/rest_router_litestar.py:context"
    ```

On FastAPI the context function is resolved as `Depends(context)`, so its parameters may be `Depends`, `Header` or `Request` ones, and a header it reads is documented as a parameter of each route. On Litestar its parameters are Litestar dependencies, here the `current_user` the app registers. Pass the function to the router as `context=`:

=== "FastAPI"

    ```python
    --8<-- "docs/examples/rest_router_fastapi.py:router"
    ```

=== "Litestar"

    ```python
    --8<-- "docs/examples/rest_router_litestar.py:router"
    ```

Each request's dict goes to the resource's methods. Its keys are the ones the resource reads: the [scope](#scope) below reads `author_id`. A router over a resource that reads keys from the context, built without `context=`, is refused when it is built with a `TypeError` naming the keys to return. Without `context=`, a resource that reads none receives `{}`.

A route you write declares the same dependency and calls the resource's `page`, `get` and `count` with the dict, as the router's routes do. It opens its own session around them, as the router does when no session is open:

=== "FastAPI"

    ```python
    --8<-- "docs/examples/rest_router_fastapi.py:hand-written"
    ```

=== "Litestar"

    ```python
    --8<-- "docs/examples/rest_router_litestar.py:hand-written"
    ```

Ask for Ada's articles, sending the header `current_user` reads:

```python
--8<-- "docs/examples/rest_router_fastapi.py:hand-written-request"
```

It prints:

<!-- prints: rest_router_fastapi.py:hand-written-request -->
```text
{'titles': ['Notes on the Analytical Engine'], 'count': 1}
```

The route reads under the same scope as the router's own routes, so it lists only Ada's published article. `count` answers how many rows the context may reach; no route of the router serves it.

## Access checks

An access check is the framework router's own: `dependencies=` on FastAPI and `guards=` on Litestar, which the router passes to the framework unchanged. Ferro adds no guard type, so the check your other routes use works here as written, with one exception on Litestar: a check that reads a query parameter, such as `?api_key=`, is a dependency the router's `context=` function takes, not a guard, because a list refuses a query parameter it cannot see read (see [sorting and filtering](#sorting-and-filtering)). The app above checks a header, that a request names a user:

=== "FastAPI"

    ```python
    --8<-- "docs/examples/rest_router_fastapi.py:check"
    ```

=== "Litestar"

    ```python
    --8<-- "docs/examples/rest_router_litestar.py:check"
    ```

The router takes it as `dependencies=[Depends(require_login)]` on FastAPI and `guards=[require_login]` on Litestar. Send a request without the header:

```python
--8<-- "docs/examples/rest_router_fastapi.py:check-request"
```

It prints:

<!-- prints: rest_router_fastapi.py:check-request -->
```text
401 {'detail': 'Sign in first'}
```

The check refused the request before the route read a row. The answer is the framework's own, so Litestar's body is `{'status_code': 401, 'detail': 'Sign in first'}`.

## Scope

A resource's `scope=` and `where=` decide which rows it reads. The resource of the app above declares both:

```python
--8<-- "docs/examples/rest_router_fastapi.py:scope"
```

`scope` maps a column of the model to a key of the request context, so every row the resource reads has `author_id` equal to the context's `author_id`. The column need not be one the read DTO lists. `where` is a lambda predicate over the model that every row must meet too, joined with the scope by `AND`. Both bind the list, the get and `count`, ahead of the request's filters, and a page cursor followed under the scope stays under it. A scope column the model does not have, or a `where` that is not a lambda, is refused when the resource is built.

Ada wrote article 1, published, and article 3, still a draft; Grace wrote article 2. Ask as Ada:

```python
--8<-- "docs/examples/rest_router_fastapi.py:scoped"
```

It prints:

<!-- prints: rest_router_fastapi.py:scoped -->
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
    }
  ],
  "next_cursor": null
}
/articles/1 200
/articles/2 404
/articles/3 404
```

Article 2 is outside the scope and article 3 outside the `where`, so each answers 404 with the not-found body of a row that does not exist. A client cannot probe for a row it may not read. A context with no value for `author_id`, or `None`, is refused with a `ValueError` before any statement is sent, since `None` would compare as `IS NULL` and serve the articles that have no author; it is a server error, not a problem body.

A scope binds only the statements the resource sends, while a [row policy](row-level-security.md) binds every statement the database runs. SQLite applies no row policy, so a model with row security served on SQLite would answer every row. On SQLite, a resource over a model with row security and no `scope=` is refused with a `TypeError` naming its fixes: declare `scope=` on the resource, or serve on Postgres. So is a resource whose read DTO nests such a model, with or without a scope, and its fixes are to drop the nesting and serve that model through its own router, or to serve on Postgres. The refusal is raised when the app starts serving, once the app's own startup has connected, and again on every call of the resource's methods that reaches SQLite, so a route you write is refused too. On Postgres neither is refused, since row security filters the rows.

## Problem bodies

Every error Ferro answers is an RFC 9457 problem body sent as `application/problem+json`: a `type` URL to the problem type's page, a `title` that is the same for every answer of that type, the `status`, and a `detail` sentence about this request. Each type has its page under [Problem types](../reference/problems/not-found.md).

The problem bodies need `install(app)` on FastAPI or `FerroPlugin()` on Litestar. Without the registration, a missing row is a 500: FastAPI raises an error naming `ferro.rest.fastapi.install(app)`, and Litestar logs one at `ERROR` on the `ferro.rest` logger naming `Litestar(..., plugins=[FerroPlugin()])`.

A route you write can raise the same bodies: raise a [`Problem`][ferro.rest.Problem], or call the resource's `page`, `get`, `create` and `delete` methods, which the routers call too. [`problem_for`][ferro.rest.problem_for] turns an error your own write raised into the same body; pass it `from_delete=True` for an error your own delete raised.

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

The examples on this page show HTTP requests and their answers rather than SQL: each read route sends one `SELECT` through the read DTO, the kind the [DTOs guide](dtos.md#reading-through-a-read-dto) shows.

## Writes

A resource given a write DTO as `create=` also serves `POST` at the router's root, which creates a row, and `DELETE /{id}`, which deletes one. Given an update DTO as `update=`, it serves `PATCH /{id}`, which changes one, and `DELETE /{id}` too. The app in this section lets each author write their own published articles. Its write DTO lists the columns a client may send, its update DTO is the `ArticleUpdate` the model declares, and the resource fills `author_id` from the request context:

=== "FastAPI"

    ```python
    --8<-- "docs/examples/rest_router_fastapi.py:writes"
    ```

=== "Litestar"

    ```python
    --8<-- "docs/examples/rest_router_litestar.py:writes"
    ```

`ArticleDraft` is a model input of `Article`, as the [DTOs guide](dtos.md) declares them, and neither it nor `ArticleUpdate` lists `author_id`. The scope maps `author_id` to the context's `author_id`, so a created article gets the requester's id, and every read, update and delete stays within the requester's own articles. A write or update DTO that lists a column `scope=` or `server_values=` fills is refused when the resource is built, so a client can never set one, nor move a row to another scope.

### Creating a row

Post a draft as Ada, sending the header her `current_user` reads:

```python
--8<-- "docs/examples/rest_router_fastapi.py:create"
```

It prints:

<!-- prints: rest_router_fastapi.py:create -->
```text
201 {'id': 5, 'title': 'On the Bernoulli Numbers', 'author': {'id': 1, 'name': 'Ada Lovelace'}}
```

The answer is 201 with the new row read back through the read DTO, nested author included, in the same transaction that saved it. So it is exactly what a later `GET /articles/5` answers. The route builds the row with the body's `create_instance`, fills the scope's columns from the context, saves it and reads it back in one `transaction()`. Inside a transaction your app already opened, that is a savepoint, so a refused create leaves your app's earlier writes in place.

`server_values=` fills a column from the context the same way, without restricting which rows the resource reads. Use it for a column the server sets on every new row and never filters by, such as the user who created it:

```python {test=compile reason="needs the models above"}
articles = Resource(
    Article,
    read=Article.dtos()["ArticleWithAuthor"],
    create=ArticleDraft,
    server_values={"author_id": "author_id"},
)
```

This resource reads every author's articles, while each article it creates gets the requester's `author_id`. Its context keys join the scope's, so a router over it needs `context=` too. A column may be in `scope=` or in `server_values=`, not both. An update fills nothing from the context: `server_values=` applies to created rows only.

### Updating a row

`PATCH /articles/{id}` changes the columns the body sends, here as Ada, then sends an empty body:

```python
--8<-- "docs/examples/rest_router_fastapi.py:update"
```

It prints:

<!-- prints: rest_router_fastapi.py:update -->
```text
200 {'id': 1, 'title': 'Notes on the engine', 'author': {'id': 1, 'name': 'Ada Lovelace'}}
200 {'id': 1, 'title': 'Notes on the engine', 'author': {'id': 1, 'name': 'Ada Lovelace'}}
```

The first answer is the row read back through the read DTO, as a create answers. The empty body is accepted, saves nothing and answers the row as stored. The route opens `transaction(immediate=True)`, fetches the row with a row lock under the scope and the `where`, applies the body with its `update_instance`, saves only the columns that changed and reads the row back, all in that one transaction. A row the requester cannot read answers 404 with the not-found body and stays as it was, as a delete does.

The lock is what keeps two clients from breaking a rule between them. If two requests patch one row at once, the second waits until the first commits, and the model validates its change against the row the first stored, so a rule that reads two columns holds whatever order the requests arrive in. On SQLite the lock is the database write lock, so a transaction your app opens around the route must be opened with `transaction(immediate=True)`:

```python {test=compile reason="needs the app above"}
async def request_session():
    async with engines.session():
        async with transaction(immediate=True):
            yield


app = FastAPI(lifespan=lifespan, dependencies=[Depends(request_session)])
```

A `PATCH` inside a plain `transaction()` on SQLite is refused with a `RuntimeError` naming `transaction(immediate=True)`, before anything is read, and FastAPI and Litestar answer it as a 500: it is a setup mistake to fix in the app, not a bad request. Postgres locks the row itself, so there any transaction works. The [transactions guide](transactions.md#locking-a-row-for_update) covers row locks.

### Deleting a row

`DELETE /articles/{id}` answers 204 with no body:

```python
--8<-- "docs/examples/rest_router_fastapi.py:delete"
```

It prints:

<!-- prints: rest_router_fastapi.py:delete -->
```text
204 ''
404
```

The delete goes through the same scope and `where` as the get, so a row the requester cannot read answers 404 with the not-found body and stays in the database. A client cannot delete, or probe for, a row outside its scope. The route sends one statement that deletes the row by its key when the scope and the `where` still reach it, so a `where` that reads a related model's column serves a delete too, and a database role or row policy that may delete a row but not update it can still delete it.

### Conflicts

A write that repeats a unique value, or that names a row that does not exist through a foreign key, answers 409 with the conflict problem body. The app also serves authors, whose `email` is unique. Post an author whose email is taken:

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

`field` names the field the conflict is about, and the body never names the constraint, the table or a value. A key to a missing row reads `The author_id names an Author that does not exist.`, and a key to a row the parent resource's parent rule hides, such as a team the players resource's `within=` rule hides, answers the same body, so a client cannot learn which hidden teams exist. A key with a `within=` rule is checked through the parent's resource before the save, so a team that does not exist and a hidden one get that body even when the same request also repeats a unique value or breaks a check. A delete that another row's foreign key blocks answers 409 with no `field`. Nothing is saved.

A value the database refuses, such as a check that fails, answers 422 with the invalid-value problem body. So does a create whose new row the resource's own `where` would hide, since the client's values put the row outside what the resource serves:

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

The transaction rolled back, so the draft was not saved.

### A body the model refuses

A body the model refuses keeps the framework's own answer, as on a route you write that takes a model input. `Article.title` holds at most 120 characters:

```python
--8<-- "docs/examples/rest_router_fastapi.py:refused-body"
```

It prints:

<!-- prints: rest_router_fastapi.py:refused-body -->
```text
422 [['body', 'title']]
```

That is FastAPI's own 422 with the error at the field. Litestar answers its own 400 with the error under `title` in `extra`. A key the write DTO does not list, such as `author_id`, is refused the same way, before the model runs. A `PATCH` is answered the same way, from its update DTO and the model, and leaves the row as it was.

### Choosing the routes

Without `routes=`, a resource serves `page` and `get`, `create` when it has `create=`, `update` when it has `update=`, and `delete` when it has either. A resource with neither DTO is read-only and serves no `DELETE`. `routes=` names the routes to serve, from `"page"`, `"get"`, `"create"`, `"update"` and `"delete"`. The authors resource above names `("page", "get", "create")`, so it serves no `DELETE`, and a `DELETE /authors/1` answers the framework's own 405. `"delete"` may be named without a write DTO. A name that is not a route, `"create"` without `create=`, or `"update"` without `update=`, is refused when the resource is built.

A route you write calls `create`, `update` and `delete` with the context, inside a session, as it calls `page` and `get`:

```python {test=compile reason="needs the app above"}
@app.post("/drafts")
async def save_draft(body: ArticleDraft, ctx: dict = Depends(context)) -> dict:
    async with engines.session():
        card = await articles.create(ctx, body)
    return card.model_dump()
```

`create` takes the write DTO's instance or a plain mapping, which it builds into one first so its keys are checked, and opens its own `transaction(immediate=True)`, since a `within=` rule reads the parent before the save writes. `update` takes the context, the primary key and the update DTO's instance or a mapping, as `await articles.update(ctx, 1, {"title": "Notes on the engine"})`, and opens its own `transaction(immediate=True)`. On SQLite, a transaction your app opens around either call must be opened with `transaction(immediate=True)` too: an `update`, and a `create` on a resource with `within=`, inside a plain `transaction()` is refused with a `RuntimeError` naming it, before anything is read.

## Relations

A team has players, and a client reading a team often wants its players. The router serves them under the team as a sub-route, `GET /teams/1/players`, which is the players resource's own list with the team's key fixed. The models declare the relation on both sides:

=== "Assignment"

    ```python
    --8<-- "docs/examples/rest_router_relations.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/rest_router_relations_annotated.py:models"
    ```

`Team.players` is a reverse relation over `Player.team_id`, and `PlayerCreate` lists `name` but not `team_id`. Each model gets its own resource and its own router, and `children=` on the teams router names the players router under the relation's name:

=== "FastAPI"

    ```python
    --8<-- "docs/examples/rest_router_fastapi.py:relations"
    ```

=== "Litestar"

    ```python
    --8<-- "docs/examples/rest_router_litestar.py:relations"
    ```

The teams router now serves `GET /teams/{id}/players`, because the players resource serves `page`, and `POST /teams/{id}/players`, because it serves `create`. A route the players resource does not serve is not added under the team either, so a players resource without `create=` gets no `POST` there.

Ask for team 1's players two at a time as a coach, then add one:

```python
--8<-- "docs/examples/rest_router_fastapi.py:sub-routes"
```

It prints:

<!-- prints: rest_router_fastapi.py:sub-routes -->
```text
{
  "items": [
    {
      "id": 1,
      "name": "Ada",
      "team_id": 1
    },
    {
      "id": 2,
      "name": "Bea",
      "team_id": 1
    }
  ],
  "next_cursor": "eyJzb3J0IjpbImlkIl0sInBvc2l0aW9uIjpbMl19"
}
201 {'id': 5, 'name': 'Grace', 'team_id': 1}
```

The list is the players resource's page, with its own read DTO, filters, sorts and page cursor, holding only team 1's players. The new player's `team_id` comes from the path, so a client cannot put a player in another team through this route. A players resource whose `create=` class lists `team_id` is refused when the teams router is built, as a column `scope=` fills would be. So is a players resource whose `scope=` or `server_values=` fills `team_id` from the context, since the path and the context would each give the column a value. A players resource whose `update=` class lists `team_id` is refused too when the teams resource hides any team, with its `scope=`, its `where=`, its own `within=` or row security on the team model, unless the players resource declares `within={"team_id": teams}`, since its own `PATCH /players/{id}` would otherwise move a player onto a team the client cannot read. That `within=` must name the very resource the teams router serves: one naming another teams resource is refused, since the players routes would then check a team under other rules than the sub-route reads it by.

The team is fetched first, through the teams resource's own get, so a team that does not exist, or one the teams resource's scope hides, answers 404 before any player is read:

```python
--8<-- "docs/examples/rest_router_fastapi.py:sub-route-missing"
```

It prints:

<!-- prints: rest_router_fastapi.py:sub-route-missing -->
```text
404 application/problem+json
{
  "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
  "title": "Not found",
  "status": 404,
  "detail": "No Team has the id 99."
}
```

A sub-route runs the checks of both routers. It sits in the teams router, so the teams router's `dependencies=` or `guards=` run as on its other routes, and it carries the players router's own, so `require_coach` guards players under a team as it guards `/players`:

```python
--8<-- "docs/examples/rest_router_fastapi.py:sub-route-check"
```

It prints:

<!-- prints: rest_router_fastapi.py:sub-route-check -->
```text
403 {'detail': 'Coaches only'}
403 {'detail': 'Coaches only'}
```

The context works the same way: the teams resource reads the dict the teams router's `context=` returns, and the players resource the one the players router's returns, so each side reads its rows under its own scope. A dependency both context functions take, such as `current_user`, runs once per request. Only the players router's own checks are carried: a check on another router that includes the players router guards `/players`, not the sub-route, while a check on the app runs on every route, the sub-route included. On Litestar, both routers may provide a dependency under one key only with the same function, given as the function or as `Provide` of it, and one function under one key only, and the teams router refuses to be built otherwise, naming the keys.

A sub-route runs in one session, on the connection either router names with `using=`. A router with no `using=` names no connection, so a teams router on `"reports"` with a players router that sets none serves its sub-route on `"reports"`, and so does a teams router that sets none with a players router on `"reports"`, which fetches the team there too. Two routers that name two connections, such as `"reports"` and `"tenant_rw"`, are refused when the teams router is built, naming both. `require_session=True` is a check like any other, so a sub-route needs a session open when either router asks for one.

A related model with its own access rules gets its own router, and is served under its parent through `children=`, whose checks follow it there. Nesting a forward relation in a read DTO (`nested=`, as `ArticleWithAuthor` nests the author) is a convenience for a display card: it reads the nested row in the parent's one statement, under the parent's rules, with no checks of its own.

A route you write serves players under a team with `fixed=`, which `page` and `create` take beside the context. Declare the players resource `within=` the teams resource first, so every call it serves checks the team:

```python {test=compile reason="needs the app above"}
players = Resource(
    Player,
    read=Player.dtos()["PlayerCard"],
    create=Player.dtos()["PlayerCreate"],
    within={"team_id": teams},
)


@app.get("/teams/{team_id}/roster")
async def roster(team_id: int) -> list[str]:
    async with engines.session():
        page = await players.page({}, fixed={"team_id": team_id})
    return [card.name for card in page.items]
```

`page` adds `team_id == team_id` to the rows the players resource reaches, and `players.create({}, body, fixed={"team_id": team_id})` fills `team_id` on the new row as the scope fills its columns. A `fixed=` column that `scope=` or `server_values=` also fills is refused with a `TypeError`, and nothing is saved.

`within={"team_id": teams}` is the players resource's parent rule: a player is reachable only when the teams resource would answer its team, under the same request context. So `page(fixed=...)`, `get`, `count`, `update` and `delete` leave out every player of a team the teams resource hides, through its scope, its `where` or its own `within=`. For such a team, `roster` answers an empty list, as it does for a team that does not exist, and `GET /players/9` for one of its players answers 404. A player whose `team_id` is null has no team to hide it, so only the players resource's own rules apply to it. The players resource reads the teams resource's context keys too, so the players router's `context=` returns them as well.

### Many-to-many membership

A many-to-many relation listed in `children=` is served as its membership: the list of one row's members, and a route to add or remove one. Players enter tournaments in the models of the [Relationships guide](relationships.md#many-to-many):

=== "Assignment"

    ```python
    --8<-- "docs/examples/relationships.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/relationships_annotated.py:models"
    ```

`Player.tournaments` is the many-to-many relation and `Tournament.players` reads it from the other side. Either side may be named in `children=`. The tournaments router names the players router under `players`:

=== "FastAPI"

    ```python
    --8<-- "docs/examples/rest_router_membership_fastapi.py:app"
    ```

=== "Litestar"

    ```python
    --8<-- "docs/examples/rest_router_membership_litestar.py:app"
    ```

The tournaments router now serves three routes under each tournament: `GET /tournaments/{id}/players`, the players resource's page of the tournament's members; `PUT /tournaments/{id}/players/{player_id}`, which adds a player; and `DELETE` at the same path, which removes one. The player's path parameter is the related model's name in snake case and its primary key, `player_id`.

List the Open's players, add Cy twice, remove Ada, then add a player who does not exist:

```python
--8<-- "docs/examples/rest_router_membership_fastapi.py:requests"
```

It prints:

<!-- prints: rest_router_membership_fastapi.py:requests -->
```text
{
  "items": [
    {
      "id": 2,
      "name": "Bob"
    },
    {
      "id": 1,
      "name": "Ada"
    }
  ],
  "next_cursor": null
}
204 ''
204 ''
204 ''
['Bob', 'Cy']
404 application/problem+json
{
  "type": "https://ferro-orm.x54.sh/reference/problems/not-found/",
  "title": "Not found",
  "status": 404,
  "detail": "No Player has the id 99."
}
```

The list is the players resource's own page, with its read DTO, sorts, filters and page cursor, holding only the Open's players. `PUT` answers 204 with no body, and a second `PUT` of the same player answers 204 and leaves one link. `DELETE` answers 204 whether or not the player was a member. A tournament or player that does not exist, or that its own resource's scope hides, answers 404 and no link is written, so a client cannot add a player it may not read by guessing its key.

`PUT` and `DELETE` are served only when the tournaments resource serves `update`, because adding a member changes the tournament: a tournaments resource with no `update=` gets no membership writes. The list is served only when the players resource serves `page`, as the list under a reverse relation is. Each membership route runs both routers' checks and reads each side under its own router's context, as a sub-route does. Adding or removing a member locks the tournament's row in `transaction(immediate=True)`, as an update locks its row, and only reads the player's row, so a players resource over a table your database role can only read still serves its rows as members. Two requests adding one player to one tournament at once, even one under `/tournaments` and one under `/players`, both answer 204 and leave one link: a link that is already there is left as it is.

A route you write pages one row's members with `member_of=`, which `page` takes beside `fixed=`: the resource that serves the parent rows, the name of a many-to-many relation of its model and the parent's key:

```python {test=compile reason="needs the app above"}
@app.get("/tournaments/{tournament_id}/entrants")
async def entrants(tournament_id: int) -> list[str]:
    async with engines.session():
        page = await players.page({}, member_of=(tournaments, "players", tournament_id))
    return [card.name for card in page.items]
```

`page` reads the tournament through the tournaments resource first, under the context it is given. A tournament the caller cannot reach answers 404 with the same body as `GET /tournaments/{id}`, before any member is read, and so does one that does not exist. Then `member_of=` adds the relation's join table to the rows the players resource reaches.

A `TypeError` naming the fix refuses the call before any statement is sent when the first item is the `Tournament` model rather than its resource, when the relation is not a many-to-many relation of the resource's model, or when it relates another model than the players resource's.

## See also

- [API reference](../api/rest.md) for `Resource`, `Page`, `Problem`, `FastAPIRouter` and `LitestarRouter`.
- [Not found](../reference/problems/not-found.md), [Invalid cursor](../reference/problems/invalid-cursor.md), [Invalid sort](../reference/problems/invalid-sort.md), [Unknown query parameter](../reference/problems/unknown-query-parameter.md), [Conflict](../reference/problems/conflict.md) and [Invalid value](../reference/problems/invalid-value.md), the problem types these routes answer.
