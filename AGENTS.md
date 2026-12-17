# AGENTS.md

Hard project invariants for Ferro. These are contracts that **must hold across
every code path**. They are not style preferences. Violating one of these is a
correctness bug.

`.cursorrules` covers project vision, architecture, and TDD workflow. This file
covers the invariants that the architecture rests on.

---

## I-1: Cross-emitter DDL parity

**Every DDL emission path in Ferro must produce byte-identical schema artifacts
for the same model definition.**

Take one edit, `bio: str | None = None` added to `Author`. Each emitter below
runs the same statement for it, `ALTER TABLE "author" ADD COLUMN "bio"
varchar`, because each asks the same planner and renders through the same
functions. Today Ferro emits DDL through:

- The **reconciliation pass** (`src/schema.rs`, `src/migrate.rs` over
  `crates/ferro-migrate`): `connect(auto_migrate=True)` and its
  `migrate_updates` / `migrate_destructive` rungs. It reads the live database
  (`src/live_ir.rs`, `_core._live_schema_ir`), plans with the one planner
  (`ferro_migrate::plan_from_ir`) and runs its `Plan::render`; its
  create pass is `ferro_migrate::render_create_table`. What it executed is its
  `PassReport` (`ferro.migrate()` / `ferro.create_tables()` return it, built
  from what the DDL executor ran, ADR-0049), pinned against the planner by
  pin **(g)**.
- The **generator** (`src/ferro/migrations/` +
  `crates/ferro-migrate/src/generate/`): `ferro migrate new`. It plans between
  two schema snapshots with the same planner and renders through the same
  `Plan::render`, once per dialect, into step files. It decides which step an
  op lands in and which headers a file carries, never a statement. Its
  online shapes are the pass's renderings in another mode: `NOT VALID` then a
  validate step (`ConstraintMode`, ADR-0043), `CONCURRENTLY` (`IndexMode`,
  ADR-0044), the `_ferro_notnull_<table>_<col>` staged `NOT NULL`
  (`staged_not_null_name`, never `ck_*`, #534), the SQLite table rebuild
  (ADR-0046) and the Postgres enum type swap for a removed label (#536).
- The **Alembic autogenerate bridge** (`src/ferro/migrations/alembic.py` +
  `src/ferro/migrations/translate.py`): `alembic revision --autogenerate`. It
  translates the one planner's ops (ADR-0041, item 11).
- Any **future emitter** added to the codebase (e.g. `ferro schema dump`, a
  `Ferro.to_sql()` API, an introspection-based diff tool).

For a single model, every emitter must agree on:

1. **Table name** — already handled by `model_name.lower()`.
2. **Column names**, including foreign-key columns, which the user declares.
   A relation (`Forward`, `Reverse`, `ManyToMany`) adds no column to a
   model's table: it reads a declared foreign-key column, or the join table
   `through=` names, and its own name reaches no table, column, index or
   constraint name (ADR-0062).
3. **Column types** — decided by ONE function:
   `ferro_ddl_lowering::resolve_column_storage` (explicit `db_type` token →
   native-enum resolution → the `canonical_from_parts` cascade). The Alembic
   bridge consumes it mechanically over FFI (`_core._resolve_storage_type`)
   and `_db_type_to_sa_type` is only the SA *rendering* of the shared token
   vocabulary — never a second decision table. Pinned exhaustively by
   `tests/test_db_type_cross_emitter_parity.py` (every token and every
   derived annotation × both dialects, and every token through a generated
   `ADD COLUMN`). See
   `docs/solutions/patterns/derived-type-and-naming-decision-table.md`.
   On SQLite a declared length is not schema: `varchar(8)` and `varchar` are
   the same storage to every emitter, to drift and to the live read, decided
   by `schema_columns_storage_drift` alone (ADR-0034 as amended).
4. **Index names** — `idx_<table>_<col>` for single-column indexes,
   `idx_<table>_<col1>_<col2>...` for composite indexes.
5. **Unique constraint names** — `uq_<table>_<col>` for single-column,
   `uq_<table>_<col1>_<col2>...` for composite.
6. **Foreign key constraint names** — `fk_<table>_<col>_<to_table>`, always
   emitted (every emitter renders `SchemaForeignKey.name`; single-sourced in
   `ferro_ddl_lowering::fk_name`). See
   `docs/solutions/patterns/derived-type-and-naming-decision-table.md`.
   On Postgres a key of a new table to a new table created later in the plan is deferred: left out of its CREATE TABLE and added after the last CREATE TABLE as the planner's AddForeignKey, and dropped before the first DROP TABLE of a plan that drops both tables, so tables may reference each other; the create order decides which key, for every emitter (#304).
7. **Primary key constraint names** — when explicitly named.
8. **Check constraint names** — `ck_<table>_<col>` for the single-column
   `db_check=True` constraint; `ck_<table>_<suffix>` for table checks declared
   in `__ferro_checks__`. Column checks use `_ddl_check_constraint_name`
   (Python) and `db_check_constraint_name` (Rust); table checks use
   `_ddl_table_check_constraint_name` (Python) and
   `table_check_constraint_name` (Rust).
   A generated column's SQLite range guard is `_ferro_range_<col>`
   (`sqlite_guard_name`), part of the column and never a `ck_*` check.

   Each name in items 4 to 8 is cut to 63 bytes, as Postgres cuts it, keeping
   its `_idx`, `_uq`, `_fk` or `_ck` suffix and never splitting a character
   (`truncate_identifier_bytes`); an ASCII name is cut where the old
   character-counted guard cut it. Two artifacts that derive one name are
   refused with `TypeError`, never made unique (ADR-0078): within one table
   for every family, when the schema compiles (`_refuse_shared_names`), and
   across tables for `idx_` and `uq_`, which share one namespace, when the
   model set is assembled (`_refuse_index_names_shared_across_tables`).
9. **Default values** — server-side defaults must serialize identically.
   One exception (ADR-0034): on SQLite the reconciliation pass adds a
   required column with a literal default as `NOT NULL DEFAULT <literal>`
   and keeps that default, since only a rebuild could drop it; a migration
   rebuilds the table without it (`KEPT_DEFAULTS` in
   `tests/test_cross_emitter_parity.py`).
10. **Nullability** — must agree.
11. **Every change to an existing database: the Alembic bridge translates the
    one planner's ops.** What changes and the statement that changes it are
    decided once, by the one planner (`ferro_migrate::plan_from_ir`) and its
    renderer (`ferro_migrate::Plan::render`), over function families in
    `ferro_ddl_lowering`. Every op leaves the planner with its
    `ferro_migrate::OpVerdict`, decided once (ADR-0050): whether the dialect
    runs it natively, rebuilds the table, refuses it (naming the fix) or
    cannot reverse it, and whether it demands values from existing rows,
    drops data or can fail on them, whether it is the drop or add of a
    generated column the plan replaces (`replaces`), whether it carries a
    policy or check around another change and puts it back as it was
    (`carried`: `unchanged`, `changed` or `not_compared`; only `unchanged`
    is no difference, on every emitter and in drift), and, on a type change
    no emitter runs, what it leaves standing uncompared (`held`). Every
    emitter reads that one
    verdict and re-decides none of it. The reconciliation pass runs them directly; the
    generator writes them into step files; the bridge's one comparator
    (`dispatch_for("schema")` in `src/ferro/migrations/alembic.py`) reads the
    live database through `_core._live_schema_ir` and asks the core for the
    whole revision in one call, `_core._plan_revision`
    (`ferro_migrate::plan_revision`): the upgrade planned live → models with
    destructive changes on, its `downgrade()` the one down every emitter uses,
    `ferro_migrate::plan_down`, run from the models back to the live
    database and scoped to the artifacts the upgrade touched (ADR-0050; a
    check or policy put back with the body the catalog printed through
    `render_check_restore`), both rendered by the one renderer, with every
    refusal, marker, irreversible reason, Alembic-twin choice, autocommit
    and foreign-key rider decided there. `translate.py` writes that answer
    and decides nothing: Alembic's own op where the core says it has one,
    `op.execute(sa.DDL(...))` of the pass's statement, byte for byte, where
    it does not. The per-family comparators, their slot registrations and
    the `_plan_check_*` FFI are gone (#533).
    The families, each one decision consumed by every emitter:
    - **Enum labels** — `missing_enum_labels` / `extra_enum_labels` +
      `render_pg_enum_add_value` (ADR-0011: append-only, update-gated; an
      extra live label is a warning on a live database, and between two
      declared snapshots the generator's removal, #536). A label
      rename hint is `render_pg_enum_rename_value` (`render_label_update`
      on SQLite, in a migration only; the pass warns there, ADR-0047); an
      enum class rename `render_pg_enum_rename_type`.
    - **Checks** — additions (`missing_check_names` /
      `render_check_addition`), rebuilds (`drifted_check_names` /
      `render_check_rebuild`) and leftovers (`extra_check_names` /
      `extra_check_names_warning` / `render_check_drop`) (ADR-0013..0015).
      On Postgres a body is compared as a **printed pair** (ADR-0060): the
      declared rendering and the catalog's reprint pass through one
      read-only `EXPLAIN (VERBOSE, FORMAT JSON)` per compared table
      (`printed_pair_checks`, `PrintedPair`), and equal prints are no
      drift. On SQLite, which stores the body as written, the normalizer
      `normalize_check_definition` compares the canonical rendering with
      the stored text. Row-policy drift keeps its own normalizer
      (`normalize_row_policy_expr`).
    - **Row security** — the policy name, shorthand cast, rendered
      expression and `ENABLE` / `FORCE` / `CREATE POLICY` statements
      (`row_policy_name`, `is_ferro_row_policy_name`,
      `row_policy_shorthand_cast`, `render_row_policy_setting_expr`,
      `render_create_row_policy`, `row_security_statements`, over
      `ROW_POLICY_COMMANDS`), and the reconciliation of a live table
      (`plan_row_security_reconcile`, with `is_default_row_policy_roles`,
      `ferro_manages_row_security`, `normalize_row_policy_expr`,
      `row_policy_command_from_catalog_code` and its warning texts), whose
      flags are decided by `missing_row_security_flags` (the flags to turn
      on) and `excess_row_security_flags` (the flags to turn off,
      `migrate_destructive` only), each a `Vec<RowSecurityFlag>`. The
      Python declaration surface (`src/ferro/rowsecurity.py`) consumes the
      name, the cast and the command table over FFI
      (`_core._ddl_row_policy_name`, `_core._rls_shorthand_cast`,
      `_core._rls_command_matrix`). A foreign policy and an unverifiable raw
      body never become an op on any emitter (ADR-0019). Postgres-only; SQLite
      gets one warning per table and no DDL (ADR-0014).
      In every plan each policy drop precedes the first table or column
      change after the plan's renames (Postgres carries a policy's body with
      a rename, and a drop names its policy as the renames leave it) and
      each policy create follows the last, so a policy may read a column the
      plan adds, renames or drops on any table; the order is the planner's,
      for every emitter (#995).
      A new table's flags and policies run after the last CREATE TABLE of the
      plan, and a dropped table's Ferro-owned policies are dropped before the
      first DROP TABLE, so a policy may read any table of the same plan; the
      planner decides that order for every emitter (#753).
    - **Enum types** — a type the change introduces is always the pass's
      guarded `CREATE TYPE` (`render_pg_enum_create_type`) ahead of every
      table op, and a type it retires is `render_pg_enum_drop_type` after
      them; the bridge renders every enum column `create_type=False`
      (`ferro.migrations.render_item`). This supersedes in part the
      inline-vs-statement provenance of ADR-0020..0022 (ADR-0041).
      Postgres-only (SQLite enums store as text).
    - **Generated expressions** — take
      `direction: int = Field(generated=lambda ledger: fn.sign(ledger.amount_minor))`.
      Every emitter writes the column as
      `GENERATED ALWAYS AS (CAST(sign(CAST("amount_minor" AS bigint)) AS bigint)) STORED`
      on Postgres and `GENERATED ALWAYS AS (sign("amount_minor")) STORED
      CONSTRAINT "_ferro_range_direction" CHECK (typeof("direction") IN
      ('integer', 'null') AND "direction" BETWEEN -2147483648 AND
      2147483647)` on SQLite, never with a `DEFAULT`. The body is lowered
      once (`render_value_expr` over the closed function table
      `value_function`, which `_core._value_function_table` hands `ferro.fn`;
      the clause is `render_generated_clause`) at the type
      `type_value_expr` gives it, the type SQLite computes it at: on
      Postgres an integer value computes at 64 bits and a float one as a
      `double precision`, each operand or call Postgres would type
      otherwise (a `smallint` or `integer` column, `sign`, `length`, a
      date part, a literal) cast to that type. Its ops and their verdicts: added with the
      column (`AddColumn`, native on Postgres, a rebuild on SQLite, no
      backfill), a changed expression (`AlterGeneratedExpression`,
      `render_set_generated_expression`, can fail on rows), generated to
      plain (`DropGeneratedExpression`, `render_drop_generated_expression`,
      values kept, `migrate_updates`) and an input rename (the rename
      alone). Three changes drop the column and add it back, each op's
      verdict naming why in `OpVerdict.replaces`: plain to generated
      (`Replace::MadeGenerated`, destructive; without `migrate_destructive`
      the pass reports `PlainColumnKept`), an input's type change
      (`Replace::InputType`) and its own type change (`Replace::OwnType`),
      both of which Postgres refuses to alter under an expression. A row
      policy or table check that reads the column is carried around the
      pair. A carried artifact is one taken down and put back around
      another change, or a row policy whose own body changed (its drop
      alone is marked, `changed`, and its `RebuildRowPolicy` is the
      difference), its ops marked `OpVerdict.carried` with whether it
      comes back as it was: `unchanged` is no difference on any emitter, while
      `changed` (`ck_transaction_nonzero check body differs`) and
      `not_compared` (a live check over a column whose type changes, which
      Postgres cannot print against the old type) are differences drift
      reports. A type change no emitter runs (`emit::withheld_alter`: a
      primary-key column, an enum type move, a refused scalar conversion)
      carries nothing and replaces nothing. The column keeps its live type,
      so every check, generated column and policy that reads it is held:
      one set per table (`ferro_migrate::held_of`), read by every path. A
      held artifact gets no printed pair and is never taken down, put
      back, added, rebuilt or set, even when it also reads a column whose
      change does run. A change that would take one down (a replaced
      generated column it reads, or an alter Postgres refuses under its
      expression or policy) is refused with
      `Refusal::HeldByWithheldAlter`, naming the withheld change's fix.
      The alter's verdict lists the set in `OpVerdict.held` with that fix:
      `code: int` keyed under `code > 0`, redeclared `code: str` under
      `fn.length(code) > 0`, runs no DDL and reports the primary-key
      recipe, and drift prints `ticket.code has type int, snapshot says
      varchar` then `ck_ticket_coded check not compared while its column's
      type change is withheld; resolve the type change of "code" first:
      …`. A row policy the plan
      cannot carry (a raw body it may not rewrite, ADR-0019) refuses the
      drop with `Refusal::PolicyReadsReplacedColumn`, naming the
      `DROP POLICY` recipe. Drift is a printed pair on Postgres
      (`printed_pair_column`; a live `VIRTUAL` column or a plain one where
      the model declares generated differs) and Ferro's rendering against
      the stored text, whitespace folded, on SQLite. The bridge writes an
      added column as `sa.Computed(<expr>, persisted=True)` and the other
      ops as `op.execute` of the pass's statement; `get_metadata()` gives a
      SQLite column its guard as a column `CheckConstraint`
      (`_core._render_sqlite_generated_guard`), so `create_all` builds the
      pass's table.
      The SQLite guard `_ferro_range_<col>` (`sqlite_generated_guard`)
      is written inside the column definition and compared with it: never
      a `ck_*` check and never in `__ferro_checks__`. Postgres raises where
      a value does not fit; SQLite would store a `real` or `inf`. So the
      guard holds a `smallint` or `integer` column to its Postgres range
      and a `bigint` one to staying an integer, and every operation under
      the column that can fail on a value is checked on SQLite the way
      Postgres evaluates it (a `coalesce` fallback only when the earlier
      arguments are null): an integer result must still be an integer, a
      float one finite unless an operand already was infinite. Where an
      integer meets a float in a call with a float signature
      (`fn.greatest(a, 0.5)`) or in a check comparison with a value
      expression on either side (`a + 0 != x`), Postgres computes at
      `double precision`, so SQLite renders the integer
      `CAST(<operand> AS real)` (`sqlite_computes_as_double`; an integer
      literal within ±2**53 stays bare). A plain comparison
      (`qty < price`) is outside value parity and renders as it always
      has. Each `ValueFunction` carries the two facts the guard reads,
      `overflows_on_integer` (`abs`) and `skips_after_non_null`
      (`coalesce`), so a function added to the table joins with its
      renderings, both facts and a case in `tests/test_value_parity.py`. A
      `double precision` column gets no storage term, since
      Postgres stores the `inf` an input carried. `total: int = a + b`
      carries only the storage term; Postgres needs no guard, since it
      computes at 64 bits and its column type holds the range.
    - **Value parity** — a value expression (a generated column's body, or
      either side of a check's comparison that calls `fn`) is admitted only
      when SQLite and Postgres store the same value for it on every row,
      and fail on the same rows, decided once when the model is defined
      (ADR-0059). Two functions decide it, and every emitter reads them:
      `ferro_ddl_lowering::type_value_expr` types each node (family and
      nullability, from the columns, `literal_type` and the signatures in
      `VALUE_FUNCTIONS`) and refuses what would store differently, read by
      the class definition over FFI (`_core._value_expr_type`), the
      Postgres renderer and the SQLite guard; `value_step_can_fail` names
      the one operation that can fail on a value (an integer or float `+`,
      `-` or `*`, a `/ -1`, an integer unary `-`, `abs` of an integer),
      read by the SQLite guard, the check body, the refusal of such an
      operation under an `OR` (`_core._value_expr_failing_step`) and the
      error mapping that turns the overflow into a `DataError` naming the
      column or check (`table_check_computes`). The refusals: the
      expression's type family matches the column's; `least` / `greatest`
      take numbers or dates and no nullable operand; `year` / `month` /
      `day` take a `date`; `/` only by a non-zero literal; no float `*` or
      `/` and no Decimal arithmetic; no integer literal past 64 bits; no
      bounded text storage, which Postgres pads or trims and SQLite does
      not; no
      other generated column, retired column, relation or closed-over
      variable. A check's SQLite body guards each comparison with a failing
      operation (`render_check_predicate`): `lambda box: box.a * box.b > 0`
      is
      `CASE WHEN NOT (typeof(("a" * "b")) IN ('integer', 'null')) THEN
      abs(-9223372036854775807 - 1) ELSE (("a" * "b") > 0) END`, whose
      `abs` raises SQLite's own `integer overflow` where Postgres raises, so
      `NOT` cannot invert it and a conjunct both databases skip computes
      nothing; the Postgres body carries no terms. A function joins `fn`
      only with its rendering per dialect and a row in
      `tests/test_value_parity.py`, which runs it on both dialects; a
      divergence is refused, never documented.

    Every artifact above reaches every emitter through the one planner,
    `ferro_migrate::plan_from_ir` (`_core._plan_from_ir` over FFI): its
    per-family deciders are private to it and pinned through it, never as a
    second entry point; `_core._plan_enum_type_provenance` remains as a
    pass-side parity pin. The item is carried by pins **(e)** and **(f)**
    below.

### The nine pins

`tests/test_cross_emitter_parity.py` pins the generator, the bridge and
the pass itself against the one planner over every casebook change
(`tests/_casebook.py`, cases A–G, built from the generator tests' own models)
on both dialects:

- **(a)** the statements of the generated DDL steps, headers stripped and the
  online shapes compared by their plain twins (`normalize_online_shape`: a
  `NOT VALID` add is the plain add, `CONCURRENTLY` is gone, a validate or
  staging statement is nothing, a rebuild is the ops it carries), equal the
  pass's plan for the same before/after modelset
  (`_core._plan_from_ir(..., render=True)`, two declared snapshots);
- **(b)** a rebuild's `CREATE TABLE "_ferro_new_<t>"` is byte for byte the
  create pass's rendering of the shape its step leaves (the relaxed shape for
  an expand, the target for a contract), apart from the table name;
- **(c)** a concurrent index statement equals the pass's by exactly one token
  (`IF NOT EXISTS` against `CONCURRENTLY`);
- **(d)** the validate, label-addition and type-creation statements are the
  pass's, through the one renderer;
- **(e)** a database taken through the migration chain shows no drift, has
  the same live schema (facts included) as one `connect(auto_migrate=True)`
  built from the same models, the same server default on every column
  (no backfill `DEFAULT` left behind, and a renamed table's serial sequence
  under the name a fresh table gives it) and the same expression on every
  generated column (`generation_expressions`), and Alembic autogenerate against
  the auto-migrated one is empty (against the migrated one it refuses: a
  tracked database is `ferro migrate new`'s);
- **(f)** the bridge's revision runs the pass's DDL for every planner op:
  every statement it runs as written is the pass's, and it leaves the same
  live schema the pass's statements do;
- **(g)** the pass executes what the planner renders: on a database at the
  case's before side, `ferro.migrate(destructive=True)`'s `PassReport`
  `schema` statements equal `_core._plan_from_ir(..., render=True)` for the
  same live read, grouped by table (or enum type) and in order within each,
  the create pass standing in for each `AddTable`; its warnings equal the
  plan's reports by kind and subject, never by sentence;
- **(h)** a squash is `new` across its ends: on a copy of the migrations
  directory, `ferro migrate squash NAME --from 0001` writes the one `0001`
  that `ferro migrate new NAME` writes from the after models alone, file for
  file and byte for byte, bar `ir.json`, whose payload is the same once the
  squash's witness and the composed rename hints are removed;
- **(i)** an inherited database is the squashed one: a database taken through
  `0001` and `0002` and then inherited by `ferro migrate up` against the squashed
  directory (it runs no statement) has the same live schema as one that ran
  the squashed `0001` from empty, reading every fact pin (e) reads (columns,
  types, nullability, indexes, constraints, policies, the server default
  of every column, `column_defaults`, and the expression of every generated
  column, `generation_expressions`), the same `_ferro_migrations` rows bar
  origin, `ferro_version` and times, no drift on either, and
  `ferro migrate down --all` leaves both with no table of the models and no
  record.

A pin that says "the same live schema" must list the catalog facts it reads,
because a fact it does not read is a gap it cannot see. Pin (e) compared
columns, types, nullability, indexes, constraints and policies but not server
defaults, and that hid three real parity gaps for the whole epic: an invented
enum `DEFAULT`, SQLite's leftover backfill `DEFAULT`, and a renamed table's old
serial sequence. They surfaced only once the pin started reading
`column_default` (#605, #608).

A pin that fails against merged behaviour is listed in `FINDINGS` there,
`xfail(strict=True)` with its reason, until the fix lands and the strict
xfail removes it.

### Why this invariant exists

A user can adopt any migration strategy or switch between them. If two strategies
disagree on _any_ schema artifact, the second one sees phantom diffs: running
`alembic revision --autogenerate` or `ferro migrate drift` against a database
that `connect(auto_migrate=True)` bootstrapped proposes a drop + create of an
index named `ix_*` for one named `idx_*`. The migration is technically a
no-op, but the diff is unreviewable noise and pollutes the migration history.

Phantom diffs are the canonical symptom that this invariant has been broken.

### How this invariant is enforced

- One planner, one renderer: every emitter plans with
  `ferro_migrate::plan_from_ir` and renders with `Plan::render`; every
  decision lives in one `ferro_ddl_lowering` function, consumed over FFI by
  the Python side.
- `src/ferro/migrations/alembic.py` constructs `MetaData` with an explicit
  `naming_convention` that mirrors the Rust emitter (see `_FERRO_NAMING_CONVENTION`).
- `src/schema.rs` hard-codes the same names via `format!("idx_{}_{}",
  table_lower, col_name)` and the helpers in `composite_index_name` /
  `composite_unique_index_name`.
- `tests/test_cross_emitter_parity.py` holds the bridge sentinel (autogenerate
  against an auto-migrated database is empty) and the nine pins; `tests/test_db_type_cross_emitter_parity.py` pins every type token;
  `tests/test_alembic_autogenerate.py` and `tests/test_schema_constraints.py`
  pin the names (`test_index_name_matches_rust_runtime_*`).
- `docs/solutions/patterns/cross-emitter-ddl-parity.md` documents the rule and
  the recipes below.
- On the query side, the rendered-statement parity pin in
  `tests/test_rendered_statement.py` is the counterpart of the cross-emitter
  pins: for every `Query` terminal (`all`, `first`, `count`, `exists`,
  `update` in both forms, `delete`, through `Relation` and `ProjectedQuery`
  too) on both dialects, with a secret column, `await query.<terminal>.sql()`
  equals the `ferro.sql` record the executed call writes in `sql`, `params`
  (the `REDACTED` sentinel included) and `dialect`. Both paths build the
  statement through one `build_<terminal>` function in `src/operations.rs`,
  which the executing entry sends and its `render_<terminal>` twin returns.

### Adding a new emitter

If you add a new emitter (e.g. `ferro schema dump`):

1. Plan with `ferro_migrate::plan_from_ir` and render with `Plan::render`;
   read the constants in `_FERRO_NAMING_CONVENTION` and the `composite_*_name`
   helpers — these are the source of truth. Never a second renderer.
2. Add a pin to `tests/test_cross_emitter_parity.py` that compares your
   emitter's output with `_core._plan_from_ir(..., render=True)` for every
   casebook case on both dialects, the way pin (a) does for the
   generator; at least single-column index, composite index, single-column
   unique, composite unique and foreign key with its foreign-key column must
   be among them.
3. Update this AGENTS.md entry with the new emitter in the bulleted list above.

### Adding a new artifact

If you add a new schema feature (e.g. partial indexes, exclusion constraints):

1. Pick the canonical name format and document it in this file under the
   numbered list above.
2. Decide it in one `ferro_ddl_lowering` function, plan it as a
   `MigrationOp` and render it in `Plan::render`, so every emitter gets it in the
   same PR; give the bridge's `translate.py` its op (Alembic's own, or the
   pass's statement).
3. Add a casebook case (`tests/_casebook.py`) so pins (a)–(i) cover it, and a
   parity test that asserts the names match.
4. Do not edit `CHANGELOG.md` manually — release tooling records entries at
   release time (see I-10).

---

## I-2: Direct-to-Dict / Zero-copy hydration is non-negotiable

`pydantic-core` `__init__` calls are the single largest source of overhead in
Python ORMs. The Rust core must populate model dicts directly via the bridge
documented in `src/lib.rs` rather than calling `Model(**row)` from Rust.

A fetched lamp reads as the lamp that was built:

```python
class Shade(BaseModel):
    width: int
    color: str

class Lamp(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    shade: Shade

built = Lamp(id=1, title="desk", shade=Shade(width=3, color="amber"))
await built.save()
fetched = await Lamp.get(1)  # in a later session
type(fetched.shade)          # Shade, not the dict the JSON column decodes to
list(fetched.model_dump())   # ['id', 'title', 'shade'], as list(built.model_dump())
```

A complete hydrated instance must be **observationally equivalent** to one
constructed through `BaseModel.__init__`, in three things:

- **Slots.** Anything in `BaseModel.__slots__` that `__init__` assigns
  (notably `__pydantic_extra__` and `__pydantic_private__`, in addition to
  `__pydantic_fields_set__`) must be initialized on the Rust hydration path
  as well. Leaving a slot unset raises `AttributeError` on access (unlike a
  normal instance attribute defaulting to `None`).
- **Field values.** A field hydrates as its declared type. A column whose
  declared type is not what the decoder returns (an enum, a `SecretStr` /
  `SecretBytes`, a JSON field such as `Shade`) registers one converter in
  `_hydration_converters`, and `apply_decoded_fields` runs it on every
  non-null value. A hydrated `dict` where a constructed instance holds a
  model, or a secret's value where a constructed one shows `**********`, is
  an I-2 miss (#737, #760; review I-38 in #786).
- **Key order.** `__dict__` and `model_dump()` list the fields in
  `model_fields` declaration order, whatever order the `SELECT` lists its
  columns in (`FieldConverters::sort_in_declaration_order`). A key order that
  follows the `SELECT` is an I-2 miss (#754; review in #841).

An instance Ferro hydrates is **complete**, the whole row, or **unloaded**,
and nothing between (ADR-0063; review I-44 in #910):

```python
player = await Player.get(1)   # nothing included
player.team                    # Team(id=1, unloaded): a real Team, no query
player.team.id                 # 1
player.team.name               # InstanceNotLoaded: Team(id=1) is not loaded. Read it after
                               # include(lambda player: player.team) or await player.team.load()
```

An unloaded instance is what a forward relation nothing loaded reads as.
`hydrate_unloaded_instance` builds it as every hydrated instance is built
(`cls.__new__`, the slots, the connection and persisted markers) with only
its primary key in `__dict__`, plus the `__ferro_unloaded` marker, which on
the Python side `ferro._unloaded` alone reads (the Rust side reads it in
`src/hydration.rs`). Reading another column, assigning one,
`save()`, `model_dump()` and `model_dump_json()` raise `InstanceNotLoaded`,
naming `include()` and `.load()`. A dump that reaches it through pydantic-core alone (nested in another model, a `TypeAdapter`, a response model) calls none of those, raises nothing and lists only its key, `{'id': 1}`: Ferro wraps no function around a model's serializer, so a complete instance serializes at Pydantic's own cost (ADR-0063, amended 2026-12-01). `.load()`, and in a session an include or
any later fetch of its row, fill the same object in place. The equivalence
above binds it for
its slots and its key only: a column an unloaded instance does not hold is
its state, not an I-2 miss. A third state, a stand-in that is not the model,
an awaitable forward relation, or a hydrator that calls `__init__` to
complete one is an I-2 miss.

A model reader, the class a read DTO resolves to, is filled on the same
path (ADR-0070). Its fetch selects only the columns the reader lists, and
the core puts each row's values in place as it does for a model instance:
no validator runs and no `__init__` is called, so a row saved before a rule
was tightened still reads. A reader row is a frozen projected record, never
a model instance (ADR-0007, as amended), and it is bound to the equivalence
above over the columns it lists: its `model_dump()` equals the model's
`model_dump()` of the same row and the same columns, in the same order.

A reader that fetches a column it does not list, validates its rows, or
moves values in Python after the fetch is an I-2 miss.

Pinned by `tests/test_hydration.py` (slots, and
`test_hydrated_instances_list_fields_in_declaration_order`),
`tests/test_json_field_hydration.py` and `tests/test_unloaded_instance.py`
(`test_an_unloaded_instance_refuses_every_use_but_its_key_naming_the_fix`,
`test_a_later_fetch_of_the_row_fills_the_unloaded_instance_in_place`,
`test_a_nested_dump_of_an_unloaded_instance_lists_only_its_key`,
`test_one_module_owns_the_unloaded_marker`).

If you find yourself wanting to call `__init__` from Rust to "make this easier",
stop and read `.cursorrules` §3.B and the design notes under
`docs/solutions/patterns/`.

---

## I-3: No `unwrap()` across the FFI boundary

PyO3 functions must propagate failures via `PyResult` — never panic. Panics
across the FFI boundary unwind into Python as opaque process aborts and ruin
the integration test feedback loop. Use `?`, `map_err`, or explicit
`PyErr::new::<PyTypeError, _>(...)`.

`cargo test` does enforce this for unit tests, but `pytest` is the canonical
gate.

---

## I-4: Tests live with the layer they exercise

- Pure SQL/schema generation logic: `cargo test` (Rust unit tests in
  `src/schema.rs`, etc.).
- Anything that crosses the Python ↔ Rust bridge or exercises Pydantic models:
  `pytest` integration tests under `tests/`.

A feature is not "done" until both sides are green.

---

## I-5: docs/solutions/ is institutional memory

When you discover a non-obvious pattern, gotcha, or architectural decision while
working on Ferro, add it to `docs/solutions/`. Future agents (human and AI) will
search this directory before starting work.

`docs/solutions/patterns/` — design patterns and conventions.
`docs/solutions/issues/` — debugging stories and known footguns.

See `docs/solutions/README.md` for the frontmatter conventions.

---

## I-6: No stop-gap solutions

Every feature, bug fix, and improvement must be designed as the best,
well-thought-out solution for the project with the library's future in
mind — as if time and money were no object. No stop-gaps, hacks,
quick-fixes, or otherwise lesser solves.

What this means in practice:

- **Prefer first-class, reusable primitives over local patches.** If a fix
  only works for the immediate symptom while leaving the underlying
  capability gap in place, build the capability instead. (Precedent:
  `EngineHandle::refresh_pool()` was built as an engine-level schema-epoch
  primitive rather than a migration-local statement-cache flush.)
- **Fail loudly over degrading silently.** "Skip with a warning and
  continue", "best effort", and "documented residual risk" are not
  acceptable resolutions for correctness gaps. Either the operation
  succeeds completely or it aborts with a clear, actionable error.
- **Treat certain phrases as redesign triggers.** If a plan, comment, or PR
  description contains "best-effort", "partial mitigation", "documented
  residual risk", "good enough for now", "temporary workaround", or
  "fallback if X turns out to be hard" — that part of the design is not
  finished. Redesign it before presenting or implementing it.
- **Scoped-down is fine; hollowed-out is not.** Deliberately excluding
  something from scope (with the boundary stated and a real path for the
  excluded case, e.g. "renames are Alembic territory") is good design.
  Shipping a half-working version of something that is *in* scope is not.
- **Every refusal names its fix.** A refusal tells the reader what to do
  next: the command, the line or the recipe. This binds every refusal text
  the migration strategies print: the primary-key recipe, the SQLite rebuild
  refusals (an undeclared object, a type SQLite cannot check), the
  tracked-database refusal of `connect(auto_migrate=True)` and of Alembic
  autogenerate, and the edited-file refusals (`ferro migrate rerecord`,
  `--continue` / `--restart`).
- **No message cites an ADR or issue number.** A message Ferro raises or
  prints says what happened and what to do in words; a reader cannot follow
  `(ADR-0053)` or `(#492)`. A full URL is a reference a reader can follow.
  Pinned by
  `tests/test_lambda_parameter_in_errors.py::test_no_message_source_spells_t_or_cites_a_number`
  over every string in `src/ferro` and every Rust source line that is not a
  comment.
- **A fix computed from the models is a list of edits.**

  ```python
  class Player(Model):
      id: int | None = Field(default=None, primary_key=True)
      team_id: int = Field(foreign_key=Team, on_delete="SET NULL")

      team: Relation[Team] = Forward("team_id")
  # TypeError: Player.team_id: on_delete="SET NULL" needs a nullable column.
  # Fix it by hand: (1) on Player, replace team_id with `team_id: int | None =
  # Field(default=None, foreign_key=Team, on_delete="SET NULL")`; (2) on
  # Player, replace team with `team: Relation[Team | None] = Forward("team_id")`
  ```

  A refusal that prints a `Write:` or `Fix it by hand:` fix is a
  `DeclarationRefusal`
  (`src/ferro/relations/fixes.py`): a `TypeError` that carries its fix as
  `Edit`s, one tuple per way to fix it. Its message is `render_fix` of those
  edits, the only place that writes `Write:` or `Fix it by hand:`, and which
  of the two it writes follows from the edits.

  The refusals raised this way are the ones whose check reads the declared
  models, so the fix can be computed from them: the relation, key-column and
  join-table checks in `ferro.relations` (`keyless_target_refusal`, which
  the schema compile raises too, `none_assignment_refusal` and
  `inherited_relation_refusal` among them)
  and `_refuse_foreign_key_options` in `src/ferro/metaclass.py`. One of
  these that can name no fix, such as a bare `Forward` over a missing
  column, carries no edits and says what to do in words.

  Outside the rule, as plain `TypeError`s that name the fix in words: a
  declaring call's check of its own arguments, made before any model exists
  (`Forward(3)`, `Field(foreign_key=3)`, `on_delete="BOGUS"`, a removed
  keyword such as `related_name` on `ManyToMany`), and a retired
  `ManyToMany`.

  A new refusal in `ferro.relations`, or in the metaclass's foreign-key
  option check, whose check reads the declared models computes its `Edit`s
  from them and raises `DeclarationRefusal`; a fix line formatted at the raise
  site is an I-6 miss (ADR-0064). Pinned in
  `tests/test_declaration_fixes.py`:
  `test_every_refusal_carries_a_fix_that_works` holds each swept refusal's
  message to `render_fix` of its own edits, applies every way to the refused
  source and loads the result, and holds a refusal with no edits to no fix
  line; `test_the_sweep_reaches_every_refusal` fails for a
  `DeclarationRefusal` construction site no swept case reaches.

This rule binds human contributors and AI agents equally, and overrides any
agent default that biases toward minimal or expedient changes.

---

## I-7: Docs examples show both field-declaration styles

Ferro supports two equivalent ways to declare model fields: assignment
(`name: str = Field(unique=True)`) and `Annotated` metadata
(`name: Annotated[str, Field(unique=True)]`). Every documentation example
that declares model fields with `Field()`/`FerroField()` options must show
**both** styles, side by side, as content tabs:

    === "Assignment"

        ```python
        --8<-- "docs/examples/<example>.py:models"
        ```

    === "Annotated"

        ```python
        --8<-- "docs/examples/<example>_annotated.py:models"
        ```

Rules:

- Both tabs must be backed by real, runnable code. Snippet-embedded model
  definitions get a runnable `<name>_annotated.py` companion in
  `docs/examples/` (exercised by `tests/test_docs_examples.py`); inline
  blocks are written in both styles and compile-checked by the same test.
- Constructs with only one valid form appear identically in both tabs and
  are not tabbed on their own: a relation (`Forward()`, `Reverse()`,
  `ManyToMany()`) is always an assignment. A foreign-key column is a field
  like any other and is tabbed: `team_id: int = Field(foreign_key=Team)`
  against `team_id: Annotated[int, Field(foreign_key=Team)]`.
- A model declares its columns first, then one blank line, then its
  relations, since a relation is not a column on the table; the docs lint
  checks it (`docs/solutions/patterns/docs-page-conventions.md`, "Columns
  first, then relations").
- Code blocks that do not declare fields (queries, mutations, transactions,
  usage snippets) are not affected by this rule.

This keeps users from ever wondering whether something is possible in their
preferred declaration style.

---

## I-8: Queries are lambda predicates named after the model

A query filters with a lambda whose parameter is named after the model, in
lowercase singular:

```python
adults = await User.where(lambda user: user.age >= 18).all()
recent = await Post.select().order_by(lambda post: post.published_at, "desc").all()
```

Lambdas are the only predicate form. `where()` raises `TypeError` on anything
that is not a callable; the `col()` and operator-style predicates were removed
in 0.14.

Rules:

- **Every query example** in docs pages, docstring `Examples:` sections and
  `docs/examples/` scripts passes lambdas to query methods (`where`,
  `select`, `order_by`, `include`, `exists`, `count`, `aggregate`,
  `group_by`, `after`, `before` and every other method that takes a
  callable).
- **Name the parameter after the model in lowercase singular**: `user` for
  `User`, `post` for `Post`, `line_item` for `LineItem`, so the predicate
  reads as the sentence it means. A traversal keeps the root model's name
  (`lambda transaction: transaction.account.label`).
- **`order_by`** takes a column-name string (`order_by("created_at",
  "desc")`) or a lambda selector (`order_by(lambda post: post.created_at,
  "desc")`); anything else raises `TypeError`. The lambda is the documented
  form, and the only one that orders by a related column
  (`order_by(lambda transaction: transaction.account.label)`).
- **An error raised from a lambda uses the lambda's own parameter name**
  (`sale.amount is a column reference ...` for `lambda sale: ...`), and the
  model's name in snake case where there is no lambda to read. Pinned by
  `tests/test_lambda_parameter_in_errors.py`.
- **The lint** `uv run --no-sync python -m tests._docs_checks PATH...` lists
  every lambda passed to a query method whose parameter is one character,
  as `path:line: message`, and exits 1. It also lists a query method called
  on the model class, such as `order_by` called on `Post` itself, which
  raises; a model starts a query with `where` or `select`. It reads Python
  files, Python fences in Markdown and docstrings. `tests/test_docs_lint.py` runs it over
  `docs/pages`, `docs/examples` and `src/ferro`, so a violation fails the
  suite; run it yourself over every docs page, example and docstring you
  touch.

`docs/pages/guide/queries.md` and `docs/pages/concepts/query-typing.md`
explain how lambda predicates are evaluated and typed; every other page uses
them without restating that.

---

## I-9: PRs must close scoped issues explicitly

Issue closure is part of feature completion, not optional cleanup.

Rules:

- Every PR that completes scoped work **must** include GitHub auto-close
  keywords in the PR body for each completed issue, e.g.
  `Closes #89`, `Fixes #90`, `Resolves #91`.
- Do not rely on manual post-merge issue triage when the work is already done
  in the PR; encode closure directly in the PR body.
- PRs must include an explicit exit-steps checklist item confirming issue status
  updates are complete before merge.
- AI agents and human contributors follow the same requirement. If issue status
  closure is missing, the PR is not done.

---

## I-10: Do not edit CHANGELOG.md manually

`CHANGELOG.md` is updated automatically by the release workflow (semantic
release / release tooling). Agents and contributors must **not** add,
reorder, or edit changelog entries in feature, bugfix, or docs PRs.

What to do instead:

- Describe user-visible changes in the PR title and body.
- Rely on conventional commit messages and the release process to populate
  `CHANGELOG.md` after merge.

If release tooling fails to capture a change, fix the release configuration or
commit message conventions — do not patch `CHANGELOG.md` by hand in ordinary
PRs.

---

## I-11: Explain technical concepts in plain language, example-first

When explaining a concept, design, trade-off, or change to the maintainer, lead
with plain language and a concrete, user-facing example — not internal function
names and call graphs.

Rules:

- **Anchor on what the user sees.** Show a real model definition and the SQL (or
  behavior) it produces, then explain the internal mechanics against that
  anchor. "A `datetime` field becomes `timestamptz` — here's the `CREATE TABLE`"
  beats "`canonical_from_parts` maps the logical type."
- **Introduce jargon only after the plain version.** Function and type names are
  precise references back once the idea is clear — not the primary explanation.
- **Use analogies for architecture.** "Two translation dictionaries that must
  agree by hand" communicates a duplication smell faster than a module diagram.
- **Show, don't just tell.** Prefer before/after diffs, rendered SQL, and
  concrete values over abstract prose (complements the show-don't-tell habit
  used in issue/PR explanations).

This applies to brainstorming, design discussions, PR descriptions, issue
comments, and any explanation directed at the maintainer. It governs how work is
communicated, not what gets built.

---

## I-13: Query and update literals match save() for datetime/date/time/UUID/Decimal/secrets

A developer pages a chat transcript with `after()` on a UTC datetime order
key:

```python
pinned_at = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
await Message(id=2, pinned_at=pinned_at, **other_fields).save()
page = await (
    Message.select()
    .order_by(lambda message: message.pinned_at)
    .order_by(lambda message: message.id)
    .after((pinned_at, 2))
    .all()
)
```

SQLite stores that timestamp as **text**. `save()` writes pydantic JSON
(`2026-03-01T15:00:00Z`). `datetime.isoformat()` writes `…+00:00`. Those are
the same instant to a human and to Postgres `timestamptz`; to SQLite they
are different strings, so keyset prefix equality misses and the next page
can skip the cursor row.

Query and `update()` literals for `datetime`, `date`, `time`, UUID, and
Decimal canonicalize through one function (`canonicalize_wire_scalar`) whose
output for a given value is pinned against `save_bind_payload`. `save()`
remains instance `model_dump` (field serializers stay on that path). A
second datetime/UUID/Decimal cascade — including `datetime.isoformat()` or a
“mirrors save_bind_payload” comment — is an I-13 violation. Enums on the
query wire are out of scope for this invariant.

An `update()` keyword, and a recipe value that is a literal, is first
validated by its field and then binds what `save()` writes for the validated
value, through the same dump, so `update(views="5")` binds `5` and an encoded
field binds its encoded text.

A raw SQL bind goes through the same function: `_marshal` in
`src/ferro/raw.py` calls `canonicalize_wire_scalar` for these five types, so
a raw `WHERE col = ?` on SQLite matches the text `save()` stored (#976).

A `datetime` or `time` whose UTC offset is not a whole number of minutes is
refused on every path, by `refuse_offset_seconds`: `canonicalize_wire_scalar`
calls it for literals and raw binds, `save_bind_payload` for each field's
value, nested ones included. The stored text spells an offset to the minute,
so the value would be stored up to a minute off (#981).

A `SecretStr` / `SecretBytes` is unwrapped first, through `unwrap_secret`,
on every path: `save()` binds the real value, a query or `update()` literal
binds the same value, and the display mask `**********` never becomes a
bind, a schema default or a hydrated value (#760; review I-38 in #786). A
second unwrap, a JSON dump of a secret column or a `SecretBytes` column
typed as text is an I-13 violation.

Pinned by helper-vs-save unit equality for those five types and by a SQLite
`save` then `after((original_python_datetime, pk))` paging test.
Architecture review: I-22 in #428. See PRD #430 and
`docs/solutions/patterns/wire-scalar-canonicalization.md`.

---

## I-14: Docstrings are short Google-style reference entries

The API reference is rendered from docstrings by mkdocstrings and griffe, so
a docstring is a reference entry, written once in one form:

```python
async def get(cls, pk: Any, *, session: Session | None = None) -> Self:
    """Fetch one record by primary key.

    Args:
        pk: The primary key value to look up.
        session: The session to run in. Defaults to the one opened by the
            enclosing `async with engines.session():`.

    Returns:
        The record whose primary key is `pk`.

    Raises:
        ModelDoesNotExist: No row has that key. Use
            [`get_or_none`][ferro.Model.get_or_none] to get `None` instead.

    Examples:
        ```python {test=run prelude=reference}
        author = await Author.get(1)
        print(author)
        ```
    """
```

Rules:

- **Google style as griffe parses it**: `Args:`, `Returns:`, `Yields:`,
  `Raises:`, `Attributes:`, `Examples:`, each a section griffe recognises,
  with entries indented under it. A section griffe drops or splits into
  table rows is a bug in the docstring.
- **The summary is one line ending with a period.** A function or method
  summary is an infinitive ("Fetch one record by primary key."); a class
  summary is a noun phrase ("A lazy query over one model's rows."). The
  body starts after a blank line.
- **Every parameter is in `Args:`**, keyword-only ones included
  (`session`, `using`, `nulls`), with the default stated when it is not
  obvious from the signature.
- **Every public dataclass or Pydantic field** has a one-line docstring: a
  string literal on the line below the field.
- **Cross-references are Markdown autorefs**:
  `` [`Model.where`][ferro.Model.where] `` or `[Model][ferro.Model]`.
  Sphinx roles (`:class:`, `:func:`, `:meth:`, `:data:`) render as literal
  text.
- **Every reference is one the reader can follow.** Docstrings carry no ADR
  numbers, issue numbers, internal codenames or Rust internals (crate,
  function and FFI names); a link to a docs page carries the reasoning.
- **Examples use lambda predicates (I-8) against the shared reference
  prelude** (`docs/examples/_preludes/reference.py`: `Author` and `Post`,
  connected, inside a session), in a fence marked
  `{test=run prelude=reference}` so the docs harness
  (`tests/test_docstring_examples.py`) runs it.
- **An explanation longer than one paragraph lives in a guide or concepts
  page**, and the docstring links to it.

`docs/solutions/patterns/docstring-conventions.md` shows each rule as a
before/after pair. Page-level conventions (running examples, snippet
markers, the session wrapper, the Annotated idiom for I-7 twins) are in
`docs/solutions/patterns/docs-page-conventions.md`.

---

## I-15: Statement presentation is one module

A developer turns the log on and saves a token:

```python
logging.getLogger("ferro.sql").setLevel(logging.DEBUG)

await User(id=1, token=SecretStr("sk_live")).save()
# ferro.sql DEBUG INSERT INTO "user" (...) VALUES ($1, $2) params=(1, ***) 0.4ms

print(await User.where(lambda user: user.token == "sk_live").all.sql())
# SELECT ... WHERE "user"."token" = $1    params=(***,)
```

Two surfaces, one statement, the same stars. A statement the user can see, a
`ferro.sql` record or a terminal's `RenderedSql`, is built from one
presentation: the `sql`, the `params` after one `masked_params` in
`ferro._sql_log`, and the `dialect`. The engine decides which positions are
secret, once, from the operation's secret-value set (ADR-0057); Python paints
the stars once.

The secret-value set a write or a raw statement hands the engine is one
collector, `deferred_secret_values`, computed on its first read and the same
on every read after it. The engine reads it only when the log is on, and may
read it once per statement the operation sends; a single-shot iterable here
leaves the second statement with an empty set and a secret in the log, with
no error (#774 F13).

A second `(params, mask)` to `REDACTED` zip, or a secret-value iterable a
second statement can exhaust, is an I-15 violation. A new surface (an instance
`save().sql()`, a docs capture, a structured handler) calls `masked_params`
and passes the collector. Review I-37 in #786.

---

## I-16: A write lists columns in model field declaration order

```python
await customer.save(only={"updated_at", "name"})
# UPDATE "customer" SET "name" = ?, "updated_at" = ? WHERE "id" = ?
```

`only=` and `exclude=` are sets, whose iteration order can change between
processes. Neither that order nor the order a row's columns were fetched in
reaches the statement: `save`, `bulk_create` and
`save(only=)` / `save(exclude=)` emit their INSERT and SET columns in
`model_fields` order, walked in `save_bind_payload`. A set is membership
only.

When no column is bound, `save` and `bulk_create` render
`INSERT INTO "<table>" DEFAULT VALUES` on both dialects, with the same
`RETURNING` path as a normal insert; `bulk_create` sends one such statement
per row, in one transaction. `INSERT INTO t () VALUES ()` is an I-16 miss
(#838; review #841).

One call is one statement, in the log and in a docs `sql` block. A column
order that changes between processes or with the row's fetch is an I-16
violation, the mutation-side twin of the rendered-statement pin in I-1
(#776; review I-39 in #786).

---

## I-17: A text/bytes storage mismatch is a `DataError` from one function

A model declares a `SecretBytes` column over a Postgres table whose column
is still `varchar`:

```python
class Token(Model):
    id: Annotated[int, FerroField(primary_key=True)]
    secret: SecretBytes

await Token(id=1, secret=SecretBytes(b"\xff\x00k")).save()
# DataError: Token.secret is declared bytea but the live column is varchar;
# Ferro will not write bytes into a text column (or read text as bytes).
# Change the column's type with a migration (ferro migrate new) or connect
# with migrate_updates=True.
```

Postgres would take the `bytea` bind into the `varchar` column and store its
hex text, with no error. So on Postgres every write that sets a mismatched
column and every fetch that selects one is refused with that `DataError`
before the statement is sent, in both directions (bytes over text, text over
bytes). One function decides it, `refuse_storage_mismatch` in
`src/operations.rs`, which compares each column's declared codec with the
storage class the table catalog read for it. Today it is called by:

- a write that sets the column: `save()` as insert or update,
  `bulk_create()` and the `SET` columns of a query `update()`;
- a fetch that selects it, built by `build_fetch` (`Model.all()`, `get()`,
  `where(...).all()`, `first()`, `select()`, `include()`): the root model's
  columns, a projected column (through a relation too) and every included
  model's columns.

Setting or selecting the column is what the contract covers. A fetch that
does not select it runs, and a statement that only filters on it or
aggregates over it is not held to the check. SQLite stores the bytes as
written, so nothing is refused there.

A new statement that sets or selects model columns calls
`refuse_storage_mismatch` with those columns. A second comparison of declared
and live storage, or a warning in place of the `DataError`, is an I-17
violation (#785; review I-40 in #786). Pinned by
`tests/test_storage_class_mismatch.py`.

---

## I-18: A field's database options live on the field, never in its JSON schema

```python
class Player(Model):
    id: int | None = Field(default=None, primary_key=True)
    team_id: int = Field(foreign_key=Team)
    handle: str = Field(unique=True, min_length=2)

Player.model_json_schema()["properties"]["handle"]
# {"minLength": 2, "title": "Handle", "type": "string"}
Player.__ferro_fields__["handle"].unique   # True
```

`Field()` and `FerroField()` each leave one `FerroField` in the field's
`FieldInfo.metadata`. The metaclass collects them into
`Model.__ferro_fields__`, and `build_column_specs` reads a field's options
from there. `Field()` writes none of them into `json_schema_extra`, so
`model_json_schema()` carries nothing of Ferro's and an option can hold a
value JSON cannot, such as the class in `foreign_key=Team` (ADR-0061).

A new option is a `Field()` parameter stored on `FerroField` and read from
`__ferro_fields__`. A `json_schema_extra` key that once declared an option
(`_SCHEMA_EXTRA_OPTIONS` and the old `ferro_field` dict, in
`src/ferro/columns.py`) is a `TypeError` at class definition naming the
`Field()` argument to pass. A `Field()` option written into the JSON schema,
or read back out of it, is an I-18 violation (#875; review I-45 in #910).
Pinned in
`tests/test_field_wrapper.py` by
`test_field_options_leave_the_json_schema_and_land_in_ferro_fields` and
`test_every_option_key_in_json_schema_extra_is_refused`.

---

## I-19: A nested value is stored as held, or the write is refused

A lamp holds its card in a JSON column, and the card masks its number
wherever it is shown:

```python
class Card(BaseModel):
    number: str

    @pydantic.field_serializer("number")
    def mask(self, v):
        return "****" + v[-4:]

class Lamp(Model):
    id: int | None = Field(default=None, primary_key=True)
    card: Card

await Lamp(id=1, card=Card(number="4111111111111111")).save()
# DataError: Lamp.card would not read back as it was saved: number in the
# stored JSON does not read back as the value the instance holds. If a
# serializer changes the value, import it from ferro in place of pydantic and
# pass skip_on_save=True. If a validator changes or rejects the value it is
# given, import it from ferro in place of pydantic and pass
# skip_on_load=True. The nested model must read back what it dumps.
```

A write stores a JSON column as Pydantic's dump of the value and a fetch
validates that dump, so the mask would be what the row holds, with no error.
So every write that sets a JSON column with a hydration converter is refused
with that `DataError`, before the statement is sent, when its stored form
would not read back equal to the value held. One function decides it,
`refuse_changed_stored_form` in `src/ferro/_bind_payload.py`, which reads the
stored value back through the column's hydration converter and compares.
The message names the model, the column and the path to the difference, and
never a value: a field a serializer masks is one its owner marked sensitive,
and an exception's text reaches logs. A refusal here that prints the held
value, the read-back or a validator's own message is an I-19 violation
(`test_no_refusal_prints_a_value`).
Today it is called by:

- `save()` as insert, update and upsert, through `stored_as_held`, for the
  columns the statement sets (a column `only=` or `exclude=` leaves out is
  not checked);
- `bulk_create()`, through `stored_as_held`, for every row before the first
  statement;
- the `SET` literals of a query `update()`, keyword and recipe, in
  `_validated_literals` (`src/ferro/query/wire.py`), which checks each
  literal's validated value, the one its field returns.

The stored form has one owner, `src/ferro/_stored_json.py`: `stored_fields`
and `stored_json` are the only dumps of a JSON column's value for storage,
keyed by field name, and both pass the save marker `SAVING` as the dump's
context. A serializer leaves the stored form only through Ferro's wrapper
with `skip_on_save=True` (`ferro.field_serializer`, `ferro.model_serializer`,
`ferro.PlainSerializer`, `ferro.WrapSerializer`); `_saving` in
`src/ferro/serializers.py` is the one function that reads the marker, by
identity.

The read is the other half of the pair. A fetch validates the stored
document, which runs the nested model's validators again:

```python
class Account(BaseModel):
    pin: str

    @ferro.field_validator("pin", skip_on_load=True)   # hashes its input
    @classmethod
    def hash_pin(cls, v): ...

(await Wallet.get(1)).account.pin   # '7110eda4', the hash saved; with pydantic's own, the save is refused
```

`read_stored_json` in `src/ferro/_stored_json.py` is the one reader of a
stored document, and the one place that passes the load marker `LOADING` as
the validation's context. It is each JSON column's hydration converter, so a
fetch and the read-back of `refuse_changed_stored_form` read the same way. A
validator leaves a load only through Ferro's wrapper with `skip_on_load=True`
(`ferro.field_validator`, `ferro.model_validator`, `ferro.BeforeValidator`,
`ferro.AfterValidator`, `ferro.PlainValidator`, `ferro.WrapValidator`);
`_loading` in `src/ferro/validators.py` is the one function that reads the
marker, by identity. A second reader of a stored document, a second reader of
the load marker or a fetch that validates a stored document without it is an
I-19 violation. Pinned by `tests/test_load_validators.py`
(`test_every_validator_form_is_skipped_on_load`,
`test_one_module_owns_the_load_marker`).

A new write path that sets a JSON column dumps through `stored_json` or
`stored_fields` and calls `refuse_changed_stored_form`. A second comparison
of a held value with its stored form, a warning in place of the `DataError`,
a second dump of a nested value for storage or a second reader of the save
marker is an I-19 violation. A nested secret and a nested `exclude=True`
field have no stored form and are refused, each naming its fix. Pinned by
`tests/test_stored_form.py` (`test_every_write_refuses_a_changed_nested_value`,
`test_one_module_owns_the_save_marker`).

---

## I-20: A public interface is designed from the Ferro developer's wish code

Before proposals for a public interface are compared, write the 5 to 10 lines
the Ferro developer would wish to write, and measure each proposal by its
distance from them. The developer, and what they assume coming from Pydantic
and their web framework, are described in
`docs/solutions/patterns/ferro-developer.md` (ADR-0068). Each assumption there
is honoured or refused loudly (I-6). When a decision keeps or breaks such an
assumption, the pull request that makes it adds a line to that list.

---

## Agent skills

### Issue tracker

GitHub Issues on `syn54x/ferro-orm`; external PRs are a triage surface. See `docs/agents/issue-tracker.md`.

### Triage labels

Canonical five-role vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context — `GLOSSARY.md` at repo root, ADRs in `docs/adr/`. See `docs/agents/domain.md`.

<!-- sdd-routing -->
## Agent workflow

- Every spec and plan is a GitHub issue, and no file in the repo holds one.
- Plan with `/grill` (or `/auto-grill`), then `/to-spec`, then `/to-tickets`. Send a filed bug or enhancement through `/triage`. Build with `/build <N>`.
- A worker writes the test first, runs the Sub-issue's Verify block, opens a pull request that says `Closes #N`, and never merges.
- A Sub-issue is ready when it is open, has no open blocker, is unheld (no `claimed` label, no assignee) and carries `ready-for-agent`. A worker adds `claimed` before it starts. If it stops without a pull request it hands the Sub-issue back: route it, clear the mark, record why.
- Each issue keeps a single progress comment, opened by the `<!-- sdd-progress -->` marker, which workers rewrite where it stands.
- Mode: org
- Sizes: `size:S/M/L` labels
- Priority: none
- Self-improvement mode: Full Detail
- Laws: GLOSSARY.md, AGENTS.md, CONTRIBUTING.md, docs/adr/, docs/solutions/
- Review race: all
<!-- /sdd-routing -->
