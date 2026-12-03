---
description: "Declare a model's read, write and update DTOs, generate them with ferro dto sync, patch a row from an update and serve them from a route."
---

# DTOs

A DTO is a Pydantic class that says which of a model's columns cross your API: a read DTO carries a saved row out, a write DTO takes what a client may send to make a row, and an update DTO takes what a client may change. You declare them once on the model, and `ferro dto sync` writes the classes as source beside it, so a type checker and a reviewer both read them.

Serving the model itself would show every column and let a body set any of them. The DTOs on this page leave `Author.email` out of every response and every body.

This page uses one project, `blog`, whose `blog/models.py` holds an author and their articles:

=== "Assignment"

    ```python
    --8<-- "docs/examples/dtos.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/dtos_annotated.py:models"
    ```

Each model lists its DTOs in `__ferro_dtos__`. `email` is in none of them, so no DTO carries it. The sections below declare, generate and use these DTOs; each example that touches the database runs inside a session (see [Sessions](connections.md#sessions)).

## Declaring DTOs

A model declares its DTOs in one class attribute, `__ferro_dtos__`: a dict from each class name to a [`Read`][ferro.Read], [`Write`][ferro.Write] or [`Update`][ferro.Update] around a lambda that lists the columns. `Article` declares one of each:

```python
--8<-- "docs/examples/dtos.py:declaration"
```

The lambda's parameter is named after the model, as a query's is, and the tuple it returns lists the DTO's fields in the order the class will have them. `nested={"author": "AuthorRead"}` puts the forward relation `author` in `ArticleRead` as `Author`'s read DTO `AuthorRead`.

A column you list in no DTO is in no DTO, so a column you add later stays private until you list it. A model may declare several DTOs of one kind, such as an `ArticleRead` for the public and an `ArticleAdminRead` with more columns. A subclass of a model reads none of its parent's `__ferro_dtos__` and has no DTOs until it declares its own, so two models never write a class of the same name.

What a lambda may list depends on the kind:

| A listed name that is | Read | Write | Update |
| :--- | :--- | :--- | :--- |
| not a column of the model, or a retired column | refused | refused | refused |
| a generated column | listed | refused: the database computes it | refused: the database computes it |
| the primary key | listed | listed, for an upsert | refused: an update never changes a row's key |
| a `SecretStr` or `SecretBytes` column | refused: it would read as stars | listed | listed |
| a relation | refused: nest it with `nested=` | refused | refused |
| a frozen field (`Field(frozen=True)`), or a column of a model whose `model_config` sets `frozen=True` | listed | listed | refused: an update never changes it |
| a column the model sends through a `@field_serializer` that takes `self` | refused: the serializer may read a column the DTO does not list | listed, without the serializer | listed, without the serializer |

A model `Invoice` whose `number` is declared `Field(frozen=True)`, and whose `InvoiceUpdate` lists `invoice.number`, is refused when its DTOs are read:

<!-- prints: dtos.py:frozen-refused -->
```text
TypeError: Invoice.__ferro_dtos__['InvoiceUpdate'] lists invoice.number, a frozen field, which an update never changes: remove invoice.number from the Update lambda, and list it in a Write DTO to set it on a new row
```

A column of a frozen model is refused the same way, and the fix it names is to remove the column from the lambda or drop `frozen=True` from the model's `model_config`.

A refused declaration raises `TypeError` naming the DTO, the column and the fix, when [`Model.dtos`][ferro.Model.dtos] reads it and when `ferro dto sync` does. Both read the declaration through the same function, so they cannot disagree. `Model.dtos()` returns every DTO with its kind and columns as data, for a library that renders them for a framework Ferro has no generator for.

## Generating the classes

`ferro dto sync` imports the models the [project configuration](../reference/configuration.md) names and writes one file beside each models module that declares a DTO:

```bash
ferro dto sync
```

It prints the file it wrote:

<!-- prints: dtos.py:sync -->
```text
Wrote blog/models_dtos.py
```

This is `blog/models_dtos.py` as sync writes it:

```python
--8<-- "docs/examples/dtos.py:generated"
```

The file holds what a type checker reads: each class's name, its fields in the lambda's order, their types, and which a write DTO requires. Each type is printed as the model spells it, a `type` alias by its name, which the file imports from the models module. Only the top of a type changes: a read DTO's key drops `None`, an update field gains `| None`, and a nested relation names its read DTO. A read field is always present, and holds `None` only where the model's column is nullable.

The type a field checks is never printed. It is taken from the model when the file is imported, through `column(Article, "title")`, `update_column(...)`, `read_column(...)` and `config(...)`, so `max_length=120` on `Article.title` applies to `ArticleWrite.title`, and changing it, or the body of a `type` alias a column names, needs no new file. `# fmt: off` and `# ruff: noqa` keep a formatter from changing it. Commit the file, so a reviewer sees a field added to a read DTO as one line in the diff.

`ferro dto check` writes nothing and exits 3 when sync would change a file, so CI catches a file someone forgot to regenerate. With every file current it prints:

<!-- prints: dtos.py:check -->
```text
ok: every DTO file is what sync writes
```

If you take `summary` out of `ArticleUpdate` and do not run sync, check names the file and exits 3:

<!-- prints: dtos.py:stale -->
```text
blog/models_dtos.py is stale: its models' DTOs changed since it was written; run `ferro dto sync`
```

The `require_current(...)` call ahead of the file's imports holds a fingerprint of the declarations it was written from. Importing the stale file is refused there, before it imports a model or builds a class, so an old class never serves a request, even after its model or one of its columns was renamed:

<!-- prints: dtos.py:stale-import -->
```text
ImportError: blog/models_dtos.py is stale: the DTOs declared in blog.models (on Article, Author) changed since it was written; run `ferro dto sync` to write it again
```

Check also reports a file edited by hand, a missing file, and a file left over for a module that declares no DTO any more, which sync removes. The [CLI reference](../reference/cli.md#ferro-dto-sync) lists both commands' behaviour and exit codes.

## The three kinds

The examples below import the generated classes from `blog.models_dtos`.

### Write DTOs

A write DTO takes a body a client sends to make a row. Each field is required or defaulted as the model declares it, and a field the DTO does not list is refused. [`Model.from_dto`][ferro.Model.from_dto] builds the unsaved row from the body, and `save()` writes it. The body below leaves `summary` out, which defaults to `None`:

```python
--8<-- "docs/examples/dtos.py:write"
```

`from_dto` reads the fields the client set and refuses one the DTO does not list, such as a field a subclass of it adds, so the row gets nothing the client was not allowed to send. It reads the values the body holds, never a dump: a nested model is handed over as the instance it is, and a `Json[...]` or `Base64Bytes` value is written back as the text its type takes, so the DTO's own alias and output settings never reach the row, which no single `model_dump(...)` call does for every body. It takes this model's own write DTOs: another model's, a read or an update DTO is refused, naming what to pass. A body that sets `id`, which `ArticleWrite` does not list, is refused with the field's name:

```python
--8<-- "docs/examples/dtos.py:write-refused"
```

It prints:

<!-- prints: dtos.py:write-refused -->
```text
('id',) Extra inputs are not permitted
```

A write or update DTO checks what the column's type checks: the type, the constraints its column declares (`max_length=120`, a bound in its `Annotated` type) and every validator written in the type, plus a null for a column that is not nullable and a field it does not list. It copies the model's own Pydantic settings, such as `str_strip_whitespace`, so a setting the model applies to input applies to the body too.

A model holds two kinds of validator, and they run in different places:

- A validator written in a type, such as a `BeforeValidator` in the column's `Annotated` metadata, inside a `type` alias, under `| None` or on a container's item, is part of the type. It runs wherever the type is used: on the DTO, and again on the model that builds the row.
- A validator on the model class, a `@field_validator` or a `@model_validator`, is a rule of the row. It runs on the model alone, once, when `Article(...)` or `create()` builds the row, or when `patch()` validates it, so a validator that hashes a password applies once. A `@model_validator` sees every column; in a patch a `@field_validator` runs only on a column the patch sends, as [Patching a row](#patching-a-row) explains.

`Article.tags` holds a validator in its type that takes a comma-separated string and stores a list:

=== "Assignment"

    ```python
    --8<-- "docs/examples/dtos.py:split-tags"
    --8<-- "docs/examples/dtos.py:tags"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/dtos_annotated.py:split-tags"
    --8<-- "docs/examples/dtos_annotated.py:tags"
    ```

`ArticleWrite.tags` runs `split_tags`, so a body that sends `"engines,history"` reaches the model as a list, and the class's JSON schema shows the string input that `json_schema_input_type` declares:

```python
--8<-- "docs/examples/dtos.py:input-type"
```

A validator in the type runs on the DTO, so the body already holds its output. `from_dto` and `patch` check that output reads back unchanged before the model sees it: the body's own class validates the values it holds once more, and each must come back as it is. A validator that gives the same result when it runs on its own output, such as `split_tags` or `str.strip`, passes. One that does not, such as appending `"!"`, would store its output changed a second time, so it is refused, naming two fixes:

=== "Assignment"

    ```python
    --8<-- "docs/examples/dtos.py:twice"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/dtos_annotated.py:twice"
    ```

It prints:

<!-- prints: dtos.py:twice -->
```text
TypeError: Note.from_dto() cannot read NoteWrite.text: the str it holds comes back changed when its own type validates it again, so the row would hold a value the body does not. Make the validator in the column's type return its own output unchanged, or move the rule to a @field_validator on Note, which runs once, on the model.
hi!
hi!
```

Each fix stores `hi!`, as the model alone does. A validator written in a type therefore runs three times on the way to a row through a DTO (on the DTO, in the check and on the model), which costs nothing for one that returns its own output unchanged. The check happens when a request sends the column, not at `ferro dto sync`, which has no value to try.

A validator written in a column's type that takes `info` is refused at `ferro dto sync` for a write or update DTO: the DTO validates the column without the row's other columns, so `info.data` is not the row. Move a rule over other columns to a `@model_validator`, or drop the `info` parameter if the validator does not need it. The refusal reads the validator's signature, so one that reads only `info.context` is refused too.

A DTO runs no validator of the model class, so it cannot take an input that only such a validator accepts. A `@field_validator` that declares `json_schema_input_type` over a column a write or update DTO lists is refused, naming the fix, which is to move the validator into the column's type:

=== "Assignment"

    ```python
    --8<-- "docs/examples/dtos.py:decorator-refused"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/dtos_annotated.py:decorator-refused"
    ```

It prints:

<!-- prints: dtos.py:decorator-refused -->
```text
TypeError: Draft.tags: Draft.split declares the input it takes (json_schema_input_type), and a write or update DTO runs no validator of the model class, so it would refuse that input; move the validator into the column's type, as `tags: Annotated[<type>, BeforeValidator(<function>, json_schema_input_type=<input type>)]`
```

### Read DTOs

A read DTO is built from a saved instance, and its nested relation from the related instance, so load the relation with `include()` first:

```python
--8<-- "docs/examples/dtos.py:read"
```

It prints:

<!-- prints: dtos.py:read -->
```text
{"id":1,"title":"Notes on the Engine","summary":null,"author":{"id":1,"name":"Ada Lovelace"}}
```

The fields come out in the order the lambda listed them, and `email` is not among them. A read DTO checks types only: a row saved before you tightened `max_length` still reads, while a value of the wrong type is refused. Every constraint and validator in the column's type is left behind, wherever it sits; one inside a `type` alias that refers to itself, or inside an alias whose parameter is left to its default, cannot be left behind, so sync refuses the column and names the fix: spell the type out on the field. Its key is typed `int`, without `None`, because a saved row always has one. A serializer on a column is kept, whether it sits in the column's `Annotated` metadata or is a `@field_serializer` on the model, so the DTO sends a value the way the model does. Metadata that both validates and serializes, such as the encoder inside `Base64Bytes`, keeps how it sends a value and leaves behind how it reads one, since the stored value is already decoded. A read field keeps the column's output settings too: a column declared `Field(exclude=True)` is read but not sent, and one with a `serialization_alias` is sent under it when you dump by alias. A `@field_serializer` that takes `self` may read a column the DTO does not list, so such a column is refused in a read DTO: write the serializer as a `@staticmethod` that takes the value, or put a `PlainSerializer` in the column's `Annotated` type. Building `ArticleRead` from an article whose `author` nothing loaded raises `InstanceNotLoaded`, so a response never carries a relation holding only its key.

### Update DTOs

An update DTO takes what a client may change. Every field is optional: a field the client leaves out is unchanged, and a null clears a nullable column. A null for a column that is not nullable is refused, with a validation error rather than a database error:

```python
--8<-- "docs/examples/dtos.py:update"
```

It prints:

<!-- prints: dtos.py:update -->
```text
1 validation error for ArticleUpdate
title
  Input should not be null: the column is not nullable, so leave the field out to keep its value [type=null_refused, input_value=None, input_type=NoneType]
```

`body.title` reads `None` because `title` was not sent, and `model_fields_set` is what tells the two apart. A type checker sees every update field as nullable, so your code handles a field that was not sent. A column that may be set when a row is made and never changed is one you list in a write DTO and in no update DTO.

## Patching a row

[`Model.patch`][ferro.Model.patch] applies an update to an instance. It validates each sent field, runs the model's rules on the row the sent fields make, then sets them, and returns the names it sent:

```python
--8<-- "docs/examples/dtos.py:patch"
```

Pass the returned names to `save(only=...)` and the `UPDATE` writes only those columns. An empty patch returns an empty set, and there is nothing to save. When validation fails, the instance is left as it was. A patch validates by three rules:

- **Each sent field once.** Its type, its constraints, the validators written in its type and its `@field_validator`s run as they do when you assign the field, with `info.data` holding the rest of the row. A validator written in a column's type has already run on the update DTO, and one that does not return its own output unchanged is refused, as [the write DTO section](#write-dtos) shows.
- **The model's rules once.** Every `@model_validator` runs on the row the sent fields make with the stored ones.
- **No unsent column.** A row saved before you tightened a rule, such as a `title` longer than a new `max_length`, stays patchable: a patch that leaves `title` alone does not check it, and one that sends `title` holds it to the new rule.

A rule over two columns therefore belongs in a `@model_validator`. As a `@field_validator` on `ends` that reads `starts` from `info.data`, it runs only when a patch sends `ends`, so `trip.patch({"starts": 50})` on a trip with `starts=3, ends=10` passes; Pydantic's own validated assignment has the same gap. As a model validator, the same patch is refused:

=== "Assignment"

    ```python
    --8<-- "docs/examples/dtos.py:cross-field"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/dtos_annotated.py:cross-field"
    ```

It prints:

<!-- prints: dtos.py:cross-field -->
```text
by a field validator: starts=50, ends=10
by a model validator: ends must be after starts
```

A model validator in a patch sees the row the sent fields make, with three details that differ from the constructor or from Pydantic's own validated assignment:

- A `mode="wrap"` model validator gets the row as a dict, as the constructor gives it, where Pydantic's own assignment passes the old instance.
- A `mode="before"` model validator gets the stored values of the unsent columns and the sent values as they came. An edit it makes to an unsent column is dropped, since the patch writes only the sent fields.
- A generated column the patch makes stale, because the patch sends one of its inputs, reads as `None`, as the instance holds it until the save reads it back. A `@field_validator` reading a later sent field from `info.data` sees that field's stored value, as assignment gives it.

A value a validator derives from another column, such as `ends` set to `starts + 10` in a `@model_validator`, is not recomputed when `patch`, an assignment or a query's `update()` changes `starts` alone: only the sent columns are written. Declare a value the database should keep in step as a generated column, `Field(generated=...)`, which the database computes from its inputs on every write.

`patch` takes an update DTO, whose fields that were set are the ones sent, or a plain mapping of column names to values, so a job or a command patches a row the same way a route does. It refuses a name an update may not change: a relation, the primary key, a generated column, a frozen field or a name that is no column:

```python
--8<-- "docs/examples/dtos.py:patch-refused"
```

It prints:

<!-- prints: dtos.py:patch-refused -->
```text
TypeError: patch() cannot write Article.id, the primary key: patch never changes a row's key. Drop 'id' from the sent fields.
```

A validator's refusal is raised by the constructor, `create()` or `patch()` inside your route, after the framework has accepted the body, as a `pydantic.ValidationError`. Map it to a 422 response in one exception handler, so a rule the model holds answers the client the way a malformed body does:

```python {test=compile reason="needs FastAPI"}
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

app = FastAPI()


@app.exception_handler(ValidationError)
async def unprocessable(request: Request, error: ValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": error.errors(include_url=False)})
```

## A DTO in a hand-written route

A generated class is an ordinary Pydantic model, so it goes in a route's signature as it is, and your framework validates the body against it. This route function takes the article's key and an `ArticleUpdate`, patches the row and returns an `ArticleRead`; a framework would call it with the parsed path and body, inside a session it opens for the request:

```python
--8<-- "docs/examples/dtos.py:route"
```

It prints:

<!-- prints: dtos.py:route -->
```text
{"id":1,"title":"Notes on the Analytical Engine","summary":"A first look.","author":{"id":1,"name":"Ada Lovelace"}}
```

The route changed only the title, and the summary the earlier patch set is still there. A type checker knows each field's type in `body` and in the returned `ArticleRead`, so the route needs no ignore comment.

## See also

- [Read, Write and Update](../api/dtos.md): the reference for the three declarations
- [`Model.dtos`][ferro.Model.dtos] and [`Model.patch`][ferro.Model.patch] in the [`Model`](../api/model.md) reference
- [CLI](../reference/cli.md#ferro-dto-sync): `ferro dto sync` and `ferro dto check`
- [Relationships](relationships.md): forward relations and loading them with `include()`
