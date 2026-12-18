---
description: "What upgrading Ferro asks of your code, release by release, and how to make each change."
---

<!--
  MAINTAINERS: This is the single, cumulative upgrade guide. When a release
  asks something of its users, ADD a new "## Upgrading to X.Y" section at the
  TOP of the section list (above the previous newest one), and a row to the
  "needs no action" table when it asks nothing. Do NOT create a new per-version
  page. Keep each section's copy/paste agent prompt in sync with the prose
  directly beneath it. Every recipe uses the `Account` model and runs: inline
  blocks under `{test=run prelude=upgrade}`, field-declaring recipes in
  `docs/examples/upgrade_*.py` with an Annotated twin.
-->

# Upgrading between versions

This guide lists what upgrading Ferro asks of your code, release by release from `0.11` to `0.29`; the [changelog](changelog.md) is the exhaustive record. After an upgrade, a query reads like this, inside a session:

```python {test=run prelude=upgrade}
from ferro import engines

async with engines.session():
    adults = await Account.where(lambda account: account.age >= 40).order_by("name").all()
    assert [account.name for account in adults] == ["Alan Turing", "Grace Hopper"]
```

The query returns the two accounts aged 40 or over, in name order. Every recipe on this page reads one model, `Account`, declared here once:

=== "Assignment"

    ```python
    --8<-- "docs/examples/upgrade_account.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/upgrade_account_annotated.py:models"
    ```

Every block below that calls a model runs inside a session on four accounts, as the first block does; see [Connections › Sessions](guide/connections.md#sessions). Each section shows only what changed.

## Which sections apply

Sections run newest first. From version X, read every section for a release newer than X, up to the release you are moving to, top to bottom within that span:

| You are on | Moving to | Read |
| --- | --- | --- |
| `0.34.x` | The release after `0.34` | [After 0.34](#after-034) |
| `0.33.x` | The release after `0.33` | [After 0.33](#after-033) |
| `0.30.x` | The release after `0.30` | [After 0.30](#after-030) |
| `0.29.x` | The release after `0.29` | [After 0.29](#after-029) |
| `0.28.x` | `0.29` | [Upgrading to 0.29](#after-028) |
| `0.27.x` | `0.28` | [Upgrading to 0.28](#explicit-foreign-keys) |
| `0.26.x` | `0.28` | [Upgrading to 0.28](#explicit-foreign-keys) and [Upgrading to 0.27](#upgrading-to-027) |
| `0.15.x` | `0.28` | Every `0.16` to `0.28` section, and the [no-action table](#releases-that-need-no-action) |
| `0.14.x` | `0.28` | The `0.15` section as well |
| `0.12.x` or `0.13.x` | `0.28` | The `0.14` section as well |
| `0.11.x` or earlier | `0.28` | Every section |
| `0.11.x` or earlier | `0.13` | [Upgrading to 0.12](#upgrading-to-012) only |

Each section with code to change includes a copy/paste prompt for a coding agent. If you cross more than one boundary, run the prompts **newest first, one at a time**, and run your tests between them.

## Before you start

Turn deprecation warnings into failures on a throwaway branch, so nothing that still warns slips through:

```bash
uv run pytest -W error::DeprecationWarning
```

The run catches every change a release announced with a `DeprecationWarning`. It does not catch the silent behaviour changes in `0.14` (`create()` and `save()` stop upserting, and `limit()` or `offset()` on a mutation raise), the `NULL` ordering change in `0.21`, or the Postgres timeouts of `0.22`: those emit no warning, so read their sections.

If you are moving from `0.12` or earlier straight past `0.14`, the deprecated APIs are already removed there and fail with `AttributeError` or `RuntimeError`, not a warning, so the run above catches nothing. Run your suite on `0.13` first, or apply the prompts before you upgrade.

## After 0.34 {#after-034}

### A fetch runs `model_post_init`

Through `0.34`, a fetched instance held `__pydantic_private__ = None`, so reading a private attribute raised, and a model's own `model_post_init` never ran on a fetch. A fetched instance now holds each private attribute's default and runs `model_post_init` as the constructor does. An unloaded instance (a forward relation nothing loaded) holds the defaults but does not run the hook, because the hook could read a column it does not hold; the hook runs once when `include()`, `.load()` or a later fetch of its row fills it. `refresh()` of a complete instance does not run it again. A hook with side effects therefore runs once for every row a fetch builds, so move a side effect that should run only when your code constructs an instance out of `model_post_init`.

## After 0.33 {#after-033}

### `update()` validates each value by its field

Through `0.33`, a query's `update(**values)` bound each keyword as given, so a value its field refuses was stored: `update(title="x")` past a `min_length=3`, text in an `int` column on SQLite (Postgres refused it at the server), or an encoded field's plain text, whose row then raised on its next fetch. Each keyword, and each literal a recipe returns, is now validated by its field as the constructor validates it. A value the field refuses raises `pydantic.ValidationError` naming the field before any statement is sent, and a value the field converts is stored converted: `update(views="5")` stores `5`. A frozen field is refused, and the model's `@model_validator`s do not run on an update. Where your code passed `update()` a loosely typed value, pass the value the field declares; the error names each field to change.

Two kinds of update are refused with a `DataError` before any statement is sent, because `save()` could not store their value either. One sets a field declared `exclude=True`, for which `save()` stores nothing. The other sets a field whose serializer reads a field the update does not set, which an update has no row to read. The error names the field and the fix: declare the serializer through ferro with `skip_on_save=True`, or change the row with `patch()`.

??? example "Automate this: copy this prompt to your coding agent"

    <!-- shows: a prompt to paste into a coding agent -->
    ```text
    You are helping upgrade a Python codebase to the Ferro ORM release after 0.33.
    Reference: https://ferro-orm.x54.sh/upgrading/#after-033

    A query's update(**values) used to bind each keyword as given, so a value
    its field refuses was stored. Each keyword, and each literal a recipe
    (update(lambda row: {...})) returns, is now validated by its field as the
    constructor validates it, and a refused value raises
    pydantic.ValidationError naming the field before any statement is sent.
    A value the field converts is stored converted. A frozen field is
    refused, and the model's @model_validators do not run on an update.

    1. Search the repo for every `.update(` called on a Ferro query
       (Model.where(...).update(...) and similar). List each as file:line.
    2. For each, check every keyword and every literal recipe value against
       the field it sets: its type, its constraints (min_length, ge, ...),
       its @field_validators, and whether it is frozen. An encoded field
       (Base64Str, Base64Bytes, ...) takes the encoded text.
    3. Where a value is loosely typed (a str for an int field, plain text for
       an encoded field, a dict the field would refuse), change it to the
       value the field declares. Do not change the model.
    4. Where an update sets a frozen field, list it as file:line and ask me
       how to proceed; do not unfreeze the field.
    5. Where an update sets a field declared exclude=True, or a field whose
       serializer reads another field the update does not set, list it as
       file:line: update() now refuses it with a DataError. Ask me whether to
       take exclude=True off, declare the serializer through ferro's
       field_serializer or model_serializer with skip_on_save=True, or use
       patch().
    6. Run the test suite; a ValidationError or DataError from update() names
       each field still to change.
    ```

### A nested strict field reads back from its stored JSON

Through `0.33`, a nested model with a strict field in a JSON column could not be saved: the write raised `DataError` naming the field (`datetime_type` for a strict `datetime`), and a row holding one could not be fetched. Both now work, because a fetch reads the stored document as JSON, as `model_validate_json` does.

A nested validator that takes `info` now sees `info.mode == "json"` on a fetch, where it saw `"python"`. A validator that branches on `info.mode` to tell a fetch from a constructor call should use `skip_on_load=True` instead; [Validators on a nested model](guide/models-and-fields.md#validators-on-a-nested-model) shows it.

### A UUID version field is a uuid column

A `UUID1`, `UUID3`, `UUID4`, `UUID5`, `UUID6`, `UUID7` or `UUID8` field now gets the column a plain `UUID` field gets: `uuid` on Postgres, `CHAR(32)` on SQLite. Through `0.33` it was a text column, and a fetch returned the stored text, so `fetched.id` was a `str` where the instance you built held a `UUID`. It now fetches as a `UUID`. The version only limits which UUIDs the field accepts; the stored value is a UUID either way.

What an existing database needs depends on the backend and on whether the column is a primary key:

- **SQLite:** nothing for the data, which is already the hyphenated text a `UUID` column stores. `connect(auto_migrate=True)` warns that SQLite cannot change a column's type in place, and `ferro migrate new` rebuilds the table.
- **Postgres, a column that is not a primary key:** `ferro migrate new` or `connect(migrate_updates=True)` changes it from `varchar` to `uuid`.
- **Postgres, a primary key:** no migration strategy changes a key's type in place, and until it changes, every lookup by key fails with `operator does not exist: character varying = uuid`.

For each such key, change the key and every foreign-key column that points at it once, in one transaction, before you connect with the new release. For a `ticket` table whose key a `task.ticket_id` column references:

```sql
BEGIN;
ALTER TABLE "task" DROP CONSTRAINT "fk_task_ticket_id_ticket";
ALTER TABLE "ticket" ALTER COLUMN "id" TYPE uuid USING "id"::uuid;
ALTER TABLE "task" ALTER COLUMN "ticket_id" TYPE uuid USING "ticket_id"::uuid;
ALTER TABLE "task" ADD CONSTRAINT "fk_task_ticket_id_ticket"
    FOREIGN KEY ("ticket_id") REFERENCES "ticket" ("id");
COMMIT;
```

The foreign key comes off first because, between the two `ALTER COLUMN` statements, one column is `uuid` and the other `varchar`, and Postgres refuses a foreign key between those types. It goes back on once both columns are `uuid`. If the foreign key was declared with `on_delete`, add it back with the same `ON DELETE` clause. [Changing a primary key](guide/schema/migrations.md#changing-a-primary-key) gives the general recipe.

The same change lets a plain `UUID` foreign key reference a `UUID4` key, and the reverse. Through `0.33` such a model was refused when Python defined the class, with a fix that repeated the line already written.

A union of a UUID version alias and a type stored as text, such as `ref: str | UUID4`, was one text column through `0.33`. It now raises `TypeError: Doc.ref is declared str | UUID4, and str and UUID4 are stored as different column types` when Python defines the class, as `str | UUID` always has. Declare `ref: UUID4` if every value is a UUID, and the column becomes `uuid` as above. If some values are not UUIDs, declare `ref: str` and pass a UUID as `str(value)`, since a `str` field does not accept a `UUID`.

### A long index or constraint name is cut to 63 bytes

Ferro cuts an index, unique, foreign-key or check name longer than Postgres's 63-byte limit to 63 bytes, where it used to cut at 63 characters. An ASCII name is unchanged, because each of its characters is one byte. A name with non-ASCII characters, such as `idx_messung_größenänderungsüberprüfungsübertragungsfähigkeit` (60 characters, 67 bytes), now gets a shorter name. What the next pass does depends on the kind, per the [auto-migrate table](reference/migrations.md#auto-migrate-changes-per-backend):

- An index or a `uq_` unique is created under its new name, and the old one is dropped as an orphaned Ferro-named index with `migrate_destructive=True`.
- A check is added under its new name on Postgres, and the old one is dropped with `migrate_destructive=True`. On SQLite the pass warns and changes nothing, since only a table rebuild changes a check; `ferro migrate new` writes that rebuild.
- A foreign key keeps the name it has: Ferro matches a foreign key by its column, never by its name, so neither the pass nor a migration touches it.

A model whose names collided after the cut is now refused with `TypeError` before any table is created. Two foreign keys, indexes, uniques or checks on one table are refused when the model is defined, and two tables whose index names agree are refused when you connect. The message names both fields or tables and the rename that fixes it: a shorter `__ferro_table__` with `__ferro_renamed_from__`, a shorter `through=` with `renamed_from=` on a `ManyToMany`, or a renamed field with `Field(renamed_from=...)`.

## After 0.30 {#after-030}

### `pk` is the primary-key accessor

Every model now has [`pk`][ferro.Model.pk], which returns a saved instance's key typed without `None`. Two declarations that `0.30` accepted are refused when Python defines the class, because each would make `pk` read wrong.

A model with a field named `pk` raises `TypeError: Article.pk: pk is the primary-key accessor and cannot be a field. Rename the field and declare renamed_from="pk" on it, so your next migration renames the column and keeps its data.`

A model whose key is not named `id`, and which also has a field named `id`, raises `TypeError: Legacy.id: a type checker reads pk from a field named id, but the primary key is code. State the key type: class Legacy(Model[str]).` A type checker would read `pk` as the `id` field's type while the value returned is the key's. Write the class line the message gives; [Natural keys](guide/models-and-fields.md#natural-keys) shows a model that states its key type.

### `patch` is a model method

Every model now has [`patch`][ferro.Model.patch], which applies a partial update. A field named `patch` would hide the method, so a model with one is refused when Python defines the class.

A model with a field named `patch` raises `TypeError: Release.patch: patch is the method that applies a partial update and cannot be a field. Rename the field and declare renamed_from="patch" on it, so your next migration renames the column and keeps its data.`

### A nested dump of an unloaded instance lists its key

Through `0.30`, a model that nested an unloaded instance (a forward relation nothing loaded), or a `TypeAdapter` or response model that dumped one, raised `PydanticSerializationError`. It now returns the key alone, `{'id': 1}`, and raises nothing. The instance's own `model_dump()` and `model_dump_json()` still raise `InstanceNotLoaded`.

Code that caught the Pydantic error to detect an unloaded relation no longer sees it. Load the relation with `include()` on the query, or `await instance.relation.load()`, before the dump instead.

### An encoded field is stored as its encoded text

A `Base64Bytes`, `Base64UrlBytes`, `Base64Str` or `Base64UrlStr` field, and any other `Annotated[bytes, EncodedBytes(...)]` or `Annotated[str, EncodedStr(...)]` field, is a text column that stores what Pydantic dumps: the encoded text. A fetch decodes it, so a fetched instance holds what the built one does: `b"hi"` for a `Base64Bytes` built from `"aGk="`. A filter or `update()` literal is the stored text, as the constructor's argument is: `Note.where(lambda note: note.body == "aGk=")`. `update()` validates its literal as the constructor does, so one that is not encoded text is refused with a `ValidationError`.

Through `0.30` the column was text too, but two things were wrong. A bytes field was written raw, so Postgres kept the hex text of the bytes (`'\x6869'` for `b"hi"`) and SQLite the bytes themselves. A `Base64Str` field was written encoded and fetched without decoding, so it came back as `'aGk='` where the built instance held `'hi'`.

No column changes type. Rows of a `Base64Str` field that were saved already hold the encoded text and need nothing. Rows that `migrate_updates` or a migration backfilled when the column was added hold the field's default as declared (`'hi'` for `text: Base64Str = "hi"`), not its encoded text: set them to it, `UPDATE "note" SET "text" = 'aGk=' WHERE "text" = 'hi'`. A column added from now on is backfilled with the encoded text. Rows of a bytes field written through `0.30` do not hold it, and a fetch of one raises `ValueError: Failed to hydrate encoded field ...`. Rewrite them once. On Postgres, for a `Base64Bytes` column `body` of table `note`:

```sql
UPDATE "note"
SET "body" = translate(encode(decode(substr("body", 3), 'hex'), 'base64'), E'\n', '')
WHERE "body" LIKE '\\x%';
```

For `Base64UrlBytes`, wrap the new value in one more `translate(..., '+/', '-_')`. On SQLite, which has no base64 function, read the stored bytes and write the text back with `ferro.raw` (for `Base64UrlBytes`, use `base64.urlsafe_b64encode`):

```python {test=compile reason="rewrites rows written by an earlier release"}
import base64

from ferro.raw import execute, fetch_all

rows = await fetch_all(
    """SELECT "id", "body" FROM "note" WHERE typeof("body") = 'blob'"""
)
for row in rows:
    text = base64.b64encode(row["body"]).decode()
    await execute('UPDATE "note" SET "body" = ? WHERE "id" = ?', text, row["id"])
```

### A column's type follows what the field stores

A column is now typed from the field's own annotation. Through `0.30` it was typed from what the field's validators accept, and a union took the type of its first member. Three kinds of declaration change:

- A `list`, `dict` or model field whose validator declares `json_schema_input_type`, and a `Json[...]` field, is a JSON column (`jsonb` on Postgres). It was a text column, and the value came back as its JSON text.
- A union with a JSON-family member after a scalar, such as `int | Dimensions` or `str | list[str]`, is a JSON column. It was the column of its first member.
- A union of types stored as different columns, such as `float | int` or `str | int`, raises `TypeError` when the class is defined. Declare one of the types, or a type stored as JSON.

For the first two, `ferro migrate drift` reports the type change on an existing database, and `ferro migrate new` or `connect(migrate_updates=True)` changes the column. From a text column the change reads the stored JSON text. From a number, boolean, date or UUID column the change stores each value as JSON: `5` stays `5`, and a date becomes the string `"2026-01-02"`.

### A nested value is stored as held, or the write is refused

Through `0.30`, a write stored a nested model in a JSON column exactly as Pydantic dumped it, so a serializer that masked a value put the mask in the row, a nested `Field(exclude=True)` field was dropped and a nested `SecretStr` was stored as `**********`. Such a write now raises `DataError` before any statement is sent, and the message names the fix.

If the error names a serializer, import it from `ferro` in place of `pydantic` and pass `skip_on_save=True`; [Serializers on a nested model](guide/models-and-fields.md#serializers-on-a-nested-model) shows one. If it names a validator, pass `skip_on_load=True` to the one from `ferro`: a fetch re-validates the stored document, and a validator that changes its input, such as one that hashes a pin, would otherwise run twice. [Validators on a nested model](guide/models-and-fields.md#validators-on-a-nested-model) lists the six wrappers.

Rows already stored are not rewritten. A row that holds a masked value, or a value validated twice, holds it still.

### A nested model is stored under its field names

`update()` and a `default_factory` default stored a nested model under its aliases, where `save()` stored it under its field names. Every write now stores field names. A fetch reads both, so rows stored under aliases still load, and a row `save()` wrote for a nested model with an alias, which `0.30` could not fetch, loads too. A raw SQL query that reads an alias key out of the document needs the field name for rows written from now on.

### A validated body refuses a relation name as Pydantic does {#strict-json}

Through `0.30`, `model_validate` and `model_validate_json` ran the model's constructor, so a body that named a relation, a retired field or a generated column raised `TypeError`. They now raise `ValidationError`, as they do for any other bad input, so a route that validates a request body answers with a 422. A relation or retired field name is Pydantic's `extra_forbidden` error at that key, and a generated column is a `generated_column` error whose message ends `drop <name> from the input`. If your code caught `TypeError` around `model_validate`, catch `ValidationError` instead.

Validating from an object's attributes refuses a generated column too. Through `0.30`, `model_validate(obj, from_attributes=True)` took the value of an object attribute named after a generated column. It now raises the same `generated_column` error, because the database computes that column and a validated body may not set it. If you validate from another object, such as a DTO or a row from another library, leave the generated column off it or exclude it before you validate.

The constructor is unchanged: `Player(team=team)`, `create()`, `upsert()` and `get_or_create()` still raise the `TypeError` that names the fix.

A field declared `strict=True` now validates from JSON. Before, `model_validate_json` refused the JSON string for a strict `datetime`, `date`, `timedelta`, `UUID`, `bytes`, enum, `Decimal`, `tuple` or `set` field, and every field of a model with `model_config = ConfigDict(strict=True)`; a plain Pydantic model accepted it, and now a Ferro model does too.

## After 0.29 {#after-029}

### Dependency floors

Ferro now requires Pydantic 2.12 or newer and pydantic-settings 2.15 or newer. `0.29` declared `>=2.0` for both, but its `Field()` already needed Pydantic 2.12 and its `FerroSettings` already needed pydantic-settings 2.15, so a project that runs `0.29` today has nothing to change.

A project pinned below either floor gets a resolver error when it installs Ferro. Raise the pin to `pydantic>=2.12` and `pydantic-settings>=2.15`, and the install goes through.

### Relations are not inherited

A model no longer inherits a relation. Take a model `Stocked` that declares `shelf: Relation[Shelf] = Forward("shelf_id")`, and a subclass `Crate(Stocked)` that does not. In `0.29` the class was defined and failed on first use: `crate.shelf` raised `KeyError: 'shelf'`. An inherited reverse relation or many-to-many did not fail, and read or wrote the base's rows. A relation declared on a plain class that a model inherits from became a column that `connect()` could not type.

Each of those classes is now refused when Python defines it, and the message gives the line to add to the class:

<!-- prints: models_and_fields.py:base-class-relation-refused -->
```text
TypeError: Crate.shelf: Stocked.shelf is not inherited, since a relation belongs to the class that declares it. Fix it by hand: (1) on Crate, add `shelf: Relation[Shelf] = Forward("shelf_id")`
```

Add the line and the class loads. Its columns, foreign keys and indexes are what they were. A many-to-many you declare again gets a join table of its own, which your next migration creates. A subclass of a model that holds a reverse relation has no line to add, and the message says what to declare instead. [Relations are not inherited](guide/models-and-fields.md#relations-are-not-inherited) in the Models and fields guide shows a subclass that declares its relation again.

## Upgrading to 0.29: SQLite column lengths {#after-028}

`0.29` stops treating a declared length as schema on SQLite. SQLite does not enforce the length in `varchar(8)`, so a column created as `varchar(8)` and one created as `varchar` hold the same values. `Account.role` is such a column: Ferro creates an enum column as wide as its longest label, here `varchar(6)` for `member`. Three things follow, on SQLite only; PostgreSQL enforces the length and is unchanged.

- **A width is no change.** `ferro migrate new`, `ferro migrate drift` and `ferro.migrate()` plan nothing for two types that differ only in the length of `varchar(n)`. Add a label longer than `member` and `ferro migrate new` writes no schema step for SQLite, where `0.28` rebuilt the table. Redeclare the field `role: str` in a project whose only dialect is SQLite and it writes nothing at all. A renamed label rewrites the rows with an `UPDATE`, and the table is rebuilt only when a `db_check` lists the labels. A table created at an earlier width keeps that width in its `CREATE TABLE` text, and nothing reads it as drift.
- **A migration `0.28` generated still runs.** A migration that holds such a rebuild applies and reverts as it was written, and `ferro migrate drift` and `ferro migrate check` pass after it. Leave it in place.
- **A type name Ferro does not write is reported on every pass.** Under `connect(migrate_updates=True)` or `ferro.migrate()`, a SQLite column whose type name differs from the model's now warns each time. `0.28` said nothing when the two names stored values the same way. A table Ferro created has the names Ferro writes, so this reaches a table created by hand. Here `account.prefs`, a `dict` field that Ferro stores as `JSON`, is recreated by hand as `json_text`:

```python {test=run prelude=upgrade}
await ferro.execute('ALTER TABLE "account" DROP COLUMN "prefs"')
await ferro.execute(
    """ALTER TABLE "account" ADD COLUMN "prefs" json_text NOT NULL DEFAULT '{}'"""
)

report = await ferro.migrate()
assert report.statements == ()
for warning in report.warnings:
    print(warning)

# The fix: a column with the type name the model expects, the values copied
# across, then the swap.
await ferro.execute(
    """ALTER TABLE "account" ADD COLUMN "prefs_json" JSON NOT NULL DEFAULT '{}'"""
)
await ferro.execute('UPDATE "account" SET "prefs_json" = "prefs"')
await ferro.execute('ALTER TABLE "account" DROP COLUMN "prefs"')
await ferro.execute('ALTER TABLE "account" RENAME COLUMN "prefs_json" TO "prefs"')

report = await ferro.migrate()
assert report.warnings == ()
```

The first pass runs no statement and prints the warning; after the swap the second pass is silent:

<!-- prints: above -->
```text
Column 'account.prefs' has type 'json_text' but the model expects 'JSON', and SQLite cannot change a column's type in place. To make this change, rebuild the table by hand (create it under a new name as the models declare it, copy the rows, drop the old table, rename the new one); or, if the models can be put back to what the database holds, adopt migrations there (`ferro migrate new`, then `ferro migrate baseline`) and generate this change as the next migration.
```

The warning names the type name the column holds, `json_text`, and the one the model expects, `JSON`, then the two ways to make the change. The four statements above are the by-hand way, cut down to one column: add a column with the type name the model expects, copy the values across, and swap the two. SQLite needs the `DEFAULT` to add a required column to a table that has rows, and the column keeps it. A column with an index, a foreign key or a check cannot be dropped this way; rebuild its table instead, as the warning says: create the table under a new name as the models declare it, copy the rows, drop the old table and rename the new one.

The other way adopts migrations at the schema the database holds: put the models back to what the table holds, run `ferro migrate new` and then `ferro migrate baseline`, then make the change and generate it with `ferro migrate new` as the next migration, which `ferro migrate up` applies as a reviewed [SQLite table rebuild](guide/schema/migrations.md#sqlite-table-rebuilds). No model declares `json_text`, so this column takes the by-hand way. `ferro migrate new` on its own does not clear any of these warnings: the pass runs only on a database with no migration records, where `ferro migrate new` writes the models as they are now and `ferro migrate baseline` then refuses the very difference the warning reported.

## Upgrading to 0.28 {#explicit-foreign-keys}

`0.28` makes a foreign key a column you declare. Before, `ForeignKey()` created an `account_id` column you never wrote, and the other model needed a `BackRef()` whose name matched its `related_name`. Now you write `account_id` as an ordinary field with `Field(foreign_key=Account)`, and a relation is an optional typed view that names that column. The old declarations are refused by name, with a pointer to this section.

A correct conversion leaves the schema as it was: the same columns, the same `fk_*` constraints, the same join tables. Two changes are the exception: a key column you give a `db_type`, and a many-to-many join column that takes its key's exact storage. The [acceptance check](#explicit-foreign-keys-acceptance) at the end names both and proves the rest.

### The conversion table

Each old declaration has one replacement. The rows use the models of this section: a `Note` belongs to an `Account`, may reply to another `Note`, can carry one `Pin`, and is tagged by any number of `Tag`s.

| Old | New |
| --- | --- |
| `account: Annotated[Account, ForeignKey(related_name="notes", index=True)]` | `account_id: int = Field(foreign_key=Account, index=True)` and `account: Relation[Account] = Forward("account_id")` |
| `reply_to: Annotated["Note", ForeignKey(related_name="replies", nullable=True, on_delete="SET NULL")] = None`, or any optional key: an `Account \| None` annotation, `nullable=True` or `on_delete="SET NULL"` | `reply_to_id: int \| None = Field(default=None, foreign_key="Note", on_delete="SET NULL")` and `reply_to: Relation["Note \| None"] = Forward("reply_to_id")`, keeping the `on_delete` the old key declared |
| `nullable=False` on an `Account \| None` annotation | The required column, `account_id: int = Field(foreign_key=Account)`, and `Relation[Account]` |
| `ForeignKey(renamed_from="owner")` | `renamed_from="owner_id"` on the column |
| `ForeignKey(retired=True)` | `retired=True` on an optional column, `account_id: int \| None = Field(default=None, foreign_key=Account, retired=True)` |
| `replies: Relation[list["Note"]] = BackRef()` | `replies: Relation[list["Note"]] = Reverse("reply_to_id")`, naming the key column on `Note`. A reverse side nothing reads can go, as `Account.notes` does here |
| `pin: "Pin" = BackRef()`, the reverse side of a one-to-one | `pin: Relation[list["Pin"]] = Reverse("note_id")`; `await note.pin` becomes `await note.pin.first()` |
| `notes: Relation[list[Note]] = ManyToMany(related_name="tags")` | `notes: Relation[list[Note]] = ManyToMany(through="tag_notes")`, today's derived `<table>_<field>` join-table name, and on `Note` `tags: Relation[list["Tag"]] = Reverse("notes")` |
| `Field(back_ref=True)`, `Field(many_to_many=True, ...)` | The `Reverse` or `ManyToMany` assignment; a `Field` is always a column |
| `ForeignKey(unique=True, index=True)` | `Field(foreign_key=Account, unique=True)`, with `index=True` dropped. The old form dropped the index the unique one makes redundant; a column that keeps both gets `uq_*` and `idx_*`, an index the old schema did not have |
| An explicit `account_id` field declared beside `ForeignKey` | That field is the key column: give it `foreign_key=Account`, write no second `account_id`, and name it in `Forward("account_id")` |
| A `ManyToMany` from a model to itself | Refused: both join-table columns would be `<table>_id`. The join table becomes a model of its own with two key columns, as the refusal prints |
| A renamed model that declares a `ManyToMany` | The join table keeps its `through=` name. To rename the table too, write the new `through=` and `renamed_from=` the old name |
| `await note.account` | `note.account` after `include()`, or `await note.account.load()` |

In a class that writes its options as `Annotated[..., FerroField(...)]`, write the key the same way, `account_id: Annotated[int, FerroField(foreign_key=Account)]`, with `on_delete=` inside the same `FerroField`; it declares the same column as `Field(foreign_key=Account)` does. `FerroField` takes no `default=`, so an optional key keeps its default after the annotation, `account_id: Annotated[int | None, FerroField(foreign_key=Account, on_delete="SET NULL")] = None`, where the other two styles write `default=None` inside the `Field`.

The `through=` name is the one Ferro derived before, the owning table and the attribute joined by `_`, so the join table keeps its name and the conversion plans nothing for it. Ferro still creates and owns that table.

### The converted models

Here are the relations of this section as they were declared before `0.28`. Each relation line had one valid form, so there is one block:

```python {test=compile reason="shows the declarations before 0.28, which 0.28 refuses"}
class Account(Model):
    notes: Relation[list["Note"]] = BackRef()


class Note(Model):
    account: Annotated[Account, ForeignKey(related_name="notes", index=True)]
    reply_to: Annotated[
        "Note",
        ForeignKey(related_name="replies", nullable=True, on_delete="SET NULL"),
    ] = None
    replies: Relation[list["Note"]] = BackRef()
    pin: "Pin" = BackRef()
    tags: Relation[list["Tag"]] = BackRef()


class Pin(Model):
    note: Annotated[Note, ForeignKey(related_name="pin", unique=True)]


class Tag(Model):
    notes: Relation[list[Note]] = ManyToMany(related_name="tags")
```

The same models in `0.28`, each key a column and each relation naming one:

=== "Assignment"

    ```python
    --8<-- "docs/examples/upgrade_foreign_keys.py:models"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/upgrade_foreign_keys_annotated.py:models"
    ```

`Note.account_id`, `Note.reply_to_id` and `Pin.note_id` are the columns the old form created; their types are the target's primary-key type, with `| None` only on `reply_to_id`, whose relation was optional. The relations themselves are assignments in both styles. `Account` loses its `notes` back-reference: a forward relation no longer needs its other side, and nothing on this page reads it.

### Call sites

The blocks below run inside a session on the four accounts, with Ada's note "First draft", Grace's note "Reply" replying to it, a `Pin` on Ada's note and a `Tag` "draft" on both notes.

**Awaiting a relation.** A forward relation is no longer awaitable, so `await note.account` raises Python's own error:

```python {test=run prelude=upgrade}
note = await Note.where(lambda note: note.body == "First draft").first()
try:
    await note.account
except TypeError as error:
    assert "'Account' object can't be awaited" in str(error)
else:
    raise AssertionError("a relation was awaited")
```

Load the relation with the query instead, and read it as a plain attribute:

```python {test=run prelude=upgrade}
note = await (
    Note.where(lambda note: note.body == "First draft")
    .include(lambda note: note.account)
    .first()
)
assert note.account.name == "Ada Lovelace"
```

Without `include()`, `note.account` is an *unloaded instance*: a real `Account` holding only its key. `await note.account.load()` fills that same object in place. A fresh session shows it, since the outer one already holds Ada:

```python {test=run prelude=upgrade}
async with engines.session():
    note = await Note.where(lambda note: note.body == "First draft").first()
    assert note.account.id == 1
    assert repr(note.account) == "Account(id=1, unloaded)"
    account = await note.account.load()
    assert account is note.account
    assert account.name == "Ada Lovelace"
```

Reading any other column of an unloaded instance raises `InstanceNotLoaded`, naming `include()` and `.load()`.

**A relation keyword in a constructor.** The constructor takes the key column only. `Note(account=ada)` is refused, naming the column to pass:

```python {test=run prelude=upgrade}
ada = await Account.where(lambda account: account.name == "Ada Lovelace").first()
try:
    Note(body="Second draft", account=ada)
except TypeError as error:
    assert str(error) == (
        "Note.account is a relation. Pass the foreign-key column's value, "
        "account_id=account.id"
    )
else:
    raise AssertionError("a relation keyword was accepted")
note = await Note.create(body="Second draft", account_id=ada.id)
assert note.account_id == ada.id
```

The refusal also offers `note.account = ada` when the key column is optional; a required key cannot be left out of the constructor, so it names the column alone.

`create()` takes `account_id=ada.id` as it is, since a type checker does not check its arguments. In a constructor it does: `ada.id` is declared `int | None`, because the id is `None` until the row is saved, and the column wants `int`. Pass `ada.pk`, the saved key typed `int`, and the converted call type-checks:

```python {test=run prelude=upgrade}
ada = await Account.where(lambda account: account.name == "Ada Lovelace").first()
assert ada is not None
note = Note(body="Third draft", account_id=ada.pk)
await note.save()
```

[Building with a related instance](guide/relationships.md#building-with-a-related-instance) shows the three ways to write it.

**Assigning a relation.** On an instance that exists, assigning a relation sets its key column:

```python {test=run prelude=upgrade}
grace = await Account.where(lambda account: account.name == "Grace Hopper").first()
note = await Note.where(lambda note: note.body == "First draft").first()
note.account = grace
assert note.account_id == grace.id
await note.save()
```

**The reverse side of a one-to-one.** Every reverse relation is a query, whatever its cardinality, so `note.pin` reads with `.first()`:

```python {test=run prelude=upgrade}
note = await Note.where(lambda note: note.body == "First draft").first()
pin = await note.pin.first()
assert pin is not None
assert pin.note_id == note.id
```

**`refresh()` on a row that is gone.** It raises `ModelDoesNotExist`, as `.load()` does, where it raised `RuntimeError`:

```python {test=run prelude=upgrade}
alan = await Account.where(lambda account: account.name == "Alan Turing").first()
await Account.where(lambda account: account.name == "Alan Turing").delete()
try:
    await alan.refresh()
except ferro.ModelDoesNotExist:
    pass
else:
    raise AssertionError("refresh() found a deleted row")
```

**A misspelled constructor keyword.** `Model` sets `extra="forbid"`, so an unknown keyword raises `pydantic.ValidationError` instead of being dropped:

```python {test=run prelude=upgrade}
import pydantic

try:
    Account(name="Ada", nmae="x", email="a@example.com", age=1)
except pydantic.ValidationError as error:
    assert "nmae" in str(error)
    assert "Extra inputs are not permitted" in str(error)
else:
    raise AssertionError("a misspelled keyword was accepted")
```

Rows Ferro reads from the database are not affected.

**`Field()`'s keywords.** `Field()` refuses a keyword it does not take, naming the closest option:

```python {test=run prelude=upgrade}
from ferro import Field

try:
    Field(uniqe=True)
except TypeError as error:
    assert str(error) == "Field() got an unknown keyword 'uniqe'. Did you mean 'unique'?"
else:
    raise AssertionError("an unknown keyword was accepted")
```

The old relation keywords, `back_ref`, `many_to_many`, `related_name`, `through` and `reverse_index`, get a refusal of their own instead, with no "Did you mean": a `TypeError` that names the keyword, says what replaces it and links this section. `ManyToMany(related_name=...)` is refused the same way, and `from ferro import ForeignKey` or `BackRef` raises `ImportError` pointing here. Write the `Reverse` or `ManyToMany` assignment from the table.

**Options in `json_schema_extra`.** A field option passed through `json_schema_extra` (`primary_key`, `unique`, `index`, `autoincrement`, `db_type`, `db_check` or `ferro_nullable`) is refused when the class is defined, naming the `Field()` argument to write:

=== "Assignment"

    ```python {test=run prelude=upgrade}
    from ferro import Field, Model

    try:

        class Badge(Model):
            id: int | None = Field(default=None, json_schema_extra={"primary_key": True})

    except TypeError as error:
        assert "Pass primary_key=True to Field()" in str(error)
    else:
        raise AssertionError("an option in json_schema_extra was accepted")
    ```

=== "Annotated"

    ```python {test=run prelude=upgrade}
    from typing import Annotated

    from ferro import Field, Model

    try:

        class Badge(Model):
            id: Annotated[int | None, Field(json_schema_extra={"primary_key": True})] = None

    except TypeError as error:
        assert "Pass primary_key=True to Field()" in str(error)
    else:
        raise AssertionError("an option in json_schema_extra was accepted")
    ```

Write `Field(primary_key=True)`. A JSON schema no longer carries any Ferro option.

**A relation or key column that names a model nobody defines.** In `0.27`, a `ForeignKey` or `ManyToMany` whose target no model answered raised `RuntimeError: Relationship resolution failed: 'Teem' not found` at `connect()`. Now a key column or a relation that names such a model is refused there with a `TypeError` that names the declaration:

=== "Assignment"

    ```python
    --8<-- "docs/examples/upgrade_foreign_keys.py:undefined"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/upgrade_foreign_keys_annotated.py:undefined"
    ```

When one defined model has a close name, as `Team` does here, the refusal prints the line to write:

<!-- prints: upgrade_foreign_keys.py:undefined -->
```text
TypeError: Player.team_id: no model named Teem is defined; define it, or import the module that defines it, before relations resolve. Write: team_id: int = Field(foreign_key="Team")
```

Change any `except RuntimeError` around `connect()` that caught the old error.

**`add()` and `remove()` on a many-to-many.** They take saved instances of the related model, and refuse anything else before a statement is sent: an instance not saved yet raises `ValueError`, and an instance of another model raises `TypeError`. In `0.27`, `add()` bound the unsaved instance's `None` and failed inside the database, `remove()` matched no row and did nothing, and either read another model's `id` and linked or unlinked the row with that key.

**A key column's storage.** A key column must be stored like the key it points at. Before, the column took its storage from the Python type alone, so an `int` column beside a `bigint` key was created as `integer`. That is now refused, naming the `db_type` to add: when the class is defined for a class target, as here, and at `connect()` for a target named by string:

=== "Assignment"

    ```python
    --8<-- "docs/examples/upgrade_foreign_keys.py:storage"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/upgrade_foreign_keys_annotated.py:storage"
    ```

The refusal prints the line to write:

<!-- prints: upgrade_foreign_keys.py:storage -->
```text
TypeError: Entry.ledger_id: Ledger.id is stored as bigint and this column as int. Write: ledger_id: int = Field(foreign_key=Ledger, db_type="bigint")
```

Adding `db_type="bigint"` widens the column, one of the two schema changes the [acceptance check](#explicit-foreign-keys-acceptance) allows.

### Changes outside relations {#changes-outside-relations}

Six more changes in `0.28` reach code that runs today. None is about a foreign key:

- **Bytes over a text column, on Postgres.** A `bytes` or `SecretBytes` field whose live column is a text type such as `varchar` or `text`, or a `str` field whose live column is `bytea`, is refused. `0.27` stored bytes in a text column as their hex text (`\xff006b` for `b"\xff\x00k"`). Now `save()`, `bulk_create()`, `update()` and every fetch that selects the field, `Model.all()` included, raise a `DataError` that names the field and the fix, before any statement is sent. Change the column to the type the model declares with a migration (`ferro migrate new` writes it) or with `connect(migrate_updates=True)`; the next operation on the same connection then succeeds. SQLite stores the bytes as written, so it never refuses.
- **A JSON field loads as its declared type.** A field stored as JSON whose annotation is more than plain `dict` and `list` data, such as a nested Pydantic model, a `set`, a `tuple` or a `list[datetime]`, is fetched as that type. `0.27` handed back what the JSON decoder made: a `dict` for a nested model, a `list` for a `set`, a `str` for a `datetime`. Code that read `product.dimensions["width_mm"]` on a fetched record now reads `product.dimensions.width_mm`, as it always did on a record you constructed. A stored document the type rejects raises on fetch, naming the field.
- **A fetched record lists its fields in declaration order.** `model_dump()` and `model_dump_json()` give a fetched record's keys in the order the model declares them, the order a constructed record has. `0.27` gave them in alphabetical order, the order its `SELECT` lists the columns. This matters only to text you compare.
- **`Model.all()` sends the statement a query sends.** Its `SELECT` now ends in `WHERE TRUE`, as `Model.select().all()` and every other query with no filter does. This matters only to a test that matches logged SQL.
- **Raw SQL binds a UTC time the way `save()` stores it.** A UTC `datetime` or `time` bound to a raw statement is sent ending in `Z` (`2026-03-01T15:00:00Z`), where `0.27` sent `+00:00`. Postgres reads both as the same instant. On SQLite, which compares the text, a raw query binding such a value no longer matches rows that raw SQL wrote in `0.27`. Fix those rows once, for each affected table and column: ``UPDATE t SET col = replace(col, '+00:00', 'Z')``. Rows written by `save()` already end in `Z` and need nothing.
- **A UTC offset with seconds is refused.** A `datetime` or `time` whose UTC offset is not a whole number of minutes, such as `+05:30:15`, raises `ValueError` on `save()`, `bulk_create()`, `update()`, a query literal and a raw bind. `0.27` stored it with the seconds dropped, up to a minute off. Convert the value before the write: `value.astimezone(timezone.utc)`.

### The acceptance check {#explicit-foreign-keys-acceptance}

A converted codebase declares the schema it had. Check it the way your project migrates:

- **With migrations.** `ferro migrate check` prints `ok: models match <head>`, so `ferro migrate new` would plan nothing, and `ferro migrate drift` prints `no drift against <head>`.
- **On auto-migrate.** `await ferro.migrate()` returns a report with no statements:

    ```python {test=run prelude=upgrade}
    report = await ferro.migrate()
    assert report.statements == ()
    ```

Two changes plan a statement, and you review and record each as a migration. One is the widening of a key column that gained a `db_type`. The other is a many-to-many join column whose key is stored as anything but a plain `int`, `str`, `UUID`, `float`, `bool` or `bytes`: a join column now takes its key's exact storage. Take a key declared `db_type="varchar(36)"`, whose join column `0.27` created as `varchar`. On Postgres the column moves to `varchar(36)`, and auto-migrate alters it. On SQLite the two are the same column, since SQLite does not enforce the length: from [`0.29`](#after-028) nothing is planned for it. A key whose type name differs, such as `bigint` over a join column created `integer`, does plan a change on SQLite: auto-migrate leaves the column and warns, naming the two fixes [Upgrading to 0.29](#after-028) shows. Anything else in the plan, such as a dropped `fk_*` constraint, is a declaration the conversion missed.

??? example "Automate this: copy this prompt to your coding agent"

    <!-- shows: a prompt to paste into a coding agent -->
    ```text
    You are helping upgrade a Python codebase to Ferro ORM 0.28.
    Reference: https://ferro-orm.x54.sh/upgrading/#explicit-foreign-keys

    0.28 makes a foreign key a column the model declares. A relation is an
    optional typed view that names that column. A correct conversion changes
    no schema (same columns, same fk_* constraints, same join tables) apart
    from the two kinds of statement step 5 allows.

    Rules for every file you touch:
    - Keep the file's declaration style for the new key column: assignment
      (`account_id: int = Field(foreign_key=Account)`) or Annotated
      (`account_id: Annotated[int, Field(foreign_key=Account)]`). In a class
      that writes its options as `Annotated[..., FerroField(...)]`, write the
      key the same way, `account_id: Annotated[int, FerroField(foreign_key=Account)]`,
      with `on_delete=` inside the same `FerroField`; it declares the same
      column. Relations are always assignments.
    - Give the key column the target's primary-key type. Add `| None` and a
      `None` default only when the old relation was optional, and put the
      default where the file's style puts it: in assignment,
      `account_id: int | None = Field(default=None, foreign_key=Account, on_delete="SET NULL")`;
      in Annotated,
      `account_id: Annotated[int | None, Field(default=None, foreign_key=Account, on_delete="SET NULL")]`;
      in a `FerroField` class, which takes no `default=`, after the
      annotation,
      `account_id: Annotated[int | None, FerroField(foreign_key=Account, on_delete="SET NULL")] = None`.
    - Name each query lambda's parameter after its model in lowercase singular:
      `lambda note: note.account_id == 1`, never `lambda n: ...`.

    1. Convert every declaration (Note belongs to Account, may reply to a
       Note, has one Pin and many Tags; use the codebase's own names):
       - `account: Annotated[Account, ForeignKey(related_name="notes", index=True)]`
         -> `account_id: int = Field(foreign_key=Account, index=True)` and
            `account: Relation[Account] = Forward("account_id")`
       - an optional key: `reply_to: Annotated["Note", ForeignKey(related_name="replies", nullable=True, on_delete="SET NULL")] = None`,
         or any key with an `Account | None` annotation, `nullable=True` or
         `on_delete="SET NULL"`
         -> `reply_to_id: int | None = Field(default=None, foreign_key="Note", on_delete="SET NULL")`
            and `reply_to: Relation["Note | None"] = Forward("reply_to_id")`,
            keeping the on_delete the old key declared (CASCADE when none),
            and the None default where the Rules put it for the file's style
       - `nullable=False` on an `Account | None` annotation
         -> the required column `account_id: int` and `Relation[Account]`
       - `ForeignKey(renamed_from="owner")` -> `renamed_from="owner_id"` on the column
       - `ForeignKey(retired=True)` -> `retired=True` on an optional column
       - `replies: Relation[list["Note"]] = BackRef()`
         -> `replies: Relation[list["Note"]] = Reverse("reply_to_id")`,
            naming the key column on the other model; a BackRef nothing
            reads can be deleted
       - `pin: "Pin" = BackRef()` (one-to-one reverse side)
         -> `pin: Relation[list["Pin"]] = Reverse("note_id")`
       - `notes: Relation[list[Note]] = ManyToMany(related_name="tags")`
         -> `notes: Relation[list[Note]] = ManyToMany(through="tag_notes")`,
            where through= is today's derived join-table name,
            <owning table>_<attribute>, and on Note
            `tags: Relation[list["Tag"]] = Reverse("notes")`
       - `Field(back_ref=True)`, `Field(many_to_many=True, ...)`
         -> the Reverse or ManyToMany assignment; a Field is always a column
       - `ForeignKey(unique=True, index=True)`
         -> `Field(foreign_key=Account, unique=True)`, dropping index=True:
            the old form dropped that index, and a column with both gets
            uq_* and idx_*, an index the old schema did not have
       - an explicit `account_id` field written beside the old ForeignKey
         -> that field is the key column: add foreign_key=Account to it,
            write no second account_id, and name it in Forward("account_id")
       - a ManyToMany from a model to itself is refused, since both
         join-table columns would be <table>_id: make the join table a
         model of its own with two key columns, as the refusal prints
       - a model renamed in the same change keeps its join table's
         through= name; to rename the table too, write the new through=
         and renamed_from= the old name on the ManyToMany
       Import Field, Forward, Reverse, ManyToMany and Relation from ferro;
       ForeignKey and BackRef no longer exist.

    2. Fix the call sites:
       - `await note.account` raises "'Account' object can't be awaited".
         Use `.include(lambda note: note.account)` on the query, or
         `await note.account.load()`.
       - `Note(account=ada)` is refused: pass `account_id=ada.id`. On an
         instance that exists, `note.account = ada` sets the key. In a
         constructor a type checker reads `ada.id` as `int | None`; pass
         `account_id=ada.pk`, the saved key typed `int`. `Note.create(...)`
         takes `ada.id` as it is.
       - A one-to-one reverse side is a query: `await note.pin` becomes
         `await note.pin.first()`.
       - `refresh()` on a row that is gone raises ModelDoesNotExist, not
         RuntimeError; update any `except RuntimeError` around it.
       - Model sets extra="forbid": a misspelled constructor keyword raises
         pydantic.ValidationError. Fix the spelling.
       - Field() refuses an unknown keyword, naming the closest option.
         back_ref, many_to_many, related_name, through and reverse_index
         (and ManyToMany(related_name=...)) get their own TypeError naming
         the replacement and the Reference URL: use the forms from step 1.
       - Field(json_schema_extra={"primary_key": True}) and the other option
         keys (unique, index, autoincrement, db_type, db_check,
         ferro_nullable) are refused: pass them to Field() directly.
       - A key column whose storage differs from its target key's (an int
         column beside a bigint key) is refused, printing the line to write
         with its db_type. Add that db_type.
       - A relation or key column that names a model nobody defines raises
         TypeError at connect(), naming the declaration, where it raised
         RuntimeError ("Relationship resolution failed"). Fix the name or
         import the module that defines the model, and update any
         `except RuntimeError` that caught it.
       - add() and remove() on a many-to-many refuse an unsaved instance
         (ValueError) and an instance of another model (TypeError) before
         any statement. Save the instance first; pass the related model.

    3. Check the changes outside relations:
       - Postgres only: a bytes or SecretBytes field whose live column is
         a text type, or a str field whose live column is bytea, raises DataError
         on save(), bulk_create(), update() and every fetch that selects it,
         Model.all() included. Do not catch it: change the column with a
         migration (`ferro migrate new`) or connect(migrate_updates=True).
       - A JSON field annotated with a nested Pydantic model, a set, a
         tuple, or a list or dict holding datetime, UUID, Decimal or enum
         values is fetched as that type, not as the dict, list or str the
         JSON decoder made. Change
         `record.field["key"]` on a fetched record to `record.field.key`,
         and drop any conversion the code did by hand after a fetch.
       - model_dump() of a fetched record lists keys in field declaration
         order, not alphabetically, and Model.all() logs `SELECT ... WHERE TRUE`. Update tests
         that compare that text.

    4. Report every key column you gave a db_type and every through= name you
       wrote, as file:line.

    5. Run the acceptance check last. With migrations: `ferro migrate check`
       prints `ok: models match <head>` and `ferro migrate drift` prints
       `no drift against <head>`. On auto-migrate: `await ferro.migrate()`
       returns a report whose statements are (). A correct conversion plans
       two kinds of statement only: the widening of a key column that gained
       a db_type, and the retyping of a many-to-many join column to its key's
       exact storage (varchar to varchar(36), say; on SQLite a length alone
       plans nothing). Anything else means a
       declaration is wrong: fix it, do not record it.
    ```

## Upgrading to 0.27

`0.27` adds [generated columns](guide/models-and-fields.md#generated-columns), which ask nothing of you. Three other things can reach a project that runs today:

- **PostgreSQL 17 or newer.** `connect()` refuses an older server with an `InterfaceError` that names its version. Upgrade the server before you upgrade Ferro. SQLite has no version floor.
- **Schema snapshots.** Every snapshot `0.27` writes uses a newer snapshot format, as in [`0.25`](#upgrading-to-025). A `0.26` checkout refuses the first migration that carries one, so finish rolling out `0.27` before anyone runs `ferro migrate new`.
- **Logged SQL on SQLite.** `save()` now ends an `INSERT` that has a value to read back in `RETURNING`. This matters only to a test that matches logged SQL.

## Upgrading to 0.26

Five changes in `0.26` can reach code that runs today. Two show up in a type checker or an import, two in text you compare, and one in the values a secret column stores:

- `Session.query` is now typed: it takes `type[M]` and returns `Query[M]`, so a type checker may flag a call that passes a class that is not a `Model`.
- The undocumented module `ferro.migrations.chunked` is now the private `ferro.migrations._chunk_loop`. `from ferro.migrations import chunked` still imports the [`chunked`](api/migrations.md#ferro.migrations.chunked) decorator, unchanged.
- The `RuntimeError` an operation raises with no database route ends differently. It said "Implicit default-connection routing was removed in v0.13 (deprecated since v0.12); see the sessions migration guide." and now says "Implicit default-connection routing was removed in v0.14 (deprecated since v0.12); see the upgrade guide." Code that matches the message on its old ending needs the new one; a match on its start, `No database route`, still holds.
- `save()` of a new or fetched record, `save(only=...)`, `save(exclude=...)` and `bulk_create()` list their columns in the model's field order. Before, a `bytes` column came last, a fetched record's `save()` followed the order its `SELECT` returned, and `save(only=...)` or `save(exclude=...)` could change order from one run to the next. The order changes no value written; the statement text changes, so a test or a log check that compares captured SQL (the [statement log](guide/connections.md#logging) or `.sql()`) needs its expected text updated. `update()` is unchanged: it lists the columns in the order the call passes them, a `bytes` column included.
- A `SecretStr` or `SecretBytes` field now stores its real value, and a fetched record loads it back as a `SecretStr` or `SecretBytes`. `0.25` wrote the mask `**********` in its place on `save()`, `bulk_create()` and `update()`, and loaded the `str` `**********` back. A row `0.25` saved holds the mask, and the real value cannot be recovered from it: write the value again from its source. A `SecretBytes` column is now binary (`BYTEA` on Postgres, `BLOB` on SQLite); `0.25` created it as `varchar`. Change such a column to the binary type with a migration (`ferro migrate new` writes it) before `0.26` uses it: on Postgres, `0.26` and `0.27` store a `SecretBytes` (or `bytes`) value in a `varchar` column as its hex text (`\xff006b` for `b"\xff\x00k"`), and [`0.28` refuses the operation](#changes-outside-relations) instead. `connect(migrate_updates=True)` changes the column too. SQLite stores the bytes as written.

## Upgrading to 0.25

`0.25` adds [`ferro migrate squash`](reference/cli.md#ferro-migrate-squash-name-from-target), which asks nothing of you. It also writes two things `0.24` cannot read, which matters only while both versions share one migrations directory and one database, as in a rolling deploy:

- **Schema snapshots.** Every snapshot `0.25` writes uses a newer snapshot format. A `0.24` checkout refuses the first migration that carries one, so finish rolling out `0.25` before anyone runs `ferro migrate new`.
- **Inherited rows.** A database that inherited a squash holds rows with `origin = inherited`. A `0.24` runner fails every verb on them with `the tracking table holds a row ferro cannot read (origin)`. A squash is made before a branch merges, so only development databases meet this.

[Deploying migrations](guide/schema/deploying.md) lists the three ways back from the second. Reference: [Squashing a feature branch's migrations](guide/schema/squash.md).

## Upgrading to 0.24

`0.24` rewrites the output of `ferro migrate`. Every verb but `init` now opens with one line naming the database it works on (`default · sqlite:///./app.db`), a terminal gets a headed layout with colour, and a pipe or a CI log gets a plain form with ASCII markers. A script that reads the output needs a look in three places:

- The first line is new. Skip it, or read the exit code instead of the text.
- The one-line results scripts grep for (`ok: models match`, `no drift against`, `nothing to apply`), every refusal sentence and every `warning:` line are unchanged.
- A connection error masks the password as `***`; it used to print `<redacted>`.

`rich` now ships in the `cli` extra, so `pip install "ferro-orm[cli]"` brings it. Reference: [What the output looks like](reference/cli.md#what-the-output-looks-like).

## Upgrading to 0.23

`0.23` makes a server default that no model declares count as drift, and makes Ferro's own migrations tighter about concurrent deploys. Two things ask something of you:

- **A hand-set server default is reported on every start.** Ferro keeps no server default of its own, so a column default someone added with raw SQL is now a *foreign default*. Under `migrate_updates` the pass warns and leaves it; under `migrate_destructive` it drops it on Postgres. `ferro migrate drift` lists it and `ferro migrate baseline` refuses it. Say a hand-set default sits on `seen_at`:

    ```python
    --8<-- "docs/examples/upgrade_foreign_default.py:warning"
    ```

    The pass reports one warning and changes nothing. To silence it, drop the default yourself (`ALTER TABLE "account" ALTER COLUMN "seen_at" DROP DEFAULT` on Postgres), or run the pass with `migrate_destructive=True`. On SQLite only a table rebuild drops a default, so the warning names the hand-written step that does it.

- **A start-up `baseline()` can branch on a type.** Two services that baseline one database at the same moment used to get a plain `MigrationRefused` from the loser. The loser now gets `AlreadyTrackedError`, a subclass, so `except MigrationRefused` still works and you can catch the narrower type. See [An app that migrates at start-up](guide/schema/adopting-migrations.md#an-app-that-migrates-at-start-up).

Also new, and opt-in: [`Field(retired=True)`](guide/schema/renames-and-retirements.md#retiring-a-column) and retired enum labels, which let a column or a label leave in two releases, and [`allow_ahead="expand-only"`](guide/schema/deploying.md), which lets an older release start beside a newer schema. A database whose last migration ran on `0.22` has its steps classed on the first run of `0.23`; [Deploying migrations](guide/schema/deploying.md) says how.

??? example "Automate this: copy this prompt to your coding agent"

    <!-- shows: a prompt to paste into a coding agent -->
    ```text
    You are helping upgrade a Python codebase from Ferro ORM 0.22.x to 0.23.
    Reference: https://ferro-orm.x54.sh/upgrading/#upgrading-to-023

    1. Server defaults: search the repo's SQL and migration files for
       `SET DEFAULT` and `DEFAULT` clauses on columns no Ferro model declares a
       default for. List each as file:line. Do not drop any: I decide between
       dropping the default and keeping it.
    2. Start-up code that calls ferro.migrations.baseline(): if it catches
       MigrationRefused and matches the message text to detect "already
       adopted", change it to catch ferro.migrations.AlreadyTrackedError.
    ```

## Upgrading to 0.22

`0.22` adds Ferro's own migrations, a second migration strategy: the `ferro` command, a project configuration file and numbered migration directories (see [Schema management](guide/schema/overview.md)). Nothing about adopting it is forced, but four things change for code that stays on auto-migrate:

- **A database that has run a migration refuses auto-migrate.** `connect(auto_migrate=…)`, `create_tables()` and `migrate()` raise before any DDL on a database that carries the `_ferro_migrations` tracking table, and the message names the two ways out. A database that never ran a migration, such as a test database, is unaffected. See [One strategy per database](guide/schema/overview.md#one-strategy-per-database).
- **Postgres passes wait under timeouts.** Each DDL statement waits up to `ddl_lock_timeout` (default `5s`) for its table lock and is retried up to ten times. A pass waits up to `lock_timeout` (default `30s`) for another pass or run that holds the run lock, then fails. Set both in the [project configuration](reference/configuration.md#ddl_lock_timeout) if your deploys hold locks longer.
- **`migrate()` and `create_tables()` return a report.** They returned `None`; they now return a `PassReport` of the statements the pass ran. Code that ignored the return value needs no change:

    ```python {test=run prelude=upgrade}
    import ferro

    report = await ferro.migrate()
    assert report.statements == () and report.warnings == ()
    ```

    The database already matched the models, so the pass ran nothing and warned of nothing.

- **A cancelled transaction rolls back.** A `transaction()` interrupted by task cancellation or `KeyboardInterrupt` now rolls back and releases its connection; before, the connection stayed pinned to the dead transaction:

    ```python {test=run prelude=upgrade}
    import asyncio

    from ferro import transaction


    async def work():
        async with transaction():
            await Account.create(name="Ghost", email="ghost@example.com", age=1)
            await asyncio.sleep(10)


    task = asyncio.ensure_future(work())
    await asyncio.sleep(0.3)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert await Account.where(lambda account: account.name == "Ghost").count() == 0
    ```

    The cancelled task left no `Ghost` row behind.

The `ferro` command is in an extra: `pip install "ferro-orm[cli]"`. Reference: [Configuration](reference/configuration.md) and [CLI](reference/cli.md).

## Upgrading to 0.21

`0.21` changes how `NULL` sorts and how a datetime, date, time, UUID or decimal in a query matches what `save()` stored. Both change results without an error.

### `NULL` ordering

An `order_by()` with no `nulls=` now puts `NULL` **last** on every database. It followed each database's own default before: Postgres sorted `NULL` first under `DESC`, and SQLite sorted it first under `ASC`. Name the placement you want, or ask for the database's own:

=== "Before (database default)"

    ```python {test=compile reason="shows the pre-0.21 call, which still runs but now sorts NULL last"}
    accounts = await Account.select().order_by(lambda account: account.seen_at).all()
    ```

=== "After (NULL first, as SQLite sorted it)"

    ```python {test=run prelude=upgrade}
    accounts = await Account.select().order_by(lambda account: account.seen_at, nulls="first").all()
    assert [account.name for account in accounts] == [
        "Grace Hopper",
        "Alan Turing",
        "Ada Lovelace",
        "Linus Torvalds",
    ]
    ```

Grace Hopper has never been seen, so her `seen_at` is `NULL` and she sorts first, ahead of the other three in date order. `nulls="native"` keeps each database's own behaviour, which differs between Postgres and SQLite for `"desc"`, so a query that must return the same pages on both should name `"first"` or `"last"`.

### Query literals

A `datetime`, `date`, `time`, `UUID` or `Decimal` in `where()`, `after()` or `update()` is now sent in the form `save()` writes. On SQLite a `datetime` is stored as text, and the old literal (`2026-03-01T15:00:00+00:00`) never equalled the stored one (`2026-03-01T15:00:00Z`), so an equality or a keyset page could miss its row. Pass the value itself, and drop any hand-formatted string you used to dodge the miss:

```python {test=run prelude=upgrade}
seen = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
by_value = await Account.where(lambda account: account.seen_at == seen).all()
assert [account.name for account in by_value] == ["Ada Lovelace"]
by_text = await Account.where(lambda account: account.seen_at == seen.isoformat()).all()
assert by_text == []
```

The value matches Ada's row. A string from `isoformat()` still misses, because the query sends a string as it is and the stored text ends in `Z`.

??? example "Automate this: copy this prompt to your coding agent"

    <!-- shows: a prompt to paste into a coding agent -->
    ```text
    You are helping upgrade a Python codebase from Ferro ORM 0.20.x to 0.21.
    Reference: https://ferro-orm.x54.sh/upgrading/#upgrading-to-021

    1. Find every order_by() over a nullable column that omits `nulls=`. List
       each as file:line with the column, and ask me whether NULL should sort
       first, last, or follow the database ("native"). Do not guess.
    2. Find every where()/after()/update() that passes a datetime, date, time,
       UUID or Decimal, or a string built from one by isoformat()/str(). Pass the
       value itself. Query lambdas name their parameter after the model in
       lowercase singular: `lambda account: account.seen_at == seen`.
    ```

## Upgrading to 0.18

`0.18` makes a grown enum reach an existing Postgres database. Under `migrate_updates=True`, the pass appends each label the model declares and the live type lacks (`ALTER TYPE … ADD VALUE`), and warns of each live label the model no longer declares. Under plain `auto_migrate=True` an existing enum type is never changed, so a new member passes every test that builds a fresh schema and fails in production with `invalid input value for enum`. If your enums evolve, connect with `migrate_updates=True` or generate the change as a migration. SQLite stores enums as text and needs nothing. Reference: [Evolving enums](guide/schema/auto-migrate.md#evolving-enums-label-addition).

## Upgrading to 0.17.1

`0.17.1` makes the create pass leave existing tables alone: a plain `auto_migrate=True` no longer adds an index to a table that already exists. Add it under `migrate_updates=True`, or in a migration. The same release makes `migrate_updates` read live foreign keys, so a changed `on_delete` is now acted on: Postgres rebuilds the constraint, and SQLite warns, since it cannot alter one in place. Reference: [Applying column changes with `migrate_updates`](guide/schema/auto-migrate.md#applying-column-changes-with-migrate_updates).

## Upgrading to 0.16.3

`0.16.3` refuses a model that declares more than one `primary_key=True` field. The model used to save by its first key and raise when you traversed a relation; it now raises a `TypeError` naming the fields when the class is defined:

=== "Assignment"

    ```python
    --8<-- "docs/examples/upgrade_primary_key.py:refused"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/upgrade_primary_key_annotated.py:refused"
    ```

The class is refused at definition. Keep one primary key and let the other column be unique, as `Account` does:

=== "Assignment"

    ```python
    --8<-- "docs/examples/upgrade_account.py:primary-key"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/upgrade_account_annotated.py:primary-key"
    ```

If the pair of columns together must be unique, declare a [composite unique](guide/models-and-fields.md#composite-uniques). Reference: [Models and fields](guide/models-and-fields.md).

## Releases that need no action

These releases from `0.13` onward change nothing you have to do. Releases with a section above or below ask something of you.

| Release | What it adds | Action |
| --- | --- | --- |
| `0.26.1` | The `ferro.sql` log masks a secret in every statement one operation sends | None |
| `0.21.2` | Alembic revisions create enum types a revision only adds a column of | None |
| `0.21.1` | Alembic downgrades drop the enum types their `create_table` made | None |
| `0.20.0` | `order_by(..., nulls=)` | None; the default moved in `0.21` |
| `0.19.0` | Named table checks (`__ferro_checks__`); Postgres 18's `RESTRICT` error is a `ForeignKeyViolationError` | None |
| `0.17.0` | `.exists()` on a reverse foreign key and `~` negation of any predicate | None |
| `0.16.2` | A self-referential foreign key no longer breaks `CREATE TABLE` ordering | None |
| `0.16.1` | `bulk_create()` splits batches under the backend's bind-parameter limit | None |
| `0.16.0` | Aggregates and grouped aggregates | None |
| `0.13.0` | Ferro warns and skips, rather than reinterpreting, a Postgres column whose `timestamp` or `timestamptz` storage differs from the model | None; the [`0.14` schema defaults](#schema-emission-defaults) build on it |

## Upgrading to 0.15

`0.15` adds JSONB support and makes **JSONB the default storage** for derived json-family fields (`dict`, `list` or a nested model with no `db_type`) on PostgreSQL. Your model definitions do not change; your PostgreSQL columns might. SQLite is unaffected, because both JSON tokens store the same there.

On the first connect with `migrate_updates=True`, each existing plain-`json` column with a derived declaration is rewritten in place (`ALTER … TYPE jsonb USING …`). The values survive, but `jsonb` does not preserve the order of a dict's keys. If your code iterates a field's keys in insertion order, or compares stored JSON text byte for byte, keep plain `json` before you upgrade:

=== "Assignment"

    ```python
    --8<-- "docs/examples/upgrade_keep.py:keep-json"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/upgrade_keep_annotated.py:keep-json"
    ```

The column stays plain `json`, and `0.15` writes no migration for it. `db_type="jsonb"` stays valid and states the default. Alembic autogenerate proposes the same type changes; review the migration instead. Reference: [JSON storage](guide/models-and-fields.md#json-storage-json-and-jsonb).

??? example "Automate this: copy this prompt to your coding agent"

    <!-- shows: a prompt to paste into a coding agent -->
    ```text
    You are helping upgrade a Python codebase from Ferro ORM 0.14.x to 0.15.
    Reference: https://ferro-orm.x54.sh/upgrading/#upgrading-to-015

    The one breaking change: derived dict/list/nested-model fields now store as
    JSONB on PostgreSQL (previously plain json). On the first connect with
    migrate_updates=True, each existing plain-json column with a derived
    declaration is rewritten in place with ALTER ... TYPE jsonb USING ... —
    values survive, but jsonb does not preserve dict key order.

    For each model field whose annotation is dict/list/a nested Pydantic model
    and which has NO explicit db_type:
    1. If the code iterates that field's keys relying on insertion order, or
       compares stored JSON text byte-for-byte, add db_type="json" to keep
       plain-json storage (zero migration).
    2. Otherwise leave it — the one-time ALTER upgrades it to JSONB.

    List every affected field as file:line with your keep/upgrade call and let
    me review before connecting to production with migrate_updates=True.
    Alembic users: autogenerate will propose the same type changes; review the
    migration instead.
    ```

## Upgrading to 0.14

`0.14` makes the mutation surface strict, so no write silently does more or different work than you asked. It routes every database failure through a typed exception hierarchy, derives column types and names in one place for the runtime emitter and the Alembic bridge, and **removes** the operator-style predicates, the `col()` bridge and implicit connection routing that `0.12` deprecated. Your model definitions do not change.

??? example "Automate this: copy this prompt to your coding agent"

    <!-- shows: a prompt to paste into a coding agent -->
    ```text
    You are helping upgrade a Python codebase from Ferro ORM 0.13.x to 0.14.
    Reference: https://ferro-orm.x54.sh/upgrading/#upgrading-to-014

    Work in two passes. Do NOT open a PR until I have reviewed Pass 2.

    PASS 1 — mechanical replacements (safe to apply directly):
    1. Query predicates: replace operator-style `where(Model.field == value)` and any
       `col(...)` bridges with lambda predicates named after the model in lowercase
       singular, e.g. `where(lambda account: account.field == value)`. `order_by`
       takes a lambda or a validated column-name string. Operator style and
       `col()` were removed in 0.14.
    2. Connection routing: any ORM or raw call that ran outside a session
       (`Account.all()`, `ferro.execute(...)` with no active session) must run
       inside `async with ferro.engines.session("name"):`. Unsessioned calls now
       raise.
    3. Exceptions: replace `except RuntimeError` / `except ConnectionError` handlers
       around Ferro calls with the typed hierarchy from `ferro` (e.g.
       `UniqueViolationError`, `OperationalError`, `InterfaceError`). Match on type,
       not on driver-message text.

    PASS 2 — semantic changes (DO NOT rewrite; list each site as file:line and ask me):
    4. `Model.create(...)` and `instance.save()` no longer upsert. For each call site,
       tell me whether the code RELIED on the old overwrite-on-conflict behavior. If it
       did, I decide between `Model.upsert(...)` / `save(on_conflict="update")` and
       catching `UniqueViolationError`. Do not guess.
    5. `.limit()` / `.offset()` chained into `.update()` / `.delete()` now raise. List
       each site — bounding a mutation requires fetching primary keys first, and only I
       know whether the bound was intentional.
    6. Schema-emission defaults changed for derived types (plain `datetime` ->
       timestamptz, Enum -> native enum, `datetime.time` -> time). Auto-migrate refuses
       to rewrite existing columns and warns. For each affected model, list it and ask
       me to choose keep (`db_type=...`) vs a reviewed migration.

    VERIFY after Pass 1:
    - Run the test suite.
    - Run `pytest -W error::DeprecationWarning`. This catches the deprecation-based
      changes ONLY — items 4, 5, and 6 are silent and will not appear here.
    - Grep helper: grep -rn "\.limit(\|\.offset(" --include="*.py" src/ | grep "delete()\|update("

    Report a summary: what you changed in Pass 1, and the Pass 2 sites awaiting my decision.
    ```

### Operator predicates and `col()` {#predicates-operator-style-and-col-are-gone}

`where()` accepts only lambda predicates. Operator-style predicates (`Account.age >= 18`) and the `col()` bridge, both deprecated in `0.12`, are removed. Class attributes are no longer replaced with a field proxy, so `Account.age` at class scope raises `AttributeError` under normal Pydantic semantics. `order_by()` takes a lambda (`order_by(lambda account: account.seen_at, "desc")`) or a validated column-name string (`order_by("seen_at", "desc")`):

=== "Before (removed)"

    ```python {test=compile reason="shows the pre-0.14 operator style, which now raises"}
    adults = await Account.where(Account.age >= 40).all()
    admins = await Account.where(Account.role == "admin").all()
    ```

=== "After"

    ```python {test=run prelude=upgrade}
    adults = await Account.where(lambda account: account.age >= 40).order_by("name").all()
    assert [account.name for account in adults] == ["Alan Turing", "Grace Hopper"]
    admins = await Account.where(lambda account: account.role == Role.ADMIN).all()
    assert [account.name for account in admins] == ["Ada Lovelace"]
    ```

Both queries return the same rows they always did; only the predicate spelling changed. Reference: [Typed query predicates](concepts/query-typing.md).

### Session routing {#connection-routing-requires-a-session}

Unqualified operations (`Account.all()`, `ferro.execute(...)`) used to fall back to an implicit default connection. That fallback is removed. Wrap request- or task-scoped work in a session, so routing, the identity map and transactions are explicit and isolated under concurrency. A call with no active session and no `using=` raises `RuntimeError`; an explicit `using=` that names a different connection than the ambient session raises `ValueError`:

=== "Before (removed)"

    ```python {test=compile reason="shows the pre-0.14 implicit routing, which now raises RuntimeError"}
    import ferro

    accounts = await Account.where(lambda account: account.active == True).all()
    await ferro.execute("UPDATE account SET active = 1")
    ```

=== "After (ambient session)"

    ```python {test=run prelude=upgrade}
    import ferro

    async with ferro.engines.session():
        accounts = await Account.where(lambda account: account.active == True).all()
        await ferro.execute("UPDATE account SET active = 1")
        assert len(accounts) == 3
    ```

The session routes both calls to its connection, and the query returns the three active accounts. Reference: [Identity map](concepts/identity-map.md) and [Sessions](guide/connections.md#sessions).

### `create()` on a primary-key conflict

`create()` used to compile to `INSERT … ON CONFLICT (pk) DO UPDATE`, so a duplicate primary key silently **replaced** the existing row. It is a plain `INSERT` now: a duplicate raises [`UniqueViolationError`](api/exceptions.md) and the stored row stays as it was:

=== "Before (silent clobber)"

    ```python {test=compile reason="shows the pre-0.14 create(), which overwrote the stored row"}
    await Account.create(id=1, name="Ada", email="ada@example.com", age=1)
    ```

=== "After (insert or update, explicit)"

    ```python {test=run prelude=upgrade}
    account = await Account.upsert(id=1, name="Ada Lovelace", email="ada@example.com", age=37)
    assert account.age == 37
    ```

=== "After (insert only)"

    ```python {test=run prelude=upgrade}
    from ferro import UniqueViolationError

    try:
        await Account.create(id=1, name="Ada", email="ada@example.com", age=1)
    except UniqueViolationError:
        ada = await Account.where(lambda account: account.id == 1).first()
        assert ada.age == 36  # the stored row is untouched
    else:
        raise AssertionError("create() overwrote the stored row")
    ```

`upsert()` replaces the row; `create()` raises and leaves Ada at 36. Reference: [Mutations](guide/mutations.md).

### `save()` and upserts

`save()` now tracks whether the instance has been persisted: a new instance is inserted, and a fetched or previously saved instance is updated by primary key. Two consequences for code written against the old behaviour:

- Saving a *new* instance whose primary key is taken raises `UniqueViolationError` instead of overwriting the stored row.
- Saving a *persisted* instance whose row was deleted underneath raises `ModelDoesNotExist` instead of silently re-inserting it.

Where you used `save()` on purpose to insert or update, say so:

=== "Before (every save upserted)"

    ```python {test=compile reason="shows the pre-0.14 save(), which upserted every call"}
    account = Account(id=2, name="Grace Hopper", email="grace@example.com", age=46)
    await account.save()  # inserted or replaced, whichever applied
    ```

=== "After (explicit upsert)"

    ```python {test=run prelude=upgrade}
    account = Account(id=2, name="Grace Hopper", email="grace@example.com", age=46)
    await account.save(on_conflict="update")
    grace = await Account.where(lambda account: account.id == 2).first()
    assert grace.age == 46
    ```

The save updated Grace's row. The conflict target is the primary key only, and the whole row is written on update; see [Upsert](guide/mutations.md#upsert).

### `limit()` and `offset()` on mutations

Portable SQL has no `DELETE … LIMIT`. The pagination used to be silently dropped, so the mutation touched **every** matching row. `update()` and `delete()` now raise `ValueError` when the query carries `limit()` or `offset()`. To mutate a bounded subset, fetch primary keys first:

=== "Before (limit silently ignored)"

    ```python {test=compile reason="shows the pre-0.14 behaviour, which deleted every active account"}
    await Account.where(lambda account: account.active == True).limit(2).delete()
    ```

=== "After (bounded by a primary-key set)"

    ```python {test=run prelude=upgrade}
    try:
        await Account.where(lambda account: account.active == True).limit(2).delete()
    except ValueError:
        pass  # the bounded delete is refused
    else:
        raise AssertionError("delete() accepted limit()")

    batch = await Account.where(lambda account: account.active == True).order_by("id").limit(2).all()
    ids = [account.id for account in batch]
    await Account.where(lambda account: account.id.in_(ids)).delete()
    remaining = await Account.select().order_by("id").all()
    assert [account.name for account in remaining] == ["Alan Turing", "Linus Torvalds"]
    ```

The delete removed Ada and Grace, the first two active accounts, and no others. Reference: [Mutations](guide/mutations.md).

### Typed exceptions

Database failures raise a hierarchy rooted at [`ferro.FerroError`](api/exceptions.md) instead of bare `RuntimeError` or `ConnectionError`. Broad handlers keep working during the move (`FerroError` is still an `Exception`), but match on the type:

=== "Before"

    ```python {test=compile reason="shows the pre-0.14 handler, which matched driver text"}
    try:
        await account.save()
    except RuntimeError as error:
        if "unique" in str(error).lower():  # matching driver text
            ...
    ```

=== "After"

    ```python {test=run prelude=upgrade}
    from ferro import UniqueViolationError

    try:
        await Account(id=1, name="Dup", email="dup@example.com", age=1).save()
    except UniqueViolationError as error:
        assert error.driver_message  # error.sqlstate and error.constraint carry detail
    else:
        raise AssertionError("a taken primary key was accepted")
    ```

The handler runs on the type, with the driver's text kept as `driver_message`. `connect()` failures are `ferro.OperationalError` (server or environment) or `ferro.InterfaceError` (bad scheme or configuration) instead of `ConnectionError`. Reference: [Exceptions](api/exceptions.md).

### Schema-emission defaults {#schema-emission-defaults}

`0.14` also derives column types and artifact names in one place for the runtime emitter and the Alembic bridge. Three storage defaults change for *derived* types (fields with no explicit `db_type`). **Auto-migrate never rewrites an existing column silently**: where an older emitter built your database, Ferro warns and skips, and you choose between keeping the old storage and converting with a reviewed migration (a hand-written step in `ferro migrate`, or an Alembic revision).

#### Plain `datetime` fields are timezone-aware

The Alembic bridge used to map a plain `datetime` field to a naive `timestamp`; the runtime already used `timestamptz`. Both now emit `timestamptz`. If your schema has naive `timestamp` columns, auto-migrate refuses the conversion and warns. Keep the column naive by declaring it:

=== "Assignment"

    ```python
    --8<-- "docs/examples/upgrade_keep.py:keep-timestamp"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/upgrade_keep_annotated.py:keep-timestamp"
    ```

The column stays `timestamp` and the warning goes away. To convert it instead, run this in a reviewed migration, with your source time zone in place of `UTC`:

```sql
ALTER TABLE "account"
    ALTER COLUMN "seen_at" TYPE timestamptz
    USING "seen_at" AT TIME ZONE 'UTC';
```

The statement reads each stored value as UTC and rewrites the column as `timestamptz`.

#### Enum fields are native Postgres enums

The runtime emitter used to store an `Enum` field as `varchar`; the Alembic bridge already emitted a native enum type. Both now emit the native type, created idempotently (on SQLite the column is `varchar(<longest label>)`). If your schema has `varchar` enum columns, auto-migrate refuses the conversion and warns. Keep the text storage, with its check, by declaring it:

=== "Assignment"

    ```python
    --8<-- "docs/examples/upgrade_keep.py:keep-varchar"
    ```

=== "Annotated"

    ```python
    --8<-- "docs/examples/upgrade_keep_annotated.py:keep-varchar"
    ```

The column stays text, and `db_check=True` keeps its `CHECK` over the labels. To convert it, run this in a reviewed migration:

```sql
CREATE TYPE "role" AS ENUM ('admin', 'member');
ALTER TABLE "account"
    ALTER COLUMN "role" TYPE "role" USING "role"::"role";
```

The statement creates the enum type and casts each stored label into it.

#### `datetime.time` fields store as `time`

The runtime emitter used to store a `datetime.time` field as `varchar` (the bridge already said `TIME`). Both now emit `time`. A `time` annotation accepts no text `db_type`, so there is no declaration that keeps the old column: auto-migrate refuses the conversion and warns, and you convert with a reviewed migration that casts explicitly, as in `ALTER COLUMN "starts" TYPE time USING "starts"::time`.

#### Constraint and index names

- **Foreign keys are named** (`fk_<table>_<col>_<to_table>`) in the DDL of both emitters. Existing databases need no action: Alembic autogenerate compares foreign keys by signature, not name.
- **Single-column uniques become named unique indexes** (`uq_<table>_<col>`), the shape composite uniques always had. On an existing database auto-migrate adds the named index (`CREATE UNIQUE INDEX IF NOT EXISTS`, additive and idempotent); the old inline artifact (on Postgres, `account_email_key`) stays as a redundant duplicate until you drop it:

    ```sql
    ALTER TABLE "account" DROP CONSTRAINT account_email_key;
    ```

- **Identifiers longer than 63 characters truncate the same way** on both emitters. PostgreSQL used to truncate some of them silently.
- **SQLite declared types use SQLAlchemy's spellings** (`DATETIME`, `DATE`, `TIME`, `CHAR(32)`, `JSON`, `NUMERIC`), and primary-key columns carry an explicit `NOT NULL`. Existing SQLite databases need no action, because type affinity makes the storage identical; only new tables show the new spellings.

### Changed surfaces

| Surface | `0.13` behaviour | `0.14` behaviour | What you do |
| --- | --- | --- | --- |
| `Model.create(**fields)` on an existing primary key | Replaced the row | Raises `UniqueViolationError` | `Model.upsert(...)` if you wanted replace |
| `instance.save()` on a new instance with a taken primary key | Replaced the row | Raises `UniqueViolationError` | `save(on_conflict="update")` |
| `instance.save()` after the row was deleted | Re-inserted it | Raises `ModelDoesNotExist` | Catch it and `create()` again if intended |
| `query.limit(...).update()` or `.delete()` | Ignored the pagination | Raises `ValueError` | Fetch primary keys, mutate by that set |
| Database failures | `RuntimeError` with driver text | Typed `FerroError` subclasses | Catch by type |
| Plain `datetime` field (Alembic bridge) | Naive `timestamp` | `timestamptz` | Keep with `db_type="timestamp"`, or convert with `USING … AT TIME ZONE` |
| Enum field (runtime emitter) | `varchar` | Native Postgres enum | Keep with `db_type="text"`, or convert with `USING col::<enum>` |
| `datetime.time` field (runtime emitter) | `varchar` | `time` | Convert with a reviewed `USING` cast |
| Foreign keys | Anonymous | Named `fk_<table>_<col>_<to_table>` | Nothing; names are not compared |
| Single-column unique | Inline column `UNIQUE` | Named `uq_<table>_<col>` unique index | Optionally drop the old inline constraint |

## Upgrading to 0.12

`0.12` is the first release built on Ferro's IR-first architecture: query execution, schema and migration planning, codecs, hydration and connection routing all flow through one shared intermediate representation instead of several independent code paths. One source of truth removes whole classes of drift bugs, and gives predictable schema diffs, identical bind and null semantics across SQLite and PostgreSQL, and explicit session-scoped runtime state. Your model definitions do not change; a few APIs are called differently.

`0.12` introduced these as **deprecation warnings**; the removals landed in `0.14`, see [Upgrading to 0.14](#upgrading-to-014).

??? example "Automate this: copy this prompt to your coding agent"

    <!-- shows: a prompt to paste into a coding agent -->
    ```text
    You are helping upgrade a Python codebase from Ferro ORM 0.11.x to 0.12.
    Reference: https://ferro-orm.x54.sh/upgrading/#upgrading-to-012

    All 0.12 changes are deprecation-based and safe to apply mechanically. Apply them,
    then verify.

    1. Query predicates: replace operator-style `where(Model.field == value)` with
       lambda predicates named after the model in lowercase singular:
       `where(lambda account: account.field == value)`. (These were removed
       outright in 0.14 — if you are upgrading past 0.12, prefer lambdas now.)
    2. Connection routing: wrap request/task-scoped ORM and raw operations in
       `async with ferro.engines.session("name"):` instead of relying on implicit
       default-connection routing.
    3. Alembic metadata: replace
       `from ferro.migrations.alembic import _build_sa_table, _map_to_sa_type`
       with `from ferro.migrations import get_metadata; target_metadata = get_metadata()`
       in your Alembic env.py.

    VERIFY:
    - Run the test suite.
    - Run `pytest -W error::DeprecationWarning`; a clean run means no deprecated
      0.12-era surfaces remain on the paths you exercise.
    ```

### Alembic metadata from `get_metadata()`

The private helpers `ferro.migrations.alembic._build_sa_table` and `ferro.migrations.alembic._map_to_sa_type` were removed in `0.14`. Schema metadata comes from the public `get_metadata()` entry point; use it in your Alembic `env.py`:

=== "Before (removed)"

    ```python {test=compile reason="shows the removed private helpers"}
    from ferro.migrations.alembic import _build_sa_table, _map_to_sa_type
    ```

=== "After"

    ```python {test=run prelude=upgrade}
    from ferro.migrations import get_metadata

    target_metadata = get_metadata()
    assert target_metadata is not None
    ```

`target_metadata` is the SQLAlchemy metadata Alembic compares against. Reference: [Alembic](guide/schema/alembic.md).

### Deprecations of 0.12

| Deprecated in `0.12` | Replacement | Status |
| --- | --- | --- |
| `Model.where(Model.field OP value)` and `col()` | `where(lambda account: …)` | Removed in `0.14`, see [Operator predicates](#predicates-operator-style-and-col-are-gone) |
| Unqualified operations outside an active session | `async with ferro.engines.session("name")` | Removed in `0.14`, see [Session routing](#connection-routing-requires-a-session) |
| `ferro.migrations.alembic._build_sa_table` | `ferro.migrations.get_metadata()` | Removed in `0.14`, see [Alembic metadata](#alembic-metadata-from-get_metadata) |
| `ferro.migrations.alembic._map_to_sa_type` | `ferro.migrations.get_metadata()` | Removed in `0.14`, see [Alembic metadata](#alembic-metadata-from-get_metadata) |
