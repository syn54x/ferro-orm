//! Executable SQL emission from IR-backed migration plans.

use crate::{Dialect, EmissionError, EmissionResult};
use ferro_ddl_lowering::{
    self, CheckEmission, ConstraintMode, IndexMode, ResolvedStorage, apply_canonical_type_for,
    canonical_from_schema_column, canonical_to_db_type_token, db_check_constraint_name,
    fk_action_from_str, fk_action_sql, fk_name, literal_default_value, pg_alter_type_target,
    quote_ident, refused_conversion_warning, refused_scalar_conversion, render_db_check,
    render_generated_clause, render_json_backfill_default, render_pg_enum_create_type,
    render_sqlite_add_column_references, render_table_check_body, resolve_column_storage,
    row_security_statements, single_index_name, single_unique_index_name, sqlite_generated_guard,
};
use ferro_ddl_lowering::{
    InPlaceChange, Report, Subject, sqlite_column_type, sqlite_in_place_report,
};
use ferro_schema_ir::{SchemaColumn, SchemaModel};
use sea_query::{
    Alias, ColumnDef, Expr, ForeignKey, Index, PostgresQueryBuilder, QueryBuilder,
    SqliteQueryBuilder, Table,
};
use std::collections::{BTreeMap, BTreeSet};

/// A rendered `CREATE TABLE` plus its standalone post-create artifacts.
///
/// This is the single create-table emission shape used by the AddTable path.
/// Foreign keys are folded INLINE into [`create_sql`](Self::create_sql) so the
/// output is byte-identical to the runtime JSON path on both backends.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct CreateTableEmission {
    /// Statements that must run BEFORE `create_sql`: the idempotent
    /// `CREATE TYPE ... AS ENUM` guards for native Postgres enum columns
    /// (FF-B B2). Empty on SQLite.
    pub pre_create_sqls: Vec<String>,
    /// `CREATE TABLE` including inline NAMED FKs (`CONSTRAINT "fk_..."`) and,
    /// on SQLite, each `db_check` as a named column constraint on its column.
    /// Single-column uniques are NOT inline — they are named `uq_` unique
    /// indexes in [`post_create_sqls`](Self::post_create_sqls) (FF-B B4/D1).
    pub create_sql: String,
    /// Standalone `CREATE [UNIQUE] INDEX` statements plus the Postgres `db_check`
    /// `ALTER`. Never contains foreign keys (those are inline in `create_sql`).
    pub post_create_sqls: Vec<String>,
    /// The table's row-security flags and policies
    /// ([`row_security_statements`]). They run after the last `CREATE TABLE`
    /// of whatever creates the table, never right after this one: a policy
    /// may read a table created later (#753). Empty on SQLite.
    pub row_security_sqls: Vec<String>,
    /// What the emission reports (the SQLite row-security skip).
    pub reports: Vec<Report>,
}

/// Apply a resolved storage to a sea-query [`ColumnDef`]. Enum columns render
/// as the bare (unquoted) type name, byte-matching SQLAlchemy's spelling.
fn apply_resolved_storage(col_def: &mut ColumnDef, storage: &ResolvedStorage, dialect: Dialect) {
    match storage {
        ResolvedStorage::Scalar(canonical) => {
            apply_canonical_type_for(col_def, *canonical, dialect)
        }
        ResolvedStorage::PgEnum { type_name, .. } => {
            col_def.custom(Alias::new(type_name));
        }
    }
}

/// The FK constraint name for one IR foreign key: the compiler-provided
/// `SchemaForeignKey.name` when set, else the shared `fk_name` convention.
pub(crate) fn fk_constraint_name(
    table_lower: &str,
    fk: &ferro_schema_ir::SchemaForeignKey,
) -> String {
    fk.name
        .clone()
        .unwrap_or_else(|| fk_name(table_lower, &fk.column, &fk.to_table))
}

/// sea-query's SQLite builder drops the constraint name of an inline FK in
/// CREATE TABLE mode (its Postgres builder honors it). Insert the
/// `CONSTRAINT "fk_..." ` prefix deterministically: we control both the
/// anchor bytes (rendered by the same builder) and the emission order, and
/// each FK's anchor is unique within the statement (one FK per column).
/// Pinned by the create-table goldens.
fn name_sqlite_inline_fks(create_sql: String, model: &SchemaModel) -> String {
    let mut sql = create_sql;
    for fk in &model.foreign_keys {
        let anchor = format!(
            "FOREIGN KEY ({}) REFERENCES {}",
            quote_ident(&fk.column),
            quote_ident(&fk.to_table)
        );
        let named = format!(
            "CONSTRAINT {} {}",
            quote_ident(&fk_constraint_name(&model.table_name, fk)),
            anchor
        );
        sql = sql.replacen(&anchor, &named, 1);
    }
    sql
}

/// Splice the model's NAMED table CHECK clauses into the CREATE TABLE
/// constraint list (ADR-0014: inline on both dialects, never a follow-up
/// ALTER).
///
/// sea-query has no named-CHECK form — `TableCreateStatement::check` renders a
/// bare `CHECK (...)` — so ferro renders the whole clause itself and appends it
/// where sea-query closes the list, the same "we control both the anchor bytes
/// and the emission order" reasoning as [`name_sqlite_inline_fks`]. Splicing
/// before any CHECK text exists keeps the operation independent of the
/// predicate body's contents.
fn append_named_table_checks(
    create_sql: String,
    model: &SchemaModel,
    dialect: Dialect,
) -> Result<String, EmissionError> {
    if model.table_checks.is_empty() {
        return Ok(create_sql);
    }
    let clauses = model
        .table_checks
        .iter()
        .map(|check| {
            let body =
                render_table_check_body(check, dialect, &model.columns).map_err(|message| {
                    EmissionError {
                        message: format!("{message} on table '{}'", model.table_name),
                    }
                })?;
            Ok(format!(
                "CONSTRAINT {} CHECK ({body})",
                quote_ident(&check.name)
            ))
        })
        .collect::<Result<Vec<_>, EmissionError>>()?
        .join(", ");
    // Both builders close the column/constraint list with a literal " )" and
    // emit nothing after it for the table options ferro sets. A sea-query
    // upgrade that changes that is a loud emission failure, never a silently
    // dropped constraint.
    let head = create_sql.strip_suffix(" )").ok_or_else(|| EmissionError {
        message: format!(
            "Cannot inline table CHECK constraints for '{}': the rendered CREATE TABLE does \
             not end in the expected constraint-list close. SQL: {}",
            model.table_name, create_sql
        ),
    })?;
    Ok(format!("{head}, {clauses} )"))
}

pub(crate) fn find_model<'a>(
    models: &'a BTreeMap<String, &'a SchemaModel>,
    table: &str,
) -> Result<&'a SchemaModel, EmissionError> {
    models.get(table).copied().ok_or_else(|| EmissionError {
        message: format!("model '{}' not found in IR context", table),
    })
}

pub(crate) fn find_column<'a>(
    model: &'a SchemaModel,
    column: &str,
) -> Result<&'a SchemaColumn, EmissionError> {
    model
        .columns
        .iter()
        .find(|c| c.name == column)
        .ok_or_else(|| EmissionError {
            message: format!(
                "column '{}.{}' not found in IR context",
                model.table_name, column
            ),
        })
}

/// Render the full `CREATE TABLE` emission for one model, folding foreign keys
/// INLINE so the output is byte-identical to the runtime JSON path on both
/// backends. This is the single create-table emitter for the AddTable path.
///
/// # Errors
/// Returns an [`EmissionError`] when a column's storage type cannot be resolved
/// from its IR metadata.
pub fn render_create_table(
    model: &SchemaModel,
    dialect: Dialect,
) -> Result<CreateTableEmission, EmissionError> {
    render_create_table_as(model, dialect, None)
}

/// [`render_create_table`], with the `CREATE TABLE` statement naming
/// `table_name_override` instead of the model's table when one is given — a
/// SQLite table rebuild creates `_ferro_new_<table>` in the model's shape
/// (ADR-0034). Only the created table's name changes: every constraint and
/// index name, every `REFERENCES` target, and every post-create statement
/// still name the model's table, which the rebuild renames the new table to.
///
/// # Errors
/// As [`render_create_table`].
pub fn render_create_table_as(
    model: &SchemaModel,
    dialect: Dialect,
    table_name_override: Option<&str>,
) -> Result<CreateTableEmission, EmissionError> {
    render_create_table_deferring(model, dialect, table_name_override, &[])
}

/// [`render_create_table_as`], leaving out the foreign key of each column in
/// `deferred`: the plan adds those after its last `CREATE TABLE`
/// ([`deferred_foreign_keys`]). Nothing else about the emission changes.
///
/// # Errors
/// As [`render_create_table`].
pub(crate) fn render_create_table_deferring(
    model: &SchemaModel,
    dialect: Dialect,
    table_name_override: Option<&str>,
    deferred: &[&str],
) -> Result<CreateTableEmission, EmissionError> {
    let ld = dialect;
    let table_lower = model.table_name.as_str();
    let mut table_stmt = Table::create()
        .table(Alias::new(table_name_override.unwrap_or(table_lower)))
        .if_not_exists()
        .to_owned();

    // One db_check emission per column check, decided once: Postgres yields a
    // post-create statement, SQLite an inline fragment for the owning column.
    let check_emissions: Vec<(&ferro_schema_ir::SchemaCheck, CheckEmission)> = model
        .checks
        .iter()
        .map(|check| {
            (
                check,
                render_db_check(table_lower, check, dialect, ConstraintMode::Plain),
            )
        })
        .collect();
    if let Some((orphan, _)) = check_emissions.iter().find(|(check, emission)| {
        emission.inline.is_some()
            && !model
                .columns
                .iter()
                .any(|col| check.name == db_check_constraint_name(table_lower, &col.name))
    }) {
        return Err(EmissionError {
            message: format!(
                "Cannot inline CHECK constraint '{}' on table '{}': no declared column owns it.",
                orphan.name, table_lower
            ),
        });
    }

    let mut pre_create_sqls: Vec<String> = Vec::new();
    for col in &model.columns {
        let storage =
            resolve_column_storage(col, ld).map_err(|message| EmissionError { message })?;
        if let ResolvedStorage::PgEnum { type_name, labels } = &storage {
            let guard = render_pg_enum_create_type(type_name, labels);
            if !pre_create_sqls.contains(&guard) {
                pre_create_sqls.push(guard);
            }
        }
        let mut col_def = ColumnDef::new(Alias::new(&col.name));
        apply_resolved_storage(&mut col_def, &storage, ld);
        if col.primary_key {
            col_def.primary_key();
            if col.autoincrement {
                col_def.auto_increment();
            }
        }
        // PK columns get an explicit NOT NULL (the compiler clamps their IR
        // nullability to false): Postgres implies it anyway, but SQLite's
        // PRAGMA reports an INTEGER PRIMARY KEY as nullable without the
        // keyword, which reads back as a phantom nullability diff (FF-B B5).
        if !col.nullable {
            col_def.not_null();
        }
        // A generated column's clause follows its type and nullability, and
        // the column never carries a DEFAULT (ADR-0058).
        if let Some(text) = generated_column_text(model, col, dialect)? {
            col_def.extra(text);
        }
        // A SQLite db_check rides its column's definition as a named column
        // constraint (#514); Postgres has no inline fragment.
        append_inline_checks(&mut col_def, &check_emissions, table_lower, &col.name);
        // Single-column uniques are NOT inline: they are emitted as standalone
        // named `uq_` unique indexes (see `standalone_indexes`), the one shape
        // fresh-create, the ALTER path on both dialects, and Alembic
        // reflection all share.
        table_stmt.col(&mut col_def);
    }

    // Inline, NAMED foreign keys. The runtime defaults a missing `on_delete`
    // to CASCADE (`fk_action_from_str(None) == Cascade`), preserved here.
    for fk in model
        .foreign_keys
        .iter()
        .filter(|fk| !deferred.contains(&fk.column.as_str()))
    {
        let action = fk_action_from_str(fk.on_delete.as_deref());
        table_stmt.foreign_key(
            ForeignKey::create()
                .name(fk_constraint_name(table_lower, fk))
                .from(Alias::new(table_lower), Alias::new(&fk.column))
                .to(Alias::new(&fk.to_table), Alias::new(&fk.to_column))
                .on_delete(action),
        );
    }

    let create_sql = match dialect {
        Dialect::Sqlite => name_sqlite_inline_fks(table_stmt.build(SqliteQueryBuilder), model),
        Dialect::Postgres => table_stmt.build(PostgresQueryBuilder),
    };
    let create_sql = append_named_table_checks(create_sql, model, dialect)?;

    let (post_create_sqls, mut reports) = post_create_artifacts(model, &check_emissions, dialect);
    let rls =
        row_security_statements(model, dialect).map_err(|message| EmissionError { message })?;
    reports.extend(rls.warning);
    Ok(CreateTableEmission {
        pre_create_sqls,
        create_sql,
        post_create_sqls,
        row_security_sqls: rls.statements,
        reports,
    })
}

/// What a generated column's definition carries after its type and
/// nullability, as `CREATE TABLE` writes it: the `GENERATED ALWAYS AS (…)
/// STORED` clause and, on SQLite, its range guard. `None` for a plain
/// column. The SQLite live read compares this text with what
/// `sqlite_master` stores (ADR-0060).
///
/// # Errors
/// The expression or the column's storage does not render.
pub(crate) fn generated_column_text(
    model: &SchemaModel,
    col: &ferro_schema_ir::SchemaColumn,
    dialect: Dialect,
) -> Result<Option<String>, EmissionError> {
    let Some(expr) = &col.generated else {
        return Ok(None);
    };
    let mut text = render_generated_clause(expr, dialect, &model.columns).map_err(|message| {
        EmissionError {
            message: format!(
                "Cannot render generated column '{}.{}': {message}",
                model.table_name, col.name
            ),
        }
    })?;
    // SQLite has 64-bit integers and stores an overflowing float as inf; the
    // guard enforces the range Postgres stores, so a value that fails there
    // fails here (value parity covers failures).
    if dialect == Dialect::Sqlite
        && let Some((name, body)) = sqlite_generated_guard(col, &model.columns)
            .map_err(|message| EmissionError { message })?
    {
        text.push_str(&format!(
            " CONSTRAINT {} CHECK ({body})",
            quote_ident(&name)
        ));
    }
    Ok(Some(text))
}

/// `CREATE [UNIQUE] INDEX` for one index: the one renderer of every emitter's
/// index (the create pass, the reconciliation pass, the generator).
///
/// `mode` is the token after `INDEX` ([`IndexMode`]): `IF NOT EXISTS` for
/// every emitter's plain statement, `CONCURRENTLY` for the generator's Postgres
/// index step (ADR-0044). The two renderings differ by that token only.
pub(crate) fn render_index_sql(
    table_lower: &str,
    name: &str,
    columns: &[String],
    unique: bool,
    dialect: Dialect,
    mode: IndexMode,
) -> String {
    let mut stmt = Index::create()
        .name(name)
        .table(Alias::new(table_lower))
        .to_owned();
    if unique {
        stmt.unique();
    }
    for col in columns {
        stmt.col(Alias::new(col));
    }
    let bare = match dialect {
        Dialect::Sqlite => stmt.to_string(SqliteQueryBuilder),
        Dialect::Postgres => stmt.to_string(PostgresQueryBuilder),
    };
    let head = if unique {
        "CREATE UNIQUE INDEX "
    } else {
        "CREATE INDEX "
    };
    match bare.strip_prefix(head) {
        Some(rest) => format!("{head}{} {rest}", mode.create_token()),
        // sea-query always opens with `head`; never reached.
        None => bare,
    }
}

/// The standalone indexes/uniques the create path emits as separate
/// `CREATE [UNIQUE] INDEX` statements: every `model.indexes` and every
/// `model.uniques` (single-column uniques included — nothing is inline).
/// Returned as (name, columns, unique).
pub(crate) fn standalone_indexes(model: &SchemaModel) -> Vec<(String, Vec<String>, bool)> {
    let mut out = Vec::new();
    for index in &model.indexes {
        out.push((index.name.clone(), index.columns.clone(), index.unique));
    }
    for unique in &model.uniques {
        out.push((unique.name.clone(), unique.columns.clone(), true));
    }
    out
}

/// Append every inline db_check fragment owned by `column` to its definition.
/// The owner is matched by constraint name, the same rule `emit_add_column`
/// uses (`ck_<table>_<col>`).
fn append_inline_checks(
    col_def: &mut ColumnDef,
    check_emissions: &[(&ferro_schema_ir::SchemaCheck, CheckEmission)],
    table: &str,
    column: &str,
) {
    let owned_name = db_check_constraint_name(table, column);
    for (check, emission) in check_emissions {
        if check.name == owned_name
            && let Some(inline) = &emission.inline
        {
            col_def.extra(inline.clone());
        }
    }
}

fn post_create_artifacts(
    model: &SchemaModel,
    check_emissions: &[(&ferro_schema_ir::SchemaCheck, CheckEmission)],
    dialect: Dialect,
) -> (Vec<String>, Vec<Report>) {
    let table_lower = model.table_name.as_str();
    let mut statements = Vec::new();
    let mut reports = Vec::new();

    for (name, columns, unique) in standalone_indexes(model) {
        statements.push(render_index_sql(
            table_lower,
            &name,
            &columns,
            unique,
            dialect,
            IndexMode::Plain,
        ));
    }

    // Inline fragments already rode their column in the CREATE TABLE.
    for (_, emission) in check_emissions {
        if let Some(stmt) = &emission.statement {
            statements.push(stmt.clone());
        }
        reports.extend(emission.warning.iter().cloned());
    }

    (statements, reports)
}

/// Order `AddTable` models so each table's FK targets are created before it.
///
/// Delegates to [`crate::order_by_dependencies`] for the dependency
/// semantics: a self-referential FK and a FK to a table outside this add set
/// do not constrain ordering, and of tables that reference each other the
/// first in input order comes first, its key to a later table a forward
/// reference ([`deferred_foreign_keys`]).
pub fn order_models_for_create<'a>(models: &[&'a SchemaModel]) -> Vec<&'a SchemaModel> {
    crate::order_by_dependencies(
        models.to_vec(),
        |model| model.table_name.clone(),
        |model| {
            model
                .foreign_keys
                .iter()
                .map(|fk| fk.to_table.clone())
                .collect()
        },
    )
}

/// The deferred keys of new tables created in the order `ordered`
/// ([`order_models_for_create`]): each foreign key whose target is another
/// of them that comes later. Postgres refuses a `REFERENCES` to a table that
/// does not exist yet, so the key is left out of its `CREATE TABLE` and
/// added after the last one; dropping the tables, it goes before the first
/// `DROP TABLE`, which Postgres refuses while the key stands (#304).
///
/// ```text
/// class Captain(Model):                    CREATE TABLE "captain" ( "crew_id" integer, … )
///     crew_id: int | None = Field(         CREATE TABLE "crew" ( …, CONSTRAINT
///         default=None, foreign_key="Crew")    "fk_crew_captain_id_captain" … )
/// class Crew(Model):                       ALTER TABLE "captain" ADD CONSTRAINT
///     captain_id: int | None = Field(          "fk_captain_crew_id_crew" …
///         default=None, foreign_key=Captain)
/// ```
///
/// In table order, then column order. A self-reference is never deferred,
/// nor a key to a table outside `ordered`. Empty on SQLite, which accepts
/// the forward reference and cannot add a constraint to a table that exists.
/// This is the one decision of which key is deferred: the planner plans from
/// it and every emitter reads the plan (AGENTS.md § I-1).
pub(crate) fn deferred_foreign_keys<'a>(
    ordered: &[&'a SchemaModel],
    dialect: Dialect,
) -> Vec<(&'a SchemaModel, &'a ferro_schema_ir::SchemaForeignKey)> {
    if dialect != Dialect::Postgres {
        return Vec::new();
    }
    let mut deferred = Vec::new();
    for (index, model) in ordered.iter().enumerate() {
        let later = |table: &str| {
            ordered[index + 1..]
                .iter()
                .any(|other| other.table_name == table)
        };
        let mut keys: Vec<&ferro_schema_ir::SchemaForeignKey> = model
            .foreign_keys
            .iter()
            .filter(|fk| later(&fk.to_table))
            .collect();
        keys.sort_by_key(|fk| model.columns.iter().position(|col| col.name == fk.column));
        deferred.extend(keys.into_iter().map(|fk| (*model, fk)));
    }
    deferred
}

/// What an `ADD COLUMN` of one column also creates: the column's riders.
///
/// ```text
/// class Author(Model):
///     email: str | None = Field(unique=True, index=True)   ADD COLUMN "email" …
///     team_id: int = Field(foreign_key=Team)               + uq_author_email, idx_author_email
///                                                          + ck_author_email (a db_check)
///                                                          + fk_author_team_id_team
/// ```
///
/// Read by every place that must agree on it: the planner, which plans no
/// separate op for a rider of a column it adds; [`emit_add_column`], which
/// renders them; the generator's staged constraints and its phase table,
/// which find them on the column's step.
#[derive(Clone, Debug, Default, PartialEq)]
pub(crate) struct Riders<'a> {
    /// The `idx_` index the column's own `index` flag declares.
    pub index: Option<String>,
    /// The `uq_` unique index the column's own `unique` flag declares.
    pub unique: Option<String>,
    /// The column's own check (`ck_<table>_<col>`, a `db_check`).
    pub check: Option<&'a ferro_schema_ir::SchemaCheck>,
    /// The foreign key declared on the column.
    pub foreign_key: Option<&'a ferro_schema_ir::SchemaForeignKey>,
}

impl Riders<'_> {
    /// The rider indexes as `(name, columns, unique)`, unique first: the
    /// standalone `CREATE [UNIQUE] INDEX` statements fresh-create emits for
    /// the flags (FF-B B4/D1), each over the one column.
    pub(crate) fn indexes(&self, column: &str) -> Vec<(String, Vec<String>, bool)> {
        let unique = self
            .unique
            .iter()
            .map(|name| (name.clone(), vec![column.to_string()], true));
        let index = self
            .index
            .iter()
            .map(|name| (name.clone(), vec![column.to_string()], false));
        unique.chain(index).collect()
    }

    /// Whether the index `name` rides the column.
    pub(crate) fn has_index(&self, name: &str) -> bool {
        self.unique.as_deref() == Some(name) || self.index.as_deref() == Some(name)
    }

    /// Whether the check `name` rides the column.
    pub(crate) fn has_check(&self, name: &str) -> bool {
        self.check.is_some_and(|check| check.name == name)
    }
}

/// The riders of `column` on `model` ([`Riders`]): the one statement of what
/// an `ADD COLUMN` of it also creates. Empty for a column `model` lacks.
pub(crate) fn column_riders<'a>(model: &'a SchemaModel, column: &str) -> Riders<'a> {
    let table = model.table_name.as_str();
    let Some(col) = model.columns.iter().find(|col| col.name == column) else {
        return Riders::default();
    };
    let own_check = db_check_constraint_name(table, column);
    Riders {
        index: col.index.then(|| single_index_name(table, column)),
        unique: col.unique.then(|| single_unique_index_name(table, column)),
        check: model
            .checks
            .iter()
            .find(|check| check.name == own_check && check.column == column),
        foreign_key: model.foreign_keys.iter().find(|fk| fk.column == column),
    }
}

/// The `ALTER TABLE … ADD COLUMN` emission for one new column of an existing
/// table, with everything that rides it: its backfill-default drop, its
/// single-column unique/index, its column check and its foreign key. A native
/// enum column carries the idempotent type guard ahead of the add unless
/// `types_created_by_plan` names its type — that plan's `CreateEnumType` op
/// already created it.
///
/// `constraints` is [`ConstraintMode::Plain`] on every emitter but the
/// generator, which adds the column's foreign key and check `NOT VALID` on an
/// existing Postgres table (ADR-0043).
///
/// `live_body` is the expression of a column the target holds generated as a
/// live catalog printed it (a down toward a live database), which its IR
/// does not declare.
pub(crate) fn emit_add_column(
    table: &str,
    column: &str,
    model: &SchemaModel,
    dialect: Dialect,
    types_created_by_plan: &BTreeSet<String>,
    constraints: ConstraintMode,
    live_body: Option<&str>,
) -> Result<EmissionResult, EmissionError> {
    let col = find_column(model, column)?;
    let generated = col.generated.is_some() || live_body.is_some();
    let ld = dialect;
    let storage = resolve_column_storage(col, ld).map_err(|message| EmissionError { message })?;

    if col.primary_key {
        return Err(EmissionError {
            message: format!(
                "Cannot add column '{}.{}': it is a primary key, and primary keys cannot \
                 be added to existing tables. Generate a reviewed migration with \
                 `ferro migrate new`.",
                table, column
            ),
        });
    }

    // Field defaults are Pydantic/client defaults. ADD COLUMN uses them only
    // as a temporary backfill for NOT NULL; nullable adds stay DEFAULT-free.
    // A generated column needs none: the database computes every row.
    let json_backfill = if col.nullable || generated {
        None
    } else {
        col.default
            .as_ref()
            .and_then(|d| render_json_backfill_default(d, &storage, dialect))
    };
    let scalar_backfill = if col.nullable || generated || json_backfill.is_some() {
        None
    } else {
        col.default.as_ref().and_then(literal_default_value)
    };
    let has_backfill = json_backfill.is_some() || scalar_backfill.is_some();
    if !col.nullable && !has_backfill && !generated {
        return Err(EmissionError {
            message: format!(
                "Cannot add NOT NULL column '{}.{}' to an existing table: it has no \
                 literal default to backfill existing rows. Make the field nullable, \
                 give it a literal default, or generate a reviewed migration with \
                 `ferro migrate new`.",
                table, column
            ),
        });
    }

    let mut col_def = ColumnDef::new(Alias::new(column));
    apply_resolved_storage(&mut col_def, &storage, ld);
    if !col.nullable {
        col_def.not_null();
    }
    if let Some(expr) = &json_backfill {
        col_def.default(Expr::cust(expr.clone()));
    } else if let Some(default_value) = &scalar_backfill {
        col_def.default(default_value.clone());
    }
    // The clause `CREATE TABLE` writes, after the type and nullability.
    if let Some(text) = generated_column_text(model, col, dialect)? {
        col_def.extra(text);
    } else if let Some(body) = live_body {
        col_def.extra(ferro_ddl_lowering::render_stored_generated_clause(body));
    }

    let riders = column_riders(model, column);
    // The column's db_check: Postgres runs its idempotent ALTER after the add;
    // SQLite carries it inline on the added column (#514).
    let check_emissions: Vec<(&ferro_schema_ir::SchemaCheck, CheckEmission)> = riders
        .check
        .iter()
        .map(|check| (*check, render_db_check(table, check, dialect, constraints)))
        .collect();
    append_inline_checks(&mut col_def, &check_emissions, table, column);

    // SQLite's ADD COLUMN accepts a column-level REFERENCES clause only when
    // the added column's default is NULL — a nullable add, which never carries
    // a DEFAULT here. Any other shape keeps its column and warns below.
    let fk = riders.foreign_key;
    let sqlite_inline_fk = dialect == Dialect::Sqlite && col.nullable;
    if let Some(fk) = fk
        && sqlite_inline_fk
    {
        col_def.extra(render_sqlite_add_column_references(fk));
    }

    let stmt = Table::alter()
        .table(Alias::new(table))
        .add_column(&mut col_def)
        .to_owned();

    let mut result = EmissionResult::default();
    // A native-enum column needs its type to exist first (idempotent guard).
    if let ResolvedStorage::PgEnum { type_name, labels } = &storage
        && !types_created_by_plan.contains(type_name)
    {
        result
            .statements
            .push(render_pg_enum_create_type(type_name, labels));
    }
    result.statements.push(match dialect {
        Dialect::Sqlite => stmt.to_string(SqliteQueryBuilder),
        Dialect::Postgres => stmt.to_string(PostgresQueryBuilder),
    });

    // SQLite has no `ALTER COLUMN … DROP DEFAULT`, and the pass never rebuilds
    // a table (ADR-0014): there the column keeps the model's literal as its
    // `DEFAULT`, so its nullability and type are the model's (ADR-0034, the
    // SQLite exception). A generated migration rebuilds the table instead,
    // with no `DEFAULT` (the op's `Execution::Rebuild` verdict, ADR-0046).
    if has_backfill && dialect == Dialect::Postgres {
        result.statements.push(format!(
            "ALTER TABLE {} ALTER COLUMN {} DROP DEFAULT",
            quote_ident(table),
            quote_ident(column)
        ));
    }

    for (name, columns, unique) in riders.indexes(column) {
        result.statements.push(render_index_sql(
            table,
            &name,
            &columns,
            unique,
            dialect,
            IndexMode::Plain,
        ));
    }

    for (_, emission) in check_emissions {
        if let Some(stmt) = emission.statement {
            result.statements.push(stmt);
        }
        result.reports.extend(emission.warning);
    }

    if let Some(fk) = fk {
        match dialect {
            Dialect::Postgres => result
                .statements
                .push(render_add_fk_sql(table, fk, constraints)),
            Dialect::Sqlite if sqlite_inline_fk => {}
            Dialect::Sqlite => result.reports.push(sqlite_in_place_report(
                InPlaceChange::AddForeignKey,
                Subject::column(table, column),
                format!(
                    "Added foreign-key column '{}.{}' without its FOREIGN KEY constraint: \
                     SQLite's ADD COLUMN accepts a REFERENCES clause only for a column whose \
                     default is NULL, and this column is NOT NULL with a backfill default. \
                     Referential integrity for this column is not database-enforced.",
                    table, column
                ),
            )),
        }
    }

    Ok(result)
}

/// The SQL value existing rows get for a `NOT NULL` column that is new to
/// them, decided as [`emit_add_column`] decides its backfill `DEFAULT`: a
/// JSON container rendered for the column's storage, else the scalar literal.
/// `None` for a nullable column, or one with no literal default (rows then
/// get no value, and a `NOT NULL` column refuses them).
///
/// # Errors
/// The column's storage cannot be resolved.
pub(crate) fn backfill_value_sql(
    col: &SchemaColumn,
    dialect: Dialect,
) -> Result<Option<String>, EmissionError> {
    if col.nullable {
        return Ok(None);
    }
    let Some(default) = &col.default else {
        return Ok(None);
    };
    let storage =
        resolve_column_storage(col, dialect).map_err(|message| EmissionError { message })?;
    if let Some(json) = render_json_backfill_default(default, &storage, dialect) {
        return Ok(Some(json));
    }
    Ok(literal_default_value(default).map(|value| match dialect {
        Dialect::Sqlite => SqliteQueryBuilder.value_to_string(&value),
        Dialect::Postgres => PostgresQueryBuilder.value_to_string(&value),
    }))
}

/// `ALTER TABLE ... ADD CONSTRAINT ... FOREIGN KEY ... ON DELETE ...` for one
/// IR foreign key. Postgres-only — SQLite cannot add table constraints to an
/// existing table: a nullable added column carries
/// `render_sqlite_add_column_references` inline, and every other shape warns.
/// `mode` appends ` NOT VALID` for the generator's staged foreign key on an
/// existing Postgres table ([`ConstraintMode`], ADR-0043).
pub(crate) fn render_add_fk_sql(
    table: &str,
    fk: &ferro_schema_ir::SchemaForeignKey,
    mode: ConstraintMode,
) -> String {
    format!(
        "ALTER TABLE {} ADD CONSTRAINT {} FOREIGN KEY ({}) REFERENCES {} ({}) ON DELETE {}{}",
        quote_ident(table),
        quote_ident(&fk_constraint_name(table, fk)),
        quote_ident(&fk.column),
        quote_ident(&fk.to_table),
        quote_ident(&fk.to_column),
        fk_action_sql(fk_action_from_str(fk.on_delete.as_deref())),
        mode.suffix(),
    )
}

/// Find the declared FK for `column` on `table` in the new-IR model.
pub(crate) fn find_foreign_key<'a>(
    model: &'a SchemaModel,
    table: &str,
    column: &str,
) -> Result<&'a ferro_schema_ir::SchemaForeignKey, EmissionError> {
    model
        .foreign_keys
        .iter()
        .find(|fk| fk.column == column)
        .ok_or_else(|| EmissionError {
            message: format!(
                "Foreign-key operation for '{}.{}' has no matching FK in the declared IR",
                table, column
            ),
        })
}

/// Why Postgres's in-place type change of `column` on `table` from
/// `old_col` to `new_col` does not run on any emitter ([`withheld_alter`]).
pub(crate) enum WithheldAlter {
    /// A primary-key column: the change is the primary-key recipe's
    /// ([`crate::Refusal::PrimaryKeyChange`]).
    PrimaryKey,
    /// To, from or between native enum types, which no statement converts
    /// in place ([`crate::Refusal::EnumTypeMove`]).
    EnumTypeMove(crate::Refusal),
    /// A conversion that could reinterpret or destroy stored values, refused
    /// with a warning, from the live storage it names.
    Conversion(
        ferro_ddl_lowering::RefusedConversion,
        ferro_ddl_lowering::CanonicalType,
    ),
}

/// Why Postgres's in-place type change from `old_col` to `new_col` is
/// withheld, if it is: the one decision the renderer refuses or warns by
/// and the planner leaves the column's checks, policies and generated
/// columns standing by, compared against the live table. A live type ferro
/// cannot read is no conversion it knows to refuse.
pub(crate) fn withheld_alter(
    table: &str,
    column: &str,
    old_col: &SchemaColumn,
    new_col: &SchemaColumn,
) -> Option<WithheldAlter> {
    if old_col.primary_key || new_col.primary_key {
        return Some(WithheldAlter::PrimaryKey);
    }
    if let Some(refusal) = crate::plan::enum_type_move(table, column, old_col, new_col) {
        return Some(WithheldAlter::EnumTypeMove(refusal));
    }
    let Ok(ResolvedStorage::Scalar(new)) = resolve_column_storage(new_col, Dialect::Postgres)
    else {
        return None;
    };
    let old = canonical_from_schema_column(old_col, Dialect::Postgres).ok()?;
    refused_scalar_conversion(old, new).map(|kind| WithheldAlter::Conversion(kind, old))
}

/// What every emitter reports of a withheld type change ([`withheld_alter`]),
/// naming its fix: the primary-key recipe, the enum type move's recipe, or
/// the refused conversion's warning (#154 generalized: a conversion that
/// could reinterpret or destroy stored values warns and skips, never a
/// silent ALTER).
pub(crate) fn withheld_alter_report(
    table: &str,
    column: &str,
    old_col: &SchemaColumn,
    new_col: &SchemaColumn,
    withheld: &WithheldAlter,
) -> Option<Report> {
    match withheld {
        WithheldAlter::PrimaryKey => Some(ferro_ddl_lowering::primary_key_type_kept_warning(
            table,
            column,
            &crate::Refusal::PrimaryKeyChange {
                table: table.to_string(),
            }
            .to_string(),
        )),
        WithheldAlter::EnumTypeMove(crate::Refusal::EnumTypeMove {
            table,
            column,
            keep,
        }) => Some(ferro_ddl_lowering::enum_type_move_report(
            table,
            column,
            keep.as_deref(),
        )),
        WithheldAlter::EnumTypeMove(_) => None,
        WithheldAlter::Conversion(kind, old_canonical) => {
            let Ok(ResolvedStorage::Scalar(new_canonical)) =
                resolve_column_storage(new_col, Dialect::Postgres)
            else {
                return None;
            };
            Some(refused_conversion_warning(
                *kind,
                table,
                column,
                &old_col.db_type.clone().unwrap_or_default(),
                &pg_alter_type_target(new_canonical),
                &canonical_to_db_type_token(*old_canonical, Dialect::Postgres),
            ))
        }
    }
}

/// `table.column`'s type change from `old_col` to `new_col` on `dialect`.
/// `old_type_name` is the type name a live database holds for the column
/// when its token does not spell it (`json_text`, `char(5)`, or `""` for no
/// type); SQLite's report prints it, and otherwise the type the create pass
/// writes for `old_col`.
pub(crate) fn emit_alter_column_type(
    table: &str,
    column: &str,
    old_col: &SchemaColumn,
    new_col: &SchemaColumn,
    old_type_name: Option<&str>,
    dialect: Dialect,
) -> Result<EmissionResult, EmissionError> {
    let mut result = EmissionResult::default();
    let ld = dialect;

    match dialect {
        Dialect::Postgres => {
            // A withheld change runs nowhere, and every emitter says why in
            // the words that name its fix.
            if let Some(withheld) = withheld_alter(table, column, old_col, new_col) {
                result.reports.extend(withheld_alter_report(
                    table, column, old_col, new_col, &withheld,
                ));
                return Ok(result);
            }
            let cannot = |message: String| EmissionError {
                message: format!("Cannot alter type for '{}.{}': {}", table, column, message),
            };
            let ResolvedStorage::Scalar(new_canonical) =
                resolve_column_storage(new_col, ld).map_err(cannot)?
            else {
                return Err(cannot(
                    "a native enum target is an enum type move; this is a ferro bug, please \
                     file an issue"
                        .to_string(),
                ));
            };
            let target = pg_alter_type_target(new_canonical);
            // PROTOTYPE #1083
            use ferro_ddl_lowering::CanonicalType as C;
            let old = canonical_from_schema_column(old_col, ld).ok();
            let text_like = matches!(old, Some(C::Text | C::Varchar(_) | C::Char(_) | C::Json | C::Jsonb) | None);
            let using = match new_canonical {
                C::Jsonb if !text_like => format!("to_jsonb({})", quote_ident(column)),
                C::Json if !text_like => format!("to_json({})", quote_ident(column)),
                _ => format!("{}::{}", quote_ident(column), target),
            };
            result.statements.push(format!(
                "ALTER TABLE {table} ALTER COLUMN {col} TYPE {target} USING {using}",
                table = quote_ident(table),
                col = quote_ident(column),
                target = target,
            ));
        }
        Dialect::Sqlite => {
            if old_col.primary_key || new_col.primary_key {
                return Ok(result);
            }
            // The type the create pass writes for a column: the one storage
            // decision (I-1 item 3), an enum's `varchar(<longest label>)`
            // included.
            let written = |col: &SchemaColumn| {
                sqlite_column_type(col).map_err(|message| EmissionError {
                    message: format!("Cannot alter type for '{table}.{column}': {message}"),
                })
            };
            // A live name its token does not spell is printed as held; a
            // column declared with no type says so rather than print `''`.
            let has = match old_type_name {
                Some("") => "has no declared type".to_string(),
                Some(name) => format!("has type '{name}'"),
                None => format!("has type '{}'", written(old_col)?),
            };
            // Whether the type changed is the planner's one decision
            // (`schema_columns_storage_drift`): every change it plans is
            // reported, with no second comparison here (I-1 item 3).
            result.reports.push(sqlite_in_place_report(
                InPlaceChange::AlterColumnType,
                Subject::column(table, column),
                format!(
                    "Column '{table}.{column}' {has} but the model expects '{}', and SQLite \
                     cannot change a column's type in place.",
                    written(new_col)?,
                ),
            ));
        }
    }
    Ok(result)
}

pub(crate) fn emit_alter_column_nullability(
    table: &str,
    column: &str,
    old_col: &SchemaColumn,
    new_col: &SchemaColumn,
    dialect: Dialect,
) -> EmissionResult {
    let mut result = EmissionResult::default();
    if old_col.primary_key || new_col.primary_key {
        return result;
    }

    match dialect {
        Dialect::Postgres => {
            if !new_col.nullable && old_col.nullable {
                result.statements.push(format!(
                    "ALTER TABLE {} ALTER COLUMN {} SET NOT NULL",
                    quote_ident(table),
                    quote_ident(column),
                ));
            } else if new_col.nullable && !old_col.nullable {
                result.statements.push(format!(
                    "ALTER TABLE {} ALTER COLUMN {} DROP NOT NULL",
                    quote_ident(table),
                    quote_ident(column),
                ));
            }
        }
        Dialect::Sqlite => {
            if old_col.nullable != new_col.nullable {
                result.reports.push(sqlite_in_place_report(
                    InPlaceChange::AlterColumnNullability,
                    Subject::column(table, column),
                    format!(
                        "Column '{}.{}' is {} in the database but the model expects {}. SQLite \
                         cannot change column nullability in place.",
                        table,
                        column,
                        if old_col.nullable {
                            "nullable"
                        } else {
                            "NOT NULL"
                        },
                        if new_col.nullable {
                            "nullable"
                        } else {
                            "NOT NULL"
                        },
                    ),
                ));
            }
        }
    }
    result
}

#[cfg(test)]
pub(crate) use ferro_ddl_lowering::{
    composite_index_name as test_composite_index_name,
    composite_unique_index_name as test_composite_unique_index_name,
    db_check_constraint_name as test_db_check_constraint_name,
    single_index_name as test_single_index_name,
};
