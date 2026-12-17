---
description: "Declare a table as a Ferro model and add keys, constraints, indexes, defaults and column types with Field()."
---

# Models and fields

A model is a Python class that declares one database table: each annotated attribute is a column, and [`Field()`](../api/fields.md#ferro.Field) adds the database options. This page builds one product catalog and adds a feature in each section. Here is the whole `Product` model, created in an in-memory SQLite database and saved once:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:program"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:program"
    ```

Run it with `asyncio.run(main())`. The database assigns `id`, and `status` takes its default. `create_tables()` returns the statements it ran; this is the table it created:

```sql
--8<-- "docs/examples/models_and_fields.py:product-table"
```

Columns are written in name order, and every annotation that does not allow `None` is `NOT NULL`. The rest of this page takes the model apart one feature at a time. Each later example runs inside the session the first one opens; see [Sessions](connections.md#sessions).

Every Ferro model is also a [Pydantic](https://docs.pydantic.dev/latest/) `BaseModel`, so `model_dump()`, `model_dump_json()`, validators and `model_config` work as they do in Pydantic.

## Declaration styles

`Field()` takes the database options (`primary_key`, `unique`, `index`, `db_type`) and Pydantic's validation options (`max_length`, `ge`, `pattern`) in one call. The two tabs above attach it in the two ways Ferro accepts, and they create the same schema:

- **Assignment** puts `Field(...)` on the right of `=`, the classic Pydantic style.
- **Annotated** puts it inside `typing.Annotated[...]` and keeps the default as the assigned value, so a type checker sees the default.

Pick one style per project. Every example in these docs shows both, in tabs. A foreign-key column is a field like any other, `author_id: int = Field(foreign_key=Author)` or `author_id: Annotated[int, Field(foreign_key=Author)]`, and a relation such as `author: Relation[Author] = Forward("author_id")` is always an assignment, the same in both tabs; see [Relationships](relationships.md).

## Field types

Ferro chooses each column's type from the annotation. The table lists what the create pass writes for each annotation, on each database:

--8<-- "docs/includes/field-types.md:annotations"

The table is generated from the code that chooses the type, so it matches the schema Ferro creates. A few rows need a sentence more:

- An annotation that allows `None`, such as `int | None`, drops `NOT NULL` and keeps the type.
- `datetime` is `timestamp with time zone` on PostgreSQL. For a column without a time zone, declare `db_type="timestamp"`.
- A `UUID` column is declared `CHAR(32)` on SQLite, and the value Ferro stores in it is the 36-character hyphenated string. SQLite does not enforce a declared length.
- A JSON-family field, `dict`, `list`, `tuple`, `set` or a nested Pydantic model, is `jsonb` on PostgreSQL and `JSON` on SQLite. See [JSON storage](#json-storage-json-and-jsonb).

### Column type overrides with `db_type`

When you want a different column type for a field, for example a length limit of `varchar(200)` instead of unbounded `varchar`, pass a `db_type` token:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:db-type"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:db-type"
    ```

The column becomes:

```sql
--8<-- "docs/examples/models_and_fields.py:name-column"
```

`max_length=200` is the Pydantic check that rejects a longer name before it reaches the database; `db_type` sets only the column. Build `varchar(n)` with [`ferro.varchar`](../api/fields.md#ferro.varchar) rather than the string `"varchar(200)"`, so a type checker sees a token it knows. These are the tokens and what each writes:

--8<-- "docs/includes/field-types.md:db-type-tokens"

Ferro checks the token against the annotation when the class is defined, so `x: int = Field(db_type="uuid")` raises `TypeError` when the class is defined, not at the first query.

### Enums

An `enum.Enum` field stores the enum's values. `Product.status` is a `StrEnum` with a default:

```python
--8<-- "docs/examples/models_and_fields.py:enum"
```

On SQLite the column is `varchar(n)`, sized to the longest value (`retired`, 7 characters):

```sql
--8<-- "docs/examples/models_and_fields.py:status-column"
```

On PostgreSQL the column uses a native enum type named after the class, `status`, which every migration strategy creates before the table: [auto-migrate](schema/auto-migrate.md), [migrations](schema/migrations.md) and the [Alembic bridge](schema/alembic.md). Either way the database holds the value, not the member name:

```python
--8<-- "docs/examples/models_and_fields.py:enum-value"
```

The row reads back `"active"`, the value of `Status.ACTIVE`. To keep a closed set of values in a plain column with a `CHECK` constraint instead, declare `Field(db_type="text", db_check=True)`; the constraint is named `ck_<table>_<column>`.

### JSON storage: `json` and `jsonb`

A `dict`, a `list` or a nested Pydantic model is stored as one JSON document. `Product` has three: two plain collections and a nested `Dimensions` model, declared in the first example:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:json"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:json"
    ```

Each column is `jsonb` on PostgreSQL and `JSON` on SQLite, and a value reads back equal to the one saved. A nested model, a `set`, a `tuple`, a `datetime` or a `UUID` inside the document reads back as the type you declared, validated the way the constructor validates it, so `stored.dimensions` is a `Dimensions`, not a `dict`. A nested model is stored under its field names, whatever aliases it declares:

```python
--8<-- "docs/examples/models_and_fields.py:json-round-trip"
```

A union with a JSON-family member, such as `int | Dimensions` or `list[str] | str`, is one JSON column too, whichever member comes first, and each value reads back as the type it was saved as. A union of types stored as different columns, such as `float | int` or `str | int`, raises `TypeError` when the class is defined: declare one of the types. `X | None` is the nullable column of `X`.

`jsonb` is binary storage that PostgreSQL can index and compare, and it is the type PostgreSQL recommends. It does not keep the text you wrote: keys come back sorted, a duplicate key keeps its last value, and whitespace is dropped. Python's `==` ignores dict key order, so the assertions above hold. If you iterate the keys and need their insertion order, or need the stored text byte for byte, declare `db_type="json"` on that field. `db_type="jsonb"` on a field outside the JSON family, such as an `int`, raises `TypeError` when the class is defined.

On SQLite both tokens store plain JSON text, so switching between them changes nothing there. On PostgreSQL the switch is a declaration edit: with [`migrate_updates`](schema/auto-migrate.md) on, the pass runs one `ALTER TABLE ... TYPE ... USING ...` and existing values survive the cast. A [migration](schema/migrations.md) and the [Alembic bridge](schema/alembic.md) write the same statement.

A filter compares a JSON column as a whole value. The query builder has no containment or path operators (`@>`, `->`, `#>>`) and declares no GIN index. To change some keys of a stored object on PostgreSQL, use `.merge()` in a [recipe update](mutations.md#expression-updates).

!!! note "Changed in 0.15"
    Before 0.15, a `dict` or `list` field without `db_type` created a plain `json` column on PostgreSQL. Read [Upgrading to 0.15](../upgrading.md#upgrading-to-015) before you connect such a database with `migrate_updates`.

#### Serializers on a nested model

A write stores a nested model as Pydantic dumps it, and a fetch validates that document, so the row has to hold what the instance holds. A serializer written for showing a value, such as one that masks a card number, would otherwise put the mask in the row. Import the serializer from `ferro` in place of `pydantic` and pass `skip_on_save=True`, and Ferro leaves it out of what it stores:

=== "Assignment"

    ```python
    --8<-- "docs/examples/nested_serializers.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/nested_serializers_annotated.py:models"
    ```

Every other dump still masks the number:

```python
--8<-- "docs/examples/nested_serializers.py:round-trip"
```

<!-- prints: nested_serializers.py:round-trip -->
```text
{'number': '****1111'}
```

The row holds `{"number": "4111111111111111"}`, stored as a `str` field with no serializer would be, and a fetch returns it:

```python
--8<-- "docs/examples/nested_serializers.py:fetched"
```

<!-- prints: nested_serializers.py:fetched -->
```text
4111111111111111
```

`ferro` exports [`field_serializer`](../api/fields.md#ferro.field_serializer), [`model_serializer`](../api/fields.md#ferro.model_serializer), [`PlainSerializer`](../api/fields.md#ferro.PlainSerializer) and [`WrapSerializer`](../api/fields.md#ferro.WrapSerializer). Each takes what Pydantic's takes plus `skip_on_save`, and the function under it is written as for Pydantic. It works inside a `list` or a `dict` of nested models, and on a field of the Ferro model itself.

Without `skip_on_save=True`, a write that would store a changed value is refused before any statement is sent. The same card with `pydantic.field_serializer`:

```python
--8<-- "docs/examples/nested_serializers.py:refused"
```

<!-- prints: nested_serializers.py:refused -->
```text
DataError: Shelf.card would not read back as it was saved: number in the stored JSON does not read back as the value the instance holds. If a serializer changes the value, import it from ferro in place of pydantic and pass skip_on_save=True. If a validator changes or rejects the value it is given, import it from ferro in place of pydantic and pass skip_on_load=True. The nested model must read back what it dumps.
```

The error names the field that differs and never its value, so a masked number does not reach a log through it. `save()`, `bulk_create()` and `update()` all make the check. A serializer whose output reads back equal, such as one that writes a `Decimal` as text, needs no keyword.

Two declarations have no stored form, and a write that would lose their value is refused the same way. A nested field declared `Field(exclude=True)` is left out of the document: take `exclude=True` off the stored model and leave the field out of your response model. A `SecretStr` or `SecretBytes` inside a nested model dumps as its mask: declare the secret as a column of its own on the Ferro model, where the real value is stored, or type the nested field `str`.

#### Validators on a nested model

A fetch builds a nested model by validating the stored document as JSON, as `model_validate_json` does, so the model's validators run again on a value they have already processed, and a strict field reads back from its JSON text. Most validators are safe to run twice: a strip, a lower-casing, a range check. One that is not, such as a validator that hashes a pin, is imported from `ferro` in place of `pydantic` and passed `skip_on_load=True`:

=== "Assignment"

    ```python
    --8<-- "docs/examples/nested_validators.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/nested_validators_annotated.py:models"
    ```

The validator runs once, when the account is built:

```python
--8<-- "docs/examples/nested_validators.py:round-trip"
```

<!-- prints: nested_validators.py:round-trip -->
```text
7110eda4
```

A fetch leaves it out, so the pin comes back as it was saved. `Account(pin=...)`, `Account.model_validate(...)` and a request body still run it:

```python
--8<-- "docs/examples/nested_validators.py:fetched"
```

<!-- prints: nested_validators.py:fetched -->
```text
7110eda4
```

`ferro` exports six validators. Each takes what Pydantic's takes plus `skip_on_load`, and the function under it is written as for Pydantic:

| Wrapper | Spelling | On a load |
| --- | --- | --- |
| [`field_validator`](../api/fields.md#ferro.field_validator) | `@field_validator("pin", skip_on_load=True)` over a `@classmethod`, in any `mode` | `after` and `before` are passed over, `wrap` runs its handler alone, `plain` lets the declared type validate |
| [`model_validator`](../api/fields.md#ferro.model_validator) | `@model_validator(mode="after", skip_on_load=True)` | `after` and `before` are passed over, `wrap` runs its handler alone |
| [`BeforeValidator`](../api/fields.md#ferro.BeforeValidator) | `Annotated[str, BeforeValidator(fn, skip_on_load=True)]` | the stored value goes to the declared type unchanged |
| [`AfterValidator`](../api/fields.md#ferro.AfterValidator) | `Annotated[str, AfterValidator(fn, skip_on_load=True)]` | the value is kept as the declared type validated it |
| [`PlainValidator`](../api/fields.md#ferro.PlainValidator) | `Annotated[int, PlainValidator(fn, skip_on_load=True)]` | the declared type validates |
| [`WrapValidator`](../api/fields.md#ferro.WrapValidator) | `Annotated[str, WrapValidator(fn, skip_on_load=True)]` | the handler runs alone |

One nested model can use all six:

```python
--8<-- "docs/examples/nested_validators.py:six-wrappers"
```

It works inside a `list` or a `dict` of nested models, in `Account | None` and in a model nested in another. On the Ferro model's own fields a fetch runs no validator, so the keyword changes nothing there.

Without `skip_on_load=True` the validator runs on every fetch. A write whose value it would change or reject on the way back is refused before any statement is sent. The same account with `pydantic.field_validator`:

```python
--8<-- "docs/examples/nested_validators.py:refused"
```

<!-- prints: nested_validators.py:refused -->
```text
DataError: OldWallet.account would not read back as it was saved: pin in the stored JSON does not read back as the value the instance holds. If a serializer changes the value, import it from ferro in place of pydantic and pass skip_on_save=True. If a validator changes or rejects the value it is given, import it from ferro in place of pydantic and pass skip_on_load=True. The nested model must read back what it dumps.
```

A row saved by a release without `skip_on_load`, from an instance that had been fetched, may already hold a value validated twice, such as the hash of a hash. Ferro can neither detect nor repair such a row.

### Encoded fields

A field typed `Base64Bytes`, `Base64Str` or their URL-safe twins, or annotated with Pydantic's `EncodedBytes` or `EncodedStr`, is a text column. Ferro stores what Pydantic dumps, the encoded text, and decodes it on fetch. A `Base64Bytes` field built from `"aGk="` holds `b"hi"`, stores `aGk=` and fetches as `b"hi"` again.

A filter or `update()` literal is compared with the stored text, so give it encoded, as you give the constructor its argument. For a model `Note` with `body: Base64Bytes`, `Note.where(lambda note: note.body == "aGk=")` finds the note above, and `note.body == b"hi"` does not.

## Primary keys

### Auto-increment

An integer primary key is generated by the database. Declare it `int | None` with a default of `None`, so an instance can exist before it is saved:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:primary-key"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:primary-key"
    ```

It is `integer PRIMARY KEY AUTOINCREMENT` on SQLite and `serial PRIMARY KEY` on PostgreSQL. `save()` writes the generated value back onto the instance:

```python
--8<-- "docs/examples/models_and_fields.py:save"
```

The second product gets `id` 2. For an integer key that you assign yourself, pass `Field(primary_key=True, autoincrement=False)`.

### Natural keys

A column that already identifies the row, such as a category code, can be the primary key. `Category` uses its `code`:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:category"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:category"
    ```

The key is a plain `varchar` primary key, and you pass it on create: `Category.create(code="lighting", title="Lighting")`. `__ferro_table__` names the table; see [Custom table names](#custom-table-names).

`Model[str]` states the key's type once, because a type checker cannot see which field `primary_key=True` marks. With it stated, [`pk`][ferro.Model.pk] is typed `str`:

```python
--8<-- "docs/examples/models_and_fields.py:category-pk"
```

A key named `id` needs no statement: `pk` takes its type from the `id` field. If the key has another name and you state nothing, `pk` returns the same value and a type checker reads it as `Any`. A stated type that differs from the key's declaration is a `TypeError` when the class is defined. So is a model that states nothing while its key has another name and a second field is named `id`, since a type checker would read `pk` as that field's type.

### UUID primary keys

A `UUID` key is generated in Python, by a `default_factory`, before the row is written. `Order` uses `uuid.uuid4`:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:order"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:order"
    ```

On SQLite the column is declared `CHAR(32)`:

```sql
--8<-- "docs/examples/models_and_fields.py:order-ddl"
```

The value in it is the 36-character hyphenated string, as a raw query shows:

```python
--8<-- "docs/examples/models_and_fields.py:uuid-value"
```

On PostgreSQL the column is a native `uuid`.

## Uniques and indexes

### Single-column uniques

`unique=True` on a field adds a unique index named `uq_<table>_<column>`. `Product.sku` has one:

```sql
--8<-- "docs/examples/models_and_fields.py:sku-unique"
```

`index=True` adds a plain index the same way, named `idx_<table>_<column>`.

Postgres limits a name to 63 bytes, so Ferro cuts a longer index, unique, foreign-key or check name to 63 bytes, keeping its `_idx`, `_uq`, `_fk` or `_ck` ending. Two derived names that come out equal, after the cut or not, would leave one artifact unbuilt, so they raise `TypeError` before any table is created: two on one table when the model is defined, and two index names on different tables when you connect. The message names both fields or tables and the rename that fixes it, such as a shorter `__ferro_table__` with `__ferro_renamed_from__` naming the old one.

### Composite uniques

When a row must be unique across several columns together, declare the `ClassVar` `__ferro_composite_uniques__`. A product name must be unique within its category:

```python
--8<-- "docs/examples/models_and_fields.py:composite-uniques"
```

The index is named after the table and its columns, in order:

```sql
--8<-- "docs/examples/models_and_fields.py:composite-unique-ddl"
```

A second desk lamp in the lighting category fails on that index:

```python
--8<-- "docs/examples/models_and_fields.py:composite-unique-violation"
```

The error is a `UniqueViolationError`; SQLite's message names the two columns.

- Each inner tuple lists column names. A foreign-key column is listed by the name you declared, such as `author_id`; a relation name is not a column.
- Declare several tuples for several independent composite uniques.
- An unknown column name raises when the class is defined.

SQL `UNIQUE` treats `NULL` values as distinct, so a nullable column in a composite unique lets through rows that differ only by `NULL`. Declare the columns without `None` when you need at most one row per combination.

### Composite indexes

For a non-unique index over several columns, such as a common filter on `status` sorted by `created_at`, declare `__ferro_composite_indexes__` in the same shape:

```python
--8<-- "docs/examples/models_and_fields.py:composite-indexes"
```

It creates:

```sql
--8<-- "docs/examples/models_and_fields.py:composite-index-ddl"
```

Each tuple names at least two columns, in the order the index uses them, which matters because a query can use the index for any leading run of its columns. For one column, use `Field(index=True)`. If the same ordered tuple is also a composite unique, Ferro emits a `UserWarning` and drops the index, since the unique index already covers it.

Both `ClassVar`s reach [migrations](schema/migrations.md) and [Alembic autogenerate](schema/alembic.md) as the same `UniqueConstraint` and `Index` names.

### Table checks

When a rule spans several columns of one row, declare a table check: a named predicate in the `ClassVar` `__ferro_checks__`. A payment carries a card token or a bank account, never both:

=== "Assignment"

    ```python
    --8<-- "docs/examples/table_checks.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/table_checks_annotated.py:models"
    ```

Each entry is `Check(suffix, predicate)`. Ferro names the constraint `ck_<table>_<suffix>` and writes it inside `CREATE TABLE`, on both databases:

```sql
--8<-- "docs/examples/table_checks.py:ddl"
```

The predicate is a lambda written like a [`where()`](queries.md) filter, with its parameter named after the model in lowercase (`payment` for `Payment`). It accepts comparisons, `== None` and `!= None` (on a forward relation or its foreign-key column too), `&`, `|`, `~`, `.in_()`, `.like()`, and column-to-column comparisons. Values are written into the `CHECK` as literals, not bound as parameters. Relation traversal, `.exists()`, aggregates and variables from the enclosing scope raise when the class is defined.

A row that breaks the check raises `CheckViolationError`, whose message names the constraint:

```python
--8<-- "docs/examples/table_checks.py:violation"
```

On PostgreSQL the error also sets `exc.constraint` to `ck_payment_at_most_one_method`.

- A suffix is a lowercase identifier (`[a-z][a-z0-9_]*`), unique within the model, and must not collide with a column check's name (`ck_<table>_<column>`).
- An unknown column, a repeated suffix or an unsupported predicate raises when the class is defined.
- [Auto-migrate](schema/auto-migrate.md) explains how checks reconcile on a table that already exists, and [SQLite table rebuilds](schema/migrations.md#sqlite-table-rebuilds) how a migration changes one on SQLite.

For a closed set of values in a single column, use `Field(db_check=True)` instead; see [Enums](#enums).

#### Functions in a check

Either side of a comparison can call a function from [`ferro.fn`](../api/fields.md#ferro.fn), the same functions a [generated column](#generated-columns) uses. A refund is held to 500.00 in either direction, with its amount in cents. The SQLite and PostgreSQL tabs show the table it creates:

=== "Assignment"

    ```python
    --8<-- "docs/examples/generated_columns.py:check-model"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/generated_columns_annotated.py:check-model"
    ```

=== "SQLite"

    ```sql
    -- generated_columns.py:check-ddl (sqlite)
    CREATE TABLE IF NOT EXISTS "refund" (
      "amount_minor" integer NOT NULL,
      "id" integer NOT NULL PRIMARY KEY AUTOINCREMENT,
      CONSTRAINT "ck_refund_within_limit" CHECK (CASE WHEN NOT (typeof(abs("amount_minor")) IN ('integer', 'null')) THEN abs(-9223372036854775807 - 1) ELSE (abs("amount_minor") <= 50000) END)
    );
    ```

=== "PostgreSQL"

    ```sql
    -- generated_columns.py:check-ddl (postgres)
    CREATE TABLE IF NOT EXISTS "refund" (
      "amount_minor" integer NOT NULL,
      "id" serial PRIMARY KEY NOT NULL,
      CONSTRAINT "ck_refund_within_limit" CHECK ((abs(CAST("amount_minor" AS bigint)) <= 50000))
    );
    ```

`fn.abs` becomes the database's `abs()`. On PostgreSQL the column is cast to `bigint` first, as integer arithmetic in a [generated column](#generated-columns) is. On SQLite the comparison sits inside a guard, because `abs` of the smallest `bigint` overflows (see [value parity](#value-parity)).

Python's own `abs()` inside a predicate raises when the class is defined; write `fn.abs`. A function call in a check follows the [value parity](#value-parity) rules of a generated column.

## Generated columns

A generated column is one the database computes from other columns of the same row, on every write. Whether you want one, or Pydantic's [`computed_field`](https://docs.pydantic.dev/latest/concepts/fields/#the-computed_field-decorator), depends on who needs the value:

- **Only your Python code reads it**, say a label you print: use `computed_field`. It is a property, computed on each access, and it never reaches the table.
- **The database needs it too**, to filter on, to index, or for a report or another service that reads the table: use a generated column. The value is stored in the row, so SQL sees it like any other column.

A bank transaction stores its amount in minor units (cents), negative for money out. Its direction, `-1` or `1`, is the sign of that amount, and the database works it out:

=== "Assignment"

    ```python
    --8<-- "docs/examples/generated_columns.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/generated_columns_annotated.py:models"
    ```

`generated=` takes a lambda written like a [`where()`](queries.md) filter, with its parameter named after the model, that returns a value instead of a condition. `fn.sign` is one of the database functions in `ferro.fn`. Ferro writes the expression into `CREATE TABLE`:

=== "SQLite"

    ```sql
    --8<-- "docs/examples/generated_columns.py:ddl-sqlite"
    ```

=== "PostgreSQL"

    ```sql
    --8<-- "docs/examples/generated_columns.py:ddl-postgres"
    ```

The column is always `STORED`: the database computes it when the row is written, not when it is read, so it can carry an index (`index=True` and `unique=True` work as on any column). The annotation decides nullability, as for every field: `int` is `NOT NULL`, `int | None` allows `NULL`. A generated column has no `DEFAULT`, and it cannot also take `primary_key=`, `autoincrement=`, `default=` or `db_check=`.

The two dialects differ in how they keep an overflow from storing different values. PostgreSQL computes integer arithmetic at 64 bits, so a column narrower than `bigint` is cast up first. SQLite carries Ferro's own guard, `_ferro_range_direction`, which holds the value to PostgreSQL's `integer` range. A value that does not fit raises `DataError` naming the column, on both databases.

### Reading the value

The database is the only place the value is computed, so an instance holds what the database last stored, or `None` while that is unknown.

The two saves send the statements in the SQL tab; on PostgreSQL only the placeholders differ:

=== "Python"

    ```python
    --8<-- "docs/examples/generated_columns.py:lifecycle"
    ```

=== "SQL"

    ```sql
    -- generated_columns.py:lifecycle (sqlite)
    INSERT INTO "transaction" ("amount_minor")
    VALUES (?)
    RETURNING "id", "direction";

    UPDATE "transaction"
    SET "amount_minor" = ?
    WHERE "id" = ?
    RETURNING "direction";
    ```

It prints:

<!-- prints: generated_columns.py:lifecycle -->
```text
None
-1
None
1
```

Before the first `save()` there is no row, so `direction` is `None`. `save()` asks for the value back with `RETURNING` and fills it in. Assigning `amount_minor` sets `direction` back to `None`, because the stored `-1` no longer matches the row about to be written; the next `save()` reads the new value.

Neither statement lists `direction` among the columns it writes. A fetched instance carries the stored value, and `model_dump()` includes it. [`bulk_create()`](mutations.md) reads nothing back, so its instances keep `None`, as they keep `None` for an auto-assigned `id`.

A generated column filters, orders and projects like any other column. This query finds the money that went out. Its statement, in the SQL tab, compares the stored column, which `index=True` covers; on PostgreSQL only the placeholder differs:

=== "Python"

    ```python
    --8<-- "docs/examples/generated_columns.py:filter"
    ```

=== "SQL"

    ```sql
    -- generated_columns.py:filter (sqlite)
    SELECT "transaction"."amount_minor", "transaction"."direction", "transaction"."id"
    FROM "transaction"
    WHERE "transaction"."direction" = ?;
    ```

It prints:

<!-- prints: generated_columns.py:filter -->
```text
[-1200]
```

### Writing to a generated column

Ferro refuses any write to the column, naming what to do instead:

```python
--8<-- "docs/examples/generated_columns.py:refusals"
```

It prints:

<!-- prints: generated_columns.py:refusals -->
```text
TypeError: Transaction.direction is a generated column: the database computes it from amount_minor on every write; drop direction= from the call
TypeError: Transaction.direction is a generated column: the database computes it from amount_minor on every write; assign those columns and save() instead
```

An [`update()`](mutations.md) that sets `direction` and a `save(only={"direction"})` are refused too, when the call is built. Change `amount_minor` and the database follows.

### The functions in `fn`

An expression is built from the model's own columns, literals, `+`, `-`, `*`, `/`, unary `-` and these functions:

| Function | Takes | Returns |
| --- | --- | --- |
| `fn.sign(x)` | an integer, float or decimal | `-1`, `0` or `1` |
| `fn.abs(x)` | an integer, float or decimal | the number without its sign |
| `fn.least(a, b, ...)` | non-nullable numbers or dates | the smallest |
| `fn.greatest(a, b, ...)` | non-nullable numbers or dates | the largest |
| `fn.coalesce(a, b, ...)` | values of one type | the first that is not `NULL` |
| `fn.length(s)` | text | its number of characters |
| `fn.year(d)`, `fn.month(d)`, `fn.day(d)` | a `date` | that part, as an integer |

Each one has a [reference entry](../api/fields.md#ferro.fn). A name that is not in the table, such as `fn.round`, raises listing the ones that are.

### Value parity

Ferro admits an expression only when SQLite and PostgreSQL store the same value for it on every row, and it checks that when the class is defined. A float product is one they disagree on:

=== "Assignment"

    ```python
    --8<-- "docs/examples/generated_columns.py:parity"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/generated_columns_annotated.py:parity"
    ```

It prints:

<!-- prints: generated_columns.py:parity -->
```text
TypeError: __main__.Rate.doubled '*' over a float: Postgres raises when a float product or quotient underflows to zero where SQLite stores 0.0, so the databases would disagree; keep the arithmetic in integers (an amount in minor units, such as amount_minor) or compute the value in the application
```

Each refusal names the fix. The rules, each from a case where the two databases would store different values:

- **The result type matches the field's.** `fn.sign` over an `int` fills an `int` field; it cannot fill a `str`. `db_type=` within the same family (`bigint` for an `int`) is fine.
- **`fn.least` and `fn.greatest` take numbers or dates, never `NULL`.** PostgreSQL skips a `NULL` argument where SQLite returns `NULL`, so a nullable column goes inside `fn.coalesce(column, fallback)`. Text is refused too, because the two order it differently.
- **`fn.year`, `fn.month` and `fn.day` take a `date`.** The day of a `datetime` depends on the session's time zone, which PostgreSQL refuses in a generated column.
- **`/` divides by a non-zero literal only**, such as `/ 100`. PostgreSQL raises on division by zero where SQLite stores `NULL`.
- **No `*` or `/` over a float, and no arithmetic over a `Decimal`.** PostgreSQL raises when a float product underflows where SQLite stores `0.0`, and SQLite computes decimals in floating point. Keep amounts in integer minor units, or compute the value in your application.
- **Only the model's own stored columns.** An expression cannot read another generated column, a relation, or a variable from the enclosing scope; inline a constant as a literal. A misspelled column raises with the closest name.
- **A value, not a condition.** A comparison or `&` / `|` body raises; a condition belongs in a [table check](#table-checks).
- **An operation that overflows fails the row on both databases, in a generated column or a check.** PostgreSQL raises when an integer operation (a sum, difference, product or `fn.abs`) passes 64 bits, or a float one passes the largest double. SQLite would turn the value into a real or `inf`, so Ferro adds a guard there that fails the same row. On both databases the failure is a `DataError` naming the generated column or the check.

[ADR 0059](https://github.com/syn54x/ferro-orm/blob/main/docs/adr/0059-value-expressions-are-lambdas-over-a-closed-function-table-under-value-parity.md) records why the function table is closed, and [ADR 0058](https://github.com/syn54x/ferro-orm/blob/main/docs/adr/0058-a-generated-columns-value-comes-only-from-the-database.md) why the value is never computed in Python.

### Changing a generated column

Adding a generated column, changing its expression, or turning it into a plain column are schema changes like any other. [Auto-migrate](schema/auto-migrate.md) and [migrations](schema/migrations.md) say which ones each database runs in place and which rebuild the table on SQLite. A generated column needs no backfill: the database computes it for every existing row. `ferro migrate drift` reports an expression edited by hand as `transaction.direction generated expression differs`.

## Custom table names

A model's table is its class name in lowercase: `class Product` is `product`. Set `__ferro_table__` in the class body to choose the name yourself, as [`Category`](#natural-keys) does:

```python
--8<-- "docs/examples/models_and_fields.py:table-name"
```

Every statement Ferro writes for the model uses the name you set:

```sql
--8<-- "docs/examples/models_and_fields.py:category-ddl"
```

A foreign-key column declared with `Field(foreign_key=Category)` renders `REFERENCES "categories" ("code")`. A many-to-many join table is named by its `through=` alone, so `__ferro_table__` never renames one.

- `__ferro_table__` applies only to the class that declares it; a subclass gets the default name unless it sets its own.
- The name is an identifier of 1 to 63 characters matching `[A-Za-z_][A-Za-z0-9_]*`.
- Two models cannot share one table. Defining a second model that resolves to a table name already in use raises at class definition and names both models. Redefining the same class, in a REPL or a re-imported module, is allowed.

## Validation

A model validates its fields whenever an instance is built, including inside `create()` and before `bulk_create()` sends anything. `Product.price` must not be negative:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:validation-fields"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:validation-fields"
    ```

A negative price raises Pydantic's `ValidationError` before Ferro writes the row:

```python
--8<-- "docs/examples/models_and_fields.py:validation"
```

The error names the field and the rule it broke. `@field_validator`, `@model_validator` and `model_config` settings such as `validate_assignment=True` work as they do in Pydantic.

### Field aliases

A Pydantic alias names a field's input, and never its column. `Subscriber.email_address` takes its value from the key `emailAddress`:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:alias"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:alias"
    ```

The column is named after the field:

```sql
--8<-- "docs/examples/models_and_fields.py:alias-ddl"
```

The alias is the constructor keyword and the key of `model_dump(by_alias=True)`. Queries, like the column, use the field name:

```python
--8<-- "docs/examples/models_and_fields.py:alias-rows"
```

The same holds for `Field(validation_alias=...)`, `Field(serialization_alias=...)` and an `alias_generator` in `model_config`.

## Sharing columns between models

To give several models the same columns, declare them once on a mixin: a class that subclasses `pydantic.BaseModel`, not `Model`, listed before `Model` among a model's bases. `Stamped` gives `Feedback` a `created_at` column with a default and an index:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:mixin"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:mixin"
    ```

`create_tables()` creates no table for `Stamped`. The `feedback` table holds `created_at`, and the index the mixin's `Field()` asks for is named after that table:

```sql
--8<-- "docs/examples/models_and_fields.py:mixin-ddl"
```

Each model that lists the mixin gets its columns in its own table, and a `Field()` option on a mixin field reaches each of those tables under the table's own name, such as `idx_feedback_created_at`. A new feedback row takes the mixin's default:

```python
--8<-- "docs/examples/models_and_fields.py:mixin-rows"
```

`created_at` is an aware datetime in UTC, and `model_dump()` lists it first. A model's mixin columns come before its own, `id` included, in `model_dump()` and in the column list of the statement that `create()`, `save()` or `bulk_create()` sends. A [batch update](mutations.md#batch-updates-and-deletes) lists its columns in the order you pass them. The table is unaffected: it lists its columns in name order, as the `CREATE TABLE` above shows.

The mixin subclasses `BaseModel` so that a type checker accepts `Feedback(created_at=...)`; with a plain class it reports an unknown argument. A mixin holds columns, validators and methods. A relation is declared on each model that uses the mixin, as [Relations are not inherited](#relations-are-not-inherited) explains.

### A model base class

Subclassing a model is allowed too. A class that subclasses `Model` is a model, with a table of its own, even when you meant it only as a base for others. Here `Timestamped` declares `created_at` for `Review` to inherit:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:base-class"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:base-class"
    ```

`create_tables()` creates two tables. `review` has the inherited column, and `timestamped` is a second table with only `created_at`:

```sql
--8<-- "docs/examples/models_and_fields.py:base-class-ddl"
```

The subclass works: its rows go to `review`, and the inherited default fills `created_at`. Nothing is written to `timestamped`:

```python
--8<-- "docs/examples/models_and_fields.py:base-class-rows"
```

The `timestamped` table is the cost. Every migration strategy treats `Timestamped` as a model, so auto-migrate, a migration and the Alembic bridge all create its table, though no code stores a row there. To share columns without that table, declare them on a [mixin](#sharing-columns-between-models).

### Relations are not inherited

A subclass inherits its base's columns and none of its relations. A relation belongs to the class whose body declares it, so `Crate` declares `shelf` again over the `shelf_id` column it inherits from `Stocked`:

=== "Assignment"

    ```python
    --8<-- "docs/examples/models_and_fields.py:base-class-relation"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/models_and_fields_annotated.py:base-class-relation"
    ```

The `crate` table has a `shelf_id` column and a foreign key to `shelf` of its own, and `Crate.shelf` reads that column:

```python
--8<-- "docs/examples/models_and_fields.py:base-class-relation-rows"
```

The crate's shelf is the shelf it was created on. If you leave the `shelf` line out of `Crate`, Ferro refuses the class when Python defines it, and the message gives the line to add:

<!-- prints: models_and_fields.py:base-class-relation-refused -->
```text
TypeError: Crate.shelf: Stocked.shelf is not inherited, since a relation belongs to the class that declares it. Fix it by hand: (1) on Crate, add `shelf: Relation[Shelf] = Forward("shelf_id")`
```

A many-to-many is declared again the same way, with a `through=` of its own, so each model keeps its links in its own join table. A relation declared on a mixin follows the same rule: each model that uses the mixin declares the relation again.

The relation's name is free in the subclass. If `Crate` declares `shelf` as a column, such as `shelf: str`, it has inherited nothing: Ferro defines the class, and `crate.shelf` is that column. A subclass of that `Crate` inherits the column, like any other.

A class made with `pydantic.create_model("Crate", __base__=Stocked)` is a subclass like any other and is refused the same way. Pass the relation as a field: `shelf=(Relation[Shelf], Forward("shelf_id"))`.

A base's reverse relation cannot be reused by a subclass. A `Reverse(...)` on a base reads the rows whose column points at the base's table, and no column points at the subclass's table. So Ferro refuses a subclass that leaves the name undeclared, and this refusal has no line to add. There are two ways on:

- Declare a reverse relation of the subclass's own under the name, over a column that points at the subclass. With `ProTeam(Team)`, where `Team` declares `players`, that is `players: Relation[list["Player"]] = Reverse("pro_team_id")` on `ProTeam`, and a `pro_team_id` column on `Player` whose `foreign_key` is `ProTeam`. [One-to-many](relationships.md#one-to-many) shows a reverse relation and the column it reads.
- Declare the model from `Model` alone and share columns and behaviour through a [mixin](#sharing-columns-between-models).

[Relationships](relationships.md) covers each kind of relation.

## Field options

`Field()` takes these database options, beside every Pydantic option (`min_length`, `max_length`, `pattern`, `gt`, `ge`, `lt`, `le`, `decimal_places`, `description` and the rest):

| Option | Default | What it does |
| :--- | :--- | :--- |
| `primary_key` | `False` | Makes the column the primary key; see [Primary keys](#primary-keys). |
| `autoincrement` | `None` | `None` turns it on for an integer primary key; `False` turns it off. |
| `unique` | `False` | Adds a single-column unique index; see [Uniques and indexes](#uniques-and-indexes). |
| `index` | `False` | Adds a single-column index. |
| `nullable` | `"infer"` | `"infer"` follows whether the annotation allows `None`; `True` or `False` forces it. |
| `default`, `default_factory` | none | Pydantic's default. [Auto-migrate](schema/auto-migrate.md) also uses a literal default to fill existing rows when it adds a `NOT NULL` column. |
| `db_type` | `None` | Overrides the column type; see [Column type overrides](#column-type-overrides-with-db_type). |
| `db_check` | `False` | Adds a `CHECK` for a closed set of values; needs `db_type`. |
| `renamed_from` | `None` | The column's previous name; see [Rename hints](schema/renames-and-retirements.md#rename-hints). |
| `retired` | `False` | Keeps the column in the schema after the field leaves the model; see [Retiring a column](schema/renames-and-retirements.md#retiring-a-column). |

The full signature is in the reference: [`Field`](../api/fields.md#ferro.Field), [`FerroField`](../api/fields.md#ferro.FerroField) and [`DbType`](../api/fields.md#ferro.DbType).

## See also

- [Relationships](relationships.md): foreign keys, one-to-many and many-to-many.
- [Queries](queries.md): fetching and filtering rows.
- [Mutations](mutations.md): creating, updating and deleting rows.
- [Schema management](schema/overview.md): how fields become DDL, and how a change reaches the database.
- [`Model`](../api/model.md) in the API reference.
