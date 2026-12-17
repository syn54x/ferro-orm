---
title: Derived-type & naming decision table (FF-B)
type: pattern
tags: [convention, invariant, schema, migrations, enum, naming, alembic, sea-query]
related_files:
  - AGENTS.md
  - crates/ferro-ddl-lowering/src/lib.rs
  - src/ferro/migrations/alembic.py
  - src/ferro/ir/compiler.py
  - crates/ferro-migrate/src/emit.rs
related_issues: [141, 154, 614]
captured: 2026-07-02
---

## Problem

I-1 requires byte-identical DDL from the Rust and Alembic emitters, but two
vocabularies were still multi-sourced: **derived type lowering** (what storage a
field gets when the user sets no `db_type`) and **artifact naming**. Each side
kept its own copy, and the copies drifted — a plain `datetime` field lowered to
`timestamptz` from Rust but timezone-naive `sa.DateTime()` from the bridge; an
`Enum` field lowered to a native Postgres enum from the bridge but `varchar`
from Rust; Python's single-column name helpers had no 63-char truncation guard
while Rust's did. Every drift is a phantom diff (or worse, a wrong column type)
on Postgres, where the sqlite-only parity sentinel could not see it.

## Takeaway

**One decision table per domain, one owner, every emitter consumes it.**
Derived type lowering is decided by `ferro_ddl_lowering::canonical_from_parts`
(scalar cascade) plus enum resolution (`resolve_column_storage`, FF-B B2);
artifact names are built only by the `ferro-ddl-lowering` helpers, exposed to
Python over `_core` FFI. Parity tests demote to regression sentinels over the
shared code — nothing re-implements the rules.

## Where the logical type comes from

`logical_type` and `format` are read from the field's own annotation, the type
the field stores, and never from the model's JSON schema. Two fields that store
a `list[str]` are the same JSON column, whatever their validators accept:

```python
def split(value):
    return value.split(",") if isinstance(value, str) else value


class Typed(Model):
    id: int | None = Field(default=None, primary_key=True)
    tags: Annotated[
        list[str], BeforeValidator(split, json_schema_input_type=str | list[str])
    ] = []
```

`Typed.tags` is `json` (`jsonb` on Postgres) and hydrates as a list. Neither
side of the model's schema can say that:

- The validation side (`model_json_schema()`) says what the field accepts.
  With `json_schema_input_type=str | list[str]` that is a string or an array,
  and with `Json[list[str]]` it is a string, so the column was text and the
  value came back as the str `'["x"]'` (#1062).
- The serialization side (`model_json_schema(mode="serialization")`) says what
  the field prints. A `field_serializer` or `PlainSerializer` would change the
  column, a `Decimal` column would be text, and a `@computed_field` would
  become a column.

`build_column_specs` therefore takes the type facts from the schema of the
field's **stored form** (`_stored_form` and `_stored_type` in
`src/ferro/columns.py`): the annotation, with the metadata Pydantic moved into
the field put back, minus what says what the field accepts (a validator, the
`Json` marker) and Ferro's own `FerroField`. Metadata that describes the
stored value stays, so `UUID4` (`Annotated[UUID, UuidVersion(4)]`) keeps the
`uuid4` format, at the top of a field and inside `UUID4 | None` alike. A UUID
version alias (`UUID1`, `UUID3` to `UUID8`) is still a `uuid` column, as a plain
`UUID` is: the version is what the field accepts, like `min_length` on a `str`,
and the stored value is a UUID either way. `_logical_type` reads every `uuidN`
format as the logical type `uuid` (#1084; through `0.33` they were `varchar`
and fetched as a `str`). The model's schema still decides which fields are
columns, and gives each its default and enum values.

The stored form is read for the column's type only. The adapter a JSON column
hydrates through is built per field from the field's own annotation, with none
of its metadata: a fetch reads a stored value, so no validator or constraint
runs on it, and `Lo | Hi` and `Hi | Lo` (equal in Python, so they share a
cached schema) each validate in the order written.

Two cases follow from "the type the field stores":

- **A union is typed from all of its members** (`_stored_logical_type`, #1076).
  Each member that is not `None` gets the logical type it would have as a
  column of its own. One `json` member makes the column `json`, whichever
  member comes first (`int | Cat` and `Cat | int` are the same column);
  members stored alike share their type; members stored as different column
  types (`float | int`, `str | int`) raise `TypeError` at class definition,
  naming the two types and the fix. A member written `Annotated[T, ...]` is
  read in its stored form, as a field is, so a validator inside a union
  changes nothing either.
- **An annotation with no type of its own leaves the column to the field's
  schema.** `Any`, and a class Pydantic has no schema for, say nothing; when
  such a field has a column at all, its metadata is the type's definition
  (`WithJsonSchema({"type": "integer"})`, `GetPydanticSchema(...)`), and the
  model's schema is the only place that is written. A field whose annotation
  and schema are both silent (`payload: Any`) keeps the
  `unknown logical_type` refusal.

## The derived-type decision table

`db_type` (explicit) always wins, via `db_type_token_to_canonical`. Otherwise
`(logical_type, format)` decides:

| `(logical_type, format)`        | Canonical storage | Postgres           | SQLite declared type |
| ------------------------------- | ----------------- | ------------------ | -------------------- |
| `("string", "date-time")`       | `TimestampTz`     | `timestamptz`      | `DATETIME`           |
| `("datetime", _)`               | `TimestampTz`     | `timestamptz`      | `DATETIME`           |
| `("string", "date")` / `("date", _)` | `Date`       | `date`             | `DATE`               |
| `("time", _)` / `("string", "time")` | `Time` *(FF-B: was `Varchar`)* | `time` | `TIME`     |
| `("string", "uuid")` / `("uuid", _)` | `Uuid`       | `uuid`             | `CHAR(32)`           |
| `(_, "decimal")` / `("decimal", _)` | `Decimal`     | `numeric`          | `NUMERIC`            |
| `("string", "binary")` / `("binary", _)` | `Blob`   | `bytea`            | `blob`               |
| `("json" \| "object" \| "array", _)` | `Json`       | `json`             | `JSON`               |
| `("integer", _)`                | `Integer`         | `integer`          | `integer`            |
| `("number", _)`                 | `Double`          | `double precision` | `double`             |
| `("boolean", _)`                | `Integer` (SQLite) / `Boolean` (PG) | `boolean` | `integer`  |
| `("string", _)`                 | `Varchar(None)`   | `varchar`          | `varchar`            |
| unknown                         | error at the FFI boundary — never a silent varchar fallback |

An **encoded field** (`Base64Bytes`, `Base64Str`, any `EncodedBytes` or
`EncodedStr`) is a `("string", _)` column: it stores the text Pydantic dumps,
the encoder's output, and never the decoded value the field holds (#1065). A
write binds the dump (`_raw_bound_fields` leaves such a field to it, where a
plain `bytes` field binds raw), and a fetch decodes through the `encoded`
hydration converter (`ColumnSpec.encoded_adapter`, `read_encoded_text`), which
refuses a stored value that is not text or does not decode: through `0.30` a
bytes value was bound raw. A filter or `update()` literal is the stored text
and is bound as given.

The SQLite declared spellings are **SQLAlchemy's** (FF-B B5): sea-query's
`*_text` defaults (`timestamp_with_timezone_text`, `uuid_text`, `json_text`,
`date_text`, `time_text`, `real` for decimal) reflected as bare `TEXT`/`REAL`
under SQLAlchemy and produced phantom `modify_type` diffs in the sentinel.
SQLite's type affinity makes the storage classes identical either way, so
an existing database still stores and reads the same values. Its type names
are not the model's, though, and since #614 the reconciliation pass reports
every such column on every pass (`SQLite cannot change a column's type in
place`): a live `json_text` reads as `text` against `JSON`, a live `real`
as `double` against `NUMERIC`. The warning prints the name the table holds
(`has type 'json_text' but the model expects 'JSON'`), from the live
`foreign_type_names` fact, and the expected type from
`sqlite_column_type`, the one storage decision in SQLite's spelling (#997). The pass's own comparison, which read both as
one storage class and stayed silent, is gone. The warning clears once the
column carries the name the model expects (the upgrade guide's "After
0.28" section shows the column swap). PK columns
also carry an explicit `NOT NULL` — SQLite's PRAGMA otherwise reports an
`INTEGER PRIMARY KEY` as nullable, which read back as a phantom nullability
diff; the IR compiler clamps PK `nullable` to `false` accordingly.

**On SQLite a declared length is not schema** (#614, ADR-0034 as amended).
SQLite does not enforce the length in `varchar(n)` or `char(n)`, so
`varchar(8)` and `varchar` are the same column there: an enum column created
`varchar(8)` and redeclared `str`, or given a label of 11 characters, is no
change. One function decides whether a column's type changed,
`schema_columns_storage_drift`, and it leaves the length out on SQLite; the
live read (`information_schema_to_db_type_token`) reports `VARCHAR(n)` as
`varchar`. The reconciliation pass has no comparison of its own
(`sqlite_type_storage_drift` is gone): it warns for every type change the
planner plans. A change of type name is still a change, so a live `text`
column under a `str` field (`varchar`) is planned, warned about by the pass
and rebuilt by a migration once the database has adopted migrations. Postgres enforces the length and still
compares it.

**Enum fields** (IR `enum_values` present, no explicit `db_type`) are not a
scalar row: on **Postgres** they lower to a **native enum type** named
`enum_type_name` (the Python enum class name, lowercased; falls back to the
column name), created idempotently before the table; on **SQLite** they lower
to `varchar(max label length)` — byte-matching what SQLAlchemy renders for
`sa.Enum(*labels, name=...)` on each backend. The runtime CRUD path already
speaks native enum (bind casts, text-cast projection); FF-B makes the Rust
*emitter* match the bridge, which already emitted `sa.Enum`. Rationale for
native enum as the default: the metaclass has always treated it as the
contract (`db_check` without `db_type` is rejected as "redundant on default
(native enum) storage"), and the native type enforces the closed domain in the
database itself. `db_check` therefore only exists for explicit scalar
`db_type` overrides.

Int-enum labels are **stringified** (`{"1", "2", "3"}`) — this is the
already-shipped bridge behavior (pinned by
`test_standard_enum_generates_with_name`); Rust matches it.

**`DROP TYPE` / enum-label cleanup is out of scope.** Emission is additive: an
orphaned enum type left behind by a dropped column/table is harmless and its
removal belongs in a reviewed migration, not auto-migrate.

## The artifact-naming table

All builders live in `crates/ferro-ddl-lowering/src/lib.rs` and are exposed to
Python as `_core._ddl_*`. Guards cut by **bytes**, as Postgres does, to 63:
`truncate_identifier_bytes` keeps the first bytes that fit with the suffix and
never splits a character. For an ASCII name a byte is a character, so the cut
is the one the old character-counted guard made.

| Artifact             | Format                          | Guard (>63 bytes)      |
| -------------------- | ------------------------------- | ---------------------- |
| Single-column index  | `idx_<table>_<col>`             | first 59 bytes + `_idx` |
| Composite index      | `idx_<table>_<col1>_<col2>...`  | first 59 bytes + `_idx` |
| Single-column unique | `uq_<table>_<col>`              | first 60 bytes + `_uq`  |
| Composite unique     | `uq_<table>_<col1>_<col2>...`   | first 60 bytes + `_uq`  |
| Check (`db_check`, table check) | `ck_<table>_<col>` / `ck_<table>_<suffix>` | first 60 bytes + `_ck` |
| Foreign key          | `fk_<table>_<col>_<to_table>`   | first 60 bytes + `_fk`  |
| Row policy           | `rls_<table>_<name>`            | first 59 bytes + `_rls` |

"First n bytes" backs off to the last whole character, so a cut name can be a
byte or more shorter than 63.

**Two artifacts that derive one name are refused, never made unique**
(ADR-0078). The IR compiler raises `TypeError` naming both fields, column
groups or tables, the shared name and the rename that fixes it: two names of
one family on one table when the schema compiles (class definition, or
relationship resolution for a join table), and an `idx_` or `uq_` name shared
by two tables when the model set is assembled, before any DDL, since index
names are one namespace across the schema on both databases. `fk_` and `ck_`
names belong to their table and are compared only within it.

**Single-column uniques are standalone named unique indexes** (`CREATE UNIQUE
INDEX "uq_..."`), not inline column `UNIQUE` and not table-level constraints.
Why: sea-query's create API has no table-level unique, SQLite's ALTER path can
*only* ever add uniques as indexes, and the migrate-updates sentinel requires a
migrated DB to be indistinguishable from a fresh one — so the index shape is
the only one that can be identical across fresh-create, ALTER, and both
backends. The bridge mirrors this by emitting explicit `sa.Index(name, col,
unique=True)` instead of `Column(unique=True)` (which SQLAlchemy materializes
as a differently-shaped `UniqueConstraint`). This resolves
`docs/solutions/issues/sa-vs-rust-unique-constraint-shape.md` (Option A).

**Foreign keys are always named** — both emitters render
`SchemaForeignKey.name`. Two facts discovered while wiring this:

- **Alembic never compares FK names**: autogenerate matches FKs by unnamed
  signature (`alembic/autogenerate/compare/constraints.py:643`, alembic
  1.18.1, `c.unnamed` / `unnamed_no_options`). Adopting named FKs on a DB that
  has anonymous ones therefore never produces an autogen diff, and the Rust
  planner never reconciles FKs on existing columns — so the adoption "drift
  rail" for FK names is documentation-only.
- **sea-query (0.32.7) drops FK names on SQLite** in CREATE TABLE mode (the
  Postgres builder honors `.name(...)`, the SQLite builder never writes
  `CONSTRAINT`). The emitter compensates with a deterministic post-render
  insertion of `CONSTRAINT "<name>" ` before each `FOREIGN KEY` clause — we
  control both the search bytes and the emission order, and golden tests pin
  the output.

## Refusal-rail policy ("never silent ALTERs")

Any storage change on an existing column that could reinterpret or destroy
values is **refused**: auto-migrate emits a warning and skips the ALTER (the
#154 pattern). Single source: `RefusedConversion` +
`refused_conversion_warning` in `ferro-ddl-lowering`, emitted identically by
the IR emitter and the legacy planner (the shadow comparator asserts warning
equality).

| Refusal              | Trigger                                              | Keep recipe                | Convert recipe                          |
| -------------------- | ---------------------------------------------------- | -------------------------- | --------------------------------------- |
| `TimestampTz` (#154) | live `timestamp` ⇄ model `timestamptz`               | `db_type="timestamp"`      | reviewed Alembic + `AT TIME ZONE`       |
| `VarcharToTime`      | live `varchar`/`text`, model `time` (FF-B)           | `db_type="varchar"`        | reviewed Alembic + explicit `USING`     |

A column moving to or from a native Postgres enum type (`mood: Mood` ⇄
`mood: str`) is not a conversion rail: it is the planner's `EnumTypeMove`
refusal, which every emitter states in one text (`enum_type_move_report`).
ADR-0052, amended 2026-10-08.

| Move                                    | Keep recipe                                   | Convert recipe                                                             |
| --------------------------------------- | --------------------------------------------- | -------------------------------------------------------------------------- |
| live `varchar`/`text` → model native enum | `db_type="text"` (or the column's own `varchar(N)`; `string_storage_token`) | `ferro migrate new`: a column of the new type, a data step, a drop |
| live native enum → model scalar         | —                                             | `ferro migrate new`: a column of the new type, a data step, a drop |

Additive changes are not refusals: adopting the `uq_` index shape on an
existing DB emits `CREATE UNIQUE INDEX IF NOT EXISTS` (a redundant second
enforcement next to the old inline artifact until the user drops the old
constraint — see the v0.14.0 migration guide).

## How to recognize a violation

- A name or type spelling appears in `format!()`/f-string form anywhere outside
  `ferro-ddl-lowering` — grep gates:
  `grep -nE '"(idx|uq|ck|fk)_' src/ferro/ir/compiler.py` and
  `grep -n 'logical_type ==' src/ferro/migrations/alembic.py` must stay empty.
- `alembic revision --autogenerate` right after `connect(auto_migrate=True)`
  proposes a type change or an index/constraint drop+create on Postgres.
- The Postgres parity sentinel
  (`tests/test_cross_emitter_parity.py::test_alembic_autogen_against_rust_migrated_db_is_idempotent`)
  fails — never re-filter it; align the emitters.
