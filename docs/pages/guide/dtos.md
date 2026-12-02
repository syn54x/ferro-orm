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
| a column the model sends through a `@field_serializer` that takes `self` | refused: the serializer may read a column the DTO does not list | listed | listed |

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

The file holds what a type checker reads: each class's name, its fields in the lambda's order, their types, and which a write DTO requires. A read field is always present, and holds `None` only where the model's column is nullable. Every rule a field has is read from the model when the file is imported, through `column(Article, "title")`, `update_column(...)` and `config(...)`, so `max_length=120` on `Article.title` applies to `ArticleWrite.title` and changing it needs no new file. `# fmt: off` and `# ruff: noqa` keep a formatter from changing it. Commit the file, so a reviewer sees a field added to a read DTO as one line in the diff.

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

A write DTO takes a body a client sends to make a row. Each field is required or defaulted as the model declares it, and a field the DTO does not list is refused. The body below leaves `summary` out, which defaults to `None`:

```python
--8<-- "docs/examples/dtos.py:write"
```

[`Article.from_dto(body)`][ferro.Model.from_dto] builds an unsaved `Article` from exactly the listed fields, so the row gets nothing the client was not allowed to send, and `save()` writes it. The DTO already ran the model's field validators it carries, so `from_dto` does not run them again; it checks each value's type and constraints, and runs the validators the DTO left to the model on the whole row. `Article(**body.model_dump())` or `Article.create(**body.model_dump())` would run a carried validator a second time, because Ferro cannot see that a dict came from a DTO, and a validator that transforms a value, such as one that hashes a password, would apply twice. A body that sets `id`, which `ArticleWrite` does not list, is refused with the field's name:

```python
--8<-- "docs/examples/dtos.py:write-refused"
```

It prints:

<!-- prints: dtos.py:write-refused -->
```text
('id',) Extra inputs are not permitted
```

A write or update DTO runs the model's field validators over the fields it lists, and copies the model's own Pydantic settings, such as `str_strip_whitespace`, so it treats input as the model does. A field validator that takes an `info` argument may read other fields through `info.data`, which the DTO does not hold, so the DTO leaves it to the model, which runs it on the whole row; the generated class names it in a `# Leaves to Article` comment.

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

The fields come out in the order the lambda listed them, and `email` is not among them. A read DTO checks types only: a row saved before you tightened `max_length` still reads, while a value of the wrong type is refused. Its key is typed `int`, without `None`, because a saved row always has one. A serializer on a column is kept, whether it sits in the column's `Annotated` metadata or is a `@field_serializer` on the model, so the DTO sends a value the way the model does. A `@field_serializer` that takes `self` may read a column the DTO does not list, so such a column is refused in a read DTO: write the serializer as a `@staticmethod` that takes the value, or put a `PlainSerializer` in the column's `Annotated` type. Building `ArticleRead` from an article whose `author` nothing loaded raises `InstanceNotLoaded`, so a response never carries a relation holding only its key.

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

[`Model.patch`][ferro.Model.patch] applies an update to an instance. It merges the sent fields into the instance's current values, validates the whole row through the model, then sets them, and returns the names it sent:

```python
--8<-- "docs/examples/dtos.py:patch"
```

Pass the returned names to `save(only=...)` and the `UPDATE` writes only those columns. An empty patch returns an empty set, and there is nothing to save. Each sent field is held to its field's rules: its type, its constraints and its field validators. A field you did not send keeps its stored value unchecked, so a row saved before you tightened `max_length` can still be patched. Every model validator sees the whole row, so one that compares two fields runs on a partial update too. When validation fails, the instance is left as it was.

A field sent on an update DTO already ran its field validators when the DTO was built, so `patch` does not run them again; it still checks the field's type and constraints, since the DTO may have changed after it was built. A validator that transforms a value, such as one that hashes a password, then runs once whether the change comes as a DTO or as a mapping.

`patch` takes an update DTO, whose fields that were set are the ones sent, or a plain mapping of column names to values, so a job or a command patches a row the same way a route does. It refuses a name an update may not change: a relation, the primary key, a generated column, a frozen field or a name that is no column:

```python
--8<-- "docs/examples/dtos.py:patch-refused"
```

It prints:

<!-- prints: dtos.py:patch-refused -->
```text
TypeError: patch() cannot write Article.id, the primary key: patch never changes a row's key. Drop 'id' from the sent fields.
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
