---
description: "Declare which columns cross your API as a model's DTOs, read, create and update rows through them, and serve them from routes you write on FastAPI or Litestar."
---

# DTOs

This guide shows how to declare a model's DTOs, the columns that may cross your application's boundary, read and write rows through them, and serve them from a route you write on FastAPI or Litestar.

Every call runs inside a session. Connect, open one, add two authors and four articles, and read one article back through a read DTO.

Every example on this page that sends SQL shows it in a tab beside its code, captured from Ferro when the example runs. The route sections are the exception: they show the HTTP requests and responses, since their statements are the kinds the reading, creating and updating sections already show.

Here, the two creates, the four-row insert and the read send the statements in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:session"
    ```

=== "SQL"

    ```sql
    -- dtos.py:session (sqlite)
    INSERT INTO "author" ("name", "email", "password_hash")
    VALUES (?, ?, ?)
    RETURNING "id";

    INSERT INTO "author" ("name", "email", "password_hash")
    VALUES (?, ?, ?)
    RETURNING "id";

    INSERT INTO "article" ("title", "summary", "body", "is_draft", "author_id")
    VALUES (?, ?, ?, ?, ?), (?, ?, ?, ?, ?), (?, ?, ?, ?, ?), (?, ?, ?, ?, ?);

    SELECT "article"."id" AS "id", "article"."title" AS "title", "article"."body" AS "body"
    FROM "article"
    WHERE "article"."id" = ?
    LIMIT ?;
    ```

It prints:

<!-- prints: dtos.py:session -->
```text
id=1 title='Notes on the Analytical Engine' body='The engine weaves algebraic patterns.'
```

The row carries the three columns `ArticleRead` lists, and nothing else. The blocks below run inside this session; see [Sessions](connections.md#sessions).

The read selects `id`, `title` and `body` only: the columns `summary`, `is_draft` and `author_id` never leave the database.

## Declaring DTOs

A model lists its DTOs in `__ferro_dtos__`, a dict from each DTO's name to a `Read`, `Write` or `Update` around a lambda that names its columns. The lambda's parameter is named after the model, as a query's is. The examples use two models, an author and an article:

=== "Assignment"

    ```python
    --8<-- "docs/examples/dtos.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/dtos_annotated.py:models"
    ```

Each kind says which way the columns cross:

- `Read` declares a read DTO: the columns a saved row carries out.
- `Write` declares a write DTO: the columns a client may send to make a row.
- `Update` declares an update DTO: the columns a client may change on a saved row.

A model may list several DTOs of one kind, as `Article` lists `ArticleRead` for a full article and `ArticleWithAuthor` for a title with its author. No read DTO lists `Author.email` or `Author.password_hash`, so neither is ever sent out through one: a column listed in no DTO never crosses the boundary. What each kind may list, and why, is the table in the [DTO reference](../api/dtos.md#what-each-kind-may-list).

[`Model.dtos()`][ferro.Model.dtos] returns a class for each entry, keyed by its name. For a model you cannot edit, such as one from a shared package, [`create_dto`][ferro.create_dto] makes one more DTO through the same checks:

```python
--8<-- "docs/examples/dtos.py:dtos"
```

It prints:

<!-- prints: dtos.py:dtos -->
```text
['ArticleRead', 'ArticleUpdate', 'ArticleWithAuthor']
('id', 'title')
```

`create_dto` returns the class without adding it to `Article.dtos()`, so keep the name it returns.

### DTOs declared as classes

A DTO from `Model.dtos()` is a value Python finds at run time, so a type checker cannot read it as a type. When a type checker needs the name, as a route's body parameter or a return annotation does, declare the DTO as a class of its own instead:

=== "Assignment"

    ```python
    --8<-- "docs/examples/dtos.py:declared"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/dtos_annotated.py:declared"
    ```

`ArticleCard` is a read DTO, `ArticleCreate` a write DTO and `ArticleEdit` an update DTO. Each field restates the column's type and nothing else: `title: str`, with the `max_length=120` left on the model, and the reader's key as `id: int`, since a saved row always has one. Ferro checks a declared class against the model when the class is defined, and `Model.dtos()` never lists it.

A declared reader takes its model's `model_config` with `frozen=True`, and refuses any other setting, whether you write it on the class line, `class ArticleTeaserCard(ModelReader[Article], extra="forbid")`, or in a `model_config` in its body:

```python
--8<-- "docs/examples/dtos.py:reader-settings"
```

It prints:

<!-- prints: dtos.py:reader-settings -->
```text
TypeError: ArticleTeaserCard.model_config sets str_strip_whitespace=True, but a reader takes Article's model_config, which does not set str_strip_whitespace. Remove 'str_strip_whitespace' from ArticleTeaserCard.model_config. To change it for Article and its readers, set it in Article's model_config.
```

A reader sends the rows its model stored, so a setting that would read or send them differently belongs on the model.

### What a DTO says about itself

Every DTO class, from `Model.dtos()`, `create_dto` or a class you declared, answers four questions: `dto_name`, `dto_kind`, `dto_model` and `dto_columns`, the last in the model's declaration order:

```python
--8<-- "docs/examples/dtos.py:facts"
```

It prints:

<!-- prints: dtos.py:facts -->
```text
ArticleCard read Article ('id', 'title')
ArticleUpdate update Article ('title', 'summary', 'is_draft')
```

The class answers, and a row or a body never does, so a column may carry any of those names. The [reference](../api/dtos.md#what-a-dto-says-about-itself) lists their types.

### A refused declaration

Ferro checks every listed column when the DTO is made, never when a request arrives. An update that lists the primary key is refused, since an update never changes it:

```python
--8<-- "docs/examples/dtos.py:update-key"
```

It prints:

<!-- prints: dtos.py:update-key -->
```text
TypeError: create_dto('ArticleFix', Article, ...) lists article.id, Article's primary key, which an update never changes: remove article.id from the Update lambda, and list it in a Write DTO to set it on a new row
```

Every refusal names the fix, and for a value that is not a column the fix is a class of your own, described in [When the rails end](#when-the-rails-end).

## Reading through a read DTO

A read DTO is a reader: a class with the model's read entry points, `get`, `get_or_none`, `all`, `where` and `using`, that fetches only its own columns. A predicate may filter on a column the reader does not list.

The query sends the statement in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:read"
    ```

=== "SQL"

    ```sql
    -- dtos.py:read (sqlite)
    SELECT "article"."id" AS "id", "article"."title" AS "title", "article"."body" AS "body"
    FROM "article"
    WHERE "article"."is_draft" = ?;
    ```

It prints:

<!-- prints: dtos.py:read -->
```text
id=4 title='An Unsigned Letter' body='No one has claimed this letter yet.'
```

The `WHERE` clause reads `is_draft`, and the `SELECT` lists only `id`, `title` and `body`. A predicate compares a boolean column with `==`, `article.is_draft == False`: negating the column with Python's `not` hands `where()` a plain `bool`, which it refuses.

A reader row is a frozen record of what is stored, filled by Ferro with no validation, so it refuses `save()`, `delete()` and `patch()`, naming the fetch to use:

```python
--8<-- "docs/examples/dtos.py:read-only"
```

It prints:

<!-- prints: dtos.py:read-only -->
```text
TypeError: ArticleRead rows are read-only: fetch the row with `await Article.get(1)` and call save() on it
```

### A nested reader

`ArticleWithAuthor` nests the article's author as `AuthorCard`, `Read(..., nested={"author": "AuthorCard"})`, naming the forward relation and the related model's read DTO. A nested reader loads its related row in the same statement.

The query sends the one statement in the SQL tab, with one `LEFT JOIN`; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:nested"
    ```

=== "SQL"

    ```sql
    -- dtos.py:nested (sqlite)
    SELECT "article"."id" AS "id", "article"."title" AS "title", "article"."author_id" IS NOT NULL AS "0.key", "j1_author"."id" IS NOT NULL AS "0", "j1_author"."id" AS "0.0", "j1_author"."name" AS "0.1"
    FROM "article"
    LEFT JOIN "author" AS "j1_author" ON "article"."author_id" = "j1_author"."id"
    WHERE "article"."is_draft" = ?;
    ```

It prints:

<!-- prints: dtos.py:nested -->
```text
id=1 title='Notes on the Analytical Engine' author=AuthorCard(id=1, name='Ada Lovelace')
id=2 title='The Education of a Computer' author=AuthorCard(id=2, name='Grace Hopper')
id=4 title='An Unsigned Letter' author=None
```

The unsigned letter has no author, so its row reads `author=None`. The nested row's columns come back under numbered names: `"0.key"` says whether the article's `author_id` is set, `"0"` says whether the join found an author row, and `"0.0"` and `"0.1"` are `AuthorCard`'s columns in order. Ferro asks whether each key `IS NOT NULL` rather than selecting it, so a reader that does not list a key never fetches it. `"0.key"` appears only because `Article.author_id` allows `None`; over a key that does not, `"0"` alone decides. PostgreSQL cuts a name at 63 bytes, so a name built from the relation and the column could be cut short; a numbered name never is. A reader nests forward relations only, one level deep.

A nested field reads `None` only when the key itself is null. If the key is set but the connection finds no row for it, because the row was deleted or [row-level security](row-level-security.md#nested-reads) hides it, the whole fetch fails with a `DataError`. The message names the field and the fixes: restore the row, give the connection access to it, or stop nesting the relation.

### Paging

A reader query pages from its own rows. Order it, take a page with `limit()`, and pass the page's last row to `after()` for the next one.

The two pages send the statements in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:paging"
    ```

=== "SQL"

    ```sql
    -- dtos.py:paging (sqlite)
    SELECT "article"."id" AS "id", "article"."title" AS "title", "article"."body" AS "body"
    FROM "article"
    WHERE "article"."is_draft" = ?
    ORDER BY "id" ASC NULLS LAST
    LIMIT ?;

    SELECT "article"."id" AS "id", "article"."title" AS "title", "article"."body" AS "body"
    FROM "article"
    WHERE "article"."is_draft" = ? AND ("article"."id" > ? OR "article"."id" IS NULL)
    ORDER BY "id" ASC NULLS LAST;
    ```

It prints:

<!-- prints: dtos.py:paging -->
```text
[1, 2] [4]
```

The second page starts after row 2. A nesting reader pages by a column of its nested row the same way.

The two pages send the statements in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:nested-paging"
    ```

=== "SQL"

    ```sql
    -- dtos.py:nested-paging (sqlite)
    SELECT "article"."id" AS "id", "article"."title" AS "title", "article"."author_id" IS NOT NULL AS "0.key", "j1_author"."id" IS NOT NULL AS "0", "j1_author"."id" AS "0.0", "j1_author"."name" AS "0.1"
    FROM "article"
    LEFT JOIN "author" AS "j1_author" ON "article"."author_id" = "j1_author"."id"
    WHERE "article"."is_draft" = ?
    ORDER BY "j1_author"."name" ASC NULLS LAST, "id" ASC NULLS LAST
    LIMIT ?;

    SELECT "article"."id" AS "id", "article"."title" AS "title", "article"."author_id" IS NOT NULL AS "0.key", "j1_author"."id" IS NOT NULL AS "0", "j1_author"."id" AS "0.0", "j1_author"."name" AS "0.1"
    FROM "article"
    LEFT JOIN "author" AS "j1_author" ON "article"."author_id" = "j1_author"."id"
    WHERE "article"."is_draft" = ? AND ("j1_author"."name" > ? OR "j1_author"."name" IS NULL OR ("j1_author"."name" = ? AND ("article"."id" > ? OR "article"."id" IS NULL)))
    ORDER BY "j1_author"."name" ASC NULLS LAST, "id" ASC NULLS LAST;
    ```

It prints:

<!-- prints: dtos.py:nested-paging -->
```text
[1, 2] [4]
```

A reader row gives `after()` and `before()` its position only for the order keys the reader lists, here `author.name` and `id`. For any other key the call is refused, naming the column to add to the reader.

### A declared reader as a return type

A declared reader is a type, so a function that returns its rows can say so. A type checker reads `ArticleCard.where(...).all()` as `list[ArticleCard]`.

The query sends the statement in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:declared-read"
    ```

=== "SQL"

    ```sql
    -- dtos.py:declared-read (sqlite)
    SELECT "article"."id" AS "id", "article"."title" AS "title"
    FROM "article"
    WHERE "article"."is_draft" = ?;
    ```

It prints:

<!-- prints: dtos.py:declared-read -->
```text
[ArticleCard(id=1, title='Notes on the Analytical Engine'), ArticleCard(id=2, title='The Education of a Computer'), ArticleCard(id=4, title='An Unsigned Letter')]
```

## Creating through a write DTO

A write DTO's class makes a body: the values a client sent, with their keys checked and their values not yet validated. A framework binds a body from the request's JSON bytes, which `TypeAdapter(ArticleCreate).validate_json(raw)` does by hand. `create_instance()` then hands the values to the model, which validates the whole new row once, and takes the values only the server knows as keywords.

`save()` sends the one `INSERT` in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:create"
    ```

=== "SQL"

    ```sql
    -- dtos.py:create (sqlite)
    INSERT INTO "article" ("title", "summary", "body", "is_draft", "author_id")
    VALUES (?, ?, ?, ?, ?)
    RETURNING "id";
    ```

It prints:

<!-- prints: dtos.py:create -->
```text
{'title': 'On Computable Numbers', 'body': 'A number is computable if...'}
5 On Computable Numbers 1
```

The client sent `title` and `body`, and the server added `author_id`. `ArticleCreate(title=..., body=...)` builds a body by keyword in code, and an editor reads those keywords as typed, every declared field required.

A body is validated in Python mode, as FastAPI validates one, for create and update alike. A column the model declares `Field(strict=True)` as a date, a UUID or an enum therefore needs a real value from the caller: convert the text first, or drop `strict=True`, as you would in plain FastAPI. The server values you pass to `create_instance()` are ordinary constructor arguments.

### Whose error a refusal is

A body knows where its values came from. A body made by validation, a route's body parameter or `TypeAdapter`, records the keys the client sent, so the model's refusal of one of those values is the client's error, reported at the key the client sent, an alias included. A body built by keyword in code holds the server's values, so in a route the model's refusal of it is the server's error, a 500 that shows no value. A refused value the client did not send, such as a bad server value passed to `create_instance()`, is a 500 as well.

The key check runs first. A key the class does not list is refused before the model runs, with the `extra_forbidden` error Pydantic gives for an unknown key:

```python
--8<-- "docs/examples/dtos.py:extra-key"
```

It prints:

<!-- prints: dtos.py:extra-key -->
```text
ValidationError: 1 validation error for ArticleCreate
is_admin
  Extra inputs are not permitted [type=extra_forbidden, input_value=True, input_type=bool]
    For further information visit https://errors.pydantic.dev/2.12/v/extra_forbidden
```

A listed value is not validated until the model sees it, so reading it as an attribute is refused, naming the two reads that work:

```python
--8<-- "docs/examples/dtos.py:attribute"
```

It prints:

<!-- prints: dtos.py:attribute -->
```text
AttributeError: ArticleCreate.title is not validated yet. Read body["title"] for the value sent, or body.create_instance().title for the validated one.
On Computable Numbers
```

Read a value after `create_instance()`, as `article.title`, or as `body["title"]` for the value as sent.

A title over 120 characters passes the key check and is refused by the model in `create_instance()`, with the model's own `ValidationError` and a note:

```python
--8<-- "docs/examples/dtos.py:model-refusal"
```

It prints:

<!-- prints: dtos.py:model-refusal -->
```text
ValidationError: 1 validation error for Article
title
  String should have at most 120 characters [type=string_too_long, input_value='AAAAAAAAAAAAAAAAAAAAAAAA...AAAAAAAAAAAAAAAAAAAAAAA', input_type=str]
    For further information visit https://errors.pydantic.dev/2.12/v/string_too_long
ArticleCreate refused this body. To answer it as the framework's validation response, call ferro.rest.fastapi.install(app) on FastAPI, or add FerroPlugin() from ferro.rest.litestar to your Litestar app.
```

The note is the line a route's traceback ends with when the app has not registered Ferro. With Ferro registered, the framework answers the same refusal as its own validation error, as [In a route you write](#in-a-route-you-write) shows.

## Updating through an update DTO

An update DTO's body holds only the columns the client sent. `update_instance(row)` applies them to a fetched row and returns their names, ready for `save(only=...)`.

The fetch and the save send the statements in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:update"
    ```

=== "SQL"

    ```sql
    -- dtos.py:update (sqlite)
    SELECT "article"."author_id", "article"."body", "article"."id", "article"."is_draft", "article"."summary", "article"."title"
    FROM "article"
    WHERE "article"."id" = ?
    LIMIT ?;

    UPDATE "article"
    SET "summary" = ?, "is_draft" = ?
    WHERE "id" = ?;
    ```

It prints:

<!-- prints: dtos.py:update -->
```text
['is_draft', 'summary'] False
```

The `UPDATE` sets `summary` and `is_draft` and leaves `title` alone. `update_instance(row)` applies the body through the row's [`patch()`](mutations.md#partial-updates-from-a-mapping-with-patch), so each sent column is validated once and written. A column a validator changes, such as a `slug` a model validator derives from `title`, is applied with the sent ones; [Partial updates from a mapping](mutations.md#partial-updates-from-a-mapping-with-patch) shows it. An empty body sends no columns, so `update_instance(row)` returns an empty set and the save sends no statement. A `null` for `summary` clears it, since the column stores `NULL`. A `null` for `title` is refused, since the column does not:

```python
--8<-- "docs/examples/dtos.py:null-title"
```

It prints:

<!-- prints: dtos.py:null-title -->
```text
ValidationError: 1 validation error for Article
title
  Input should be a valid string [type=string_type, input_value=None, input_type=NoneType]
    For further information visit https://errors.pydantic.dev/2.12/v/string_type
ArticleUpdate refused this body. To answer it as the framework's validation response, call ferro.rest.fastapi.install(app) on FastAPI, or add FerroPlugin() from ferro.rest.litestar to your Litestar app.
```

The declared `ArticleEdit` works the same way, and it is what the routes below take.

## In a route you write

A route takes the DTO class itself as its body, with no wrapper, and Ferro is registered once per app. Each app below connects Ferro in its startup and opens a session per request; the row-level security guide's [Web framework middleware](row-level-security.md#web-framework-middleware) explains why a request needs its own session.

### FastAPI

Here is the whole app. It creates articles from `ArticleCreate`, edits them through `ArticleEdit` and lists the published ones as `ArticleCard` rows:

```python
--8<-- "docs/examples/dtos_fastapi.py:app"
```

`install(app)` registers Ferro, once, last: after the routes and after any `pydantic.ValidationError` handler the app adds. A `ValidationError` handler added after it would replace Ferro's, so the app refuses to start, naming the fix. Ferro's check needs no lifespan wiring of yours: it runs when the app starts or, for a mounted app or one whose lifespan never runs, on its first request.

The requests go through `with TestClient(app) as client:`, so the app's own lifespan connects Ferro:

```python
--8<-- "docs/examples/dtos_fastapi.py:requests"
```

It prints:

<!-- prints: dtos_fastapi.py:requests -->
```text
201 {'id': 1, 'title': 'On Computable Numbers'}
200 {'id': 1, 'title': 'On Computable Numbers'}
[{'id': 1, 'title': 'On Computable Numbers'}]
```

FastAPI checks what a route returns against its return annotation, `-> list[ArticleCard]`. A reader row is already an `ArticleCard`, and Pydantic passes an instance of the annotated class through as it is, so the rows are sent as stored, with no second validation. A route with no return annotation sends them as stored too, with no response schema in the OpenAPI document. A refused body gets FastAPI's own 422, a key the class does not list and a value the model refuses alike:

```python
--8<-- "docs/examples/dtos_fastapi.py:refusals"
```

It prints:

<!-- prints: dtos_fastapi.py:refusals -->
```text
422 {
  "detail": [
    {
      "type": "extra_forbidden",
      "loc": [
        "body",
        "is_admin"
      ],
      "msg": "Extra inputs are not permitted",
      "input": true
    }
  ]
}
422 {
  "detail": [
    {
      "type": "string_type",
      "loc": [
        "body",
        "title"
      ],
      "msg": "Input should be a valid string",
      "input": 42
    }
  ]
}
```

Each answer equals the one FastAPI gives a plain Pydantic body for the same request, at `["body", "is_admin"]` and at `["body", "title"]` with the client's value as `input`. A value the model refuses that the client did not send, or any refusal of a body the route built by keyword, is a 500 that shows no value: FastAPI raises it as a `RuntimeError` naming the keys.

The OpenAPI document names the request body after the DTO:

```python
--8<-- "docs/examples/dtos_fastapi.py:openapi"
```

It prints:

<!-- prints: dtos_fastapi.py:openapi -->
```text
{'$ref': '#/components/schemas/ArticleCreate'}
```

A client generator reading the document produces an `ArticleCreate` type. The [rest reference](../api/rest.md) documents `install`.

### Litestar

Here is the same app on Litestar. It connects in `on_startup`, opens a session in an `ASGIMiddleware`, and lists `FerroPlugin()` once in `Litestar(plugins=[...])`:

```python
--8<-- "docs/examples/dtos_litestar.py:app"
```

The handlers take `data: ArticleCreate` and `data: ArticleEdit`. A body marker, `data: JSONBody[ArticleCreate]` from `litestar.params`, works the same with the plugin, and it is the form Litestar 3 requires; Litestar 2.25 already warns on a bare `data:` with a `LitestarDeprecationWarning`. An app without the plugin answers a body request with a 500 and logs, on the `ferro.rest` logger, an error naming the fix, `Litestar(..., plugins=[FerroPlugin()])`.

The requests go through `with TestClient(app=app) as client:`, so the app's startup connects Ferro:

```python
--8<-- "docs/examples/dtos_litestar.py:requests"
```

It prints:

<!-- prints: dtos_litestar.py:requests -->
```text
201 {'id': 1, 'title': 'On Computable Numbers'}
200 {'id': 1, 'title': 'On Computable Numbers'}
[{'id': 1, 'title': 'On Computable Numbers'}]
```

The reader rows a handler returns are sent as stored, with no second validation. A refused body gets Litestar's own 400:

```python
--8<-- "docs/examples/dtos_litestar.py:refusals"
```

It prints:

<!-- prints: dtos_litestar.py:refusals -->
```text
400 {
  "status_code": 400,
  "detail": "Validation failed for POST /articles",
  "extra": [
    {
      "message": "Extra inputs are not permitted",
      "key": "is_admin"
    }
  ]
}
400 {
  "status_code": 400,
  "detail": "Validation failed for POST /articles",
  "extra": [
    {
      "message": "Input should be a valid string",
      "key": "title"
    }
  ]
}
```

Each entry under `extra` equals the one Litestar writes for a plain Pydantic body, `"source"` included where Litestar adds it: for a key that starts with `data`, or shares a name with a path or query parameter. A value the model refuses that the client did not send, or any refusal of a body the handler built by keyword, is a 500 that shows no value, logged at `ERROR` on the `ferro.rest` logger.

The OpenAPI document names the request body after the DTO:

```python
--8<-- "docs/examples/dtos_litestar.py:openapi"
```

It prints:

<!-- prints: dtos_litestar.py:openapi -->
```text
{'$ref': '#/components/schemas/ArticleCreate'}
```

The [rest reference](../api/rest.md) documents `FerroPlugin`.

## When the rails end

A DTO lists its model's columns and nothing else. For a value that is not a column, write a plain Pydantic class of your own. Ferro never reads your class: a response class is filled from rows, and a request class hands Ferro a mapping.

### A response class of your own

`ArticleTeaser` sends a reading time worked out from the article's body, which no column stores. Fill it from `ArticleRead` rows.

The fetch sends the statement in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:teaser"
    ```

=== "SQL"

    ```sql
    -- dtos.py:teaser (sqlite)
    SELECT "article"."id" AS "id", "article"."title" AS "title", "article"."body" AS "body"
    FROM "article"
    WHERE TRUE;
    ```

It prints:

<!-- prints: dtos.py:teaser -->
```text
id=1 title='Notes on the Analytical Engine' reading_minutes=1
```

The reader fetches the three columns, and Python works out `reading_minutes` from `body`.

### A request class of your own

`SignUp` takes a password, which no column stores. Its column values go to the write DTO `AuthorCreate` as a mapping, and the password becomes the server value `password_hash`, hashed with the standard library's `hashlib.scrypt` and a random salt.

`save()` sends the one `INSERT` in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/dtos.py:sign-up"
    ```

=== "SQL"

    ```sql
    -- dtos.py:sign-up (sqlite)
    INSERT INTO "author" ("name", "email", "password_hash")
    VALUES (?, ?, ?)
    RETURNING "id";
    ```

It prints:

<!-- prints: dtos.py:sign-up -->
```text
3 Katherine Johnson katherine@example.com
```

The body is made by `TypeAdapter(author_create).validate_python(...)`, not built by keyword, so a name or email the model refuses stays the client's error, reported at the key the client sent.
