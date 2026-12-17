//! Canonical DDL lowering shared across Ferro emitters (AGENTS.md I-1).
//!
//! Type tokens, constraint naming, and column-definition helpers used by
//! `ferro-migrate` and (eventually) the runtime schema emitter.

mod policy_expr;
mod value_expr;

pub use value_expr::{
    NullRule, VALUE_FUNCTIONS, ValueColumn, ValueFunction, ValueSignature, ValueType, ValueTyping,
    check_expr_columns, first_failing_step, generated_storage_refusal, literal_type,
    render_generated_clause, render_sqlite_generated_guard, render_stored_generated_clause,
    render_value_expr, schema_value_column, sqlite_computes_as_double, sqlite_double,
    sqlite_guard_column, sqlite_guard_name, sqlite_step_terms, type_value_expr, value_column,
    value_expr_columns, value_family_annotations, value_function, value_step_can_fail,
};

use std::collections::BTreeMap;

use ferro_schema_ir::{SchemaColumn, SchemaModel, ValueExpr};
use sea_query::{ColumnDef, ForeignKeyAction};

/// The one SQL dialect / database backend Ferro targets. Selects both the
/// rendered SQL dialect and, in the runtime crate, the connection driver.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Dialect {
    /// SQLite 3.
    #[default]
    Sqlite,
    /// PostgreSQL.
    Postgres,
}

/// Canonical, backend-resolved column type.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CanonicalType {
    Integer,
    SmallInt,
    BigInt,
    Double,
    Decimal,
    Boolean,
    Json,
    /// Postgres JSONB. Never constructed for SQLite — the `jsonb` token
    /// lowers to [`CanonicalType::Json`] at the token→canonical seam
    /// (ADR-0004), like `boolean`→`Integer` and `uuid`→`Char(32)`.
    Jsonb,
    Text,
    Varchar(Option<u32>),
    Char(u32),
    Uuid,
    DateTime,
    Timestamp,
    TimestampTz,
    Date,
    Time,
    Blob,
}

/// Apply a canonical type to a sea-query [`ColumnDef`], dialect-aware.
///
/// On SQLite the temporal/uuid/json/decimal families use SQLAlchemy's declared
/// spellings (`DATETIME`, `DATE`, `TIME`, `CHAR(32)`, `JSON`, `NUMERIC`)
/// instead of sea-query's `*_text` defaults, so a Ferro-created database
/// reflects identically to an Alembic-created one (I-1; FF-B B5). The type
/// affinity of SQLite makes the storage classes identical either way.
pub fn apply_canonical_type_for(
    col_def: &mut ColumnDef,
    canonical: CanonicalType,
    dialect: Dialect,
) {
    if dialect == Dialect::Sqlite {
        let sa_spelling = match canonical {
            CanonicalType::DateTime | CanonicalType::Timestamp | CanonicalType::TimestampTz => {
                Some("DATETIME")
            }
            CanonicalType::Date => Some("DATE"),
            CanonicalType::Time => Some("TIME"),
            CanonicalType::Uuid => Some("CHAR(32)"),
            // Jsonb is unreachable on SQLite (lowered at the token seam);
            // the arm keeps the match exhaustive and honest if it ever leaks.
            CanonicalType::Json | CanonicalType::Jsonb => Some("JSON"),
            CanonicalType::Decimal => Some("NUMERIC"),
            _ => None,
        };
        if let Some(spelling) = sa_spelling {
            col_def.custom(sea_query::Alias::new(spelling));
            return;
        }
    }
    apply_canonical_type(col_def, canonical);
}

/// Apply a canonical type to a sea-query [`ColumnDef`].
pub fn apply_canonical_type(col_def: &mut ColumnDef, canonical: CanonicalType) {
    match canonical {
        CanonicalType::Integer => {
            col_def.integer();
        }
        CanonicalType::SmallInt => {
            col_def.small_integer();
        }
        CanonicalType::BigInt => {
            col_def.big_integer();
        }
        CanonicalType::Double => {
            col_def.double();
        }
        CanonicalType::Decimal => {
            col_def.decimal();
        }
        CanonicalType::Boolean => {
            col_def.boolean();
        }
        CanonicalType::Json => {
            col_def.json();
        }
        CanonicalType::Jsonb => {
            col_def.json_binary();
        }
        CanonicalType::Text => {
            col_def.text();
        }
        CanonicalType::Varchar(None) => {
            col_def.string();
        }
        CanonicalType::Varchar(Some(n)) => {
            col_def.string_len(n);
        }
        CanonicalType::Char(n) => {
            col_def.char_len(n);
        }
        CanonicalType::Uuid => {
            col_def.uuid();
        }
        CanonicalType::DateTime => {
            col_def.date_time();
        }
        CanonicalType::Timestamp => {
            col_def.timestamp();
        }
        CanonicalType::TimestampTz => {
            col_def.timestamp_with_time_zone();
        }
        CanonicalType::Date => {
            col_def.date();
        }
        CanonicalType::Time => {
            col_def.time();
        }
        CanonicalType::Blob => {
            col_def.blob();
        }
    }
}

fn parse_varchar_token(token: &str) -> Option<u32> {
    let body = token.strip_prefix("varchar(")?.strip_suffix(')')?;
    let n: u32 = body.parse().ok()?;
    if n == 0 { None } else { Some(n) }
}

fn parse_char_token(token: &str) -> Option<u32> {
    let body = token.strip_prefix("char(")?.strip_suffix(')')?;
    let n: u32 = body.parse().ok()?;
    if n == 0 { None } else { Some(n) }
}

/// Map a canonical `db_type` token to [`CanonicalType`].
pub fn db_type_token_to_canonical(token: &str, dialect: Dialect) -> Option<CanonicalType> {
    match token {
        "text" => Some(CanonicalType::Text),
        "smallint" => Some(CanonicalType::SmallInt),
        "int" => Some(CanonicalType::Integer),
        "bigint" => Some(CanonicalType::BigInt),
        "uuid" => Some(match dialect {
            Dialect::Sqlite => CanonicalType::Char(32),
            Dialect::Postgres => CanonicalType::Uuid,
        }),
        "timestamp" => Some(match dialect {
            Dialect::Sqlite => CanonicalType::DateTime,
            Dialect::Postgres => CanonicalType::Timestamp,
        }),
        "timestamptz" => Some(match dialect {
            Dialect::Sqlite => CanonicalType::DateTime,
            Dialect::Postgres => CanonicalType::TimestampTz,
        }),
        "date" => Some(CanonicalType::Date),
        "time" => Some(CanonicalType::Time),
        "boolean" => Some(match dialect {
            Dialect::Sqlite => CanonicalType::Integer,
            Dialect::Postgres => CanonicalType::Boolean,
        }),
        "double" => Some(CanonicalType::Double),
        "numeric" => Some(CanonicalType::Decimal),
        "json" => Some(CanonicalType::Json),
        "jsonb" => Some(match dialect {
            // Storage lowering (ADR-0004): SQLite stores jsonb-declared
            // columns as plain JSON; Jsonb never exists on SQLite.
            Dialect::Sqlite => CanonicalType::Json,
            Dialect::Postgres => CanonicalType::Jsonb,
        }),
        "bytea" => Some(CanonicalType::Blob),
        "blob" => Some(CanonicalType::Blob),
        "varchar" => Some(CanonicalType::Varchar(None)),
        other => parse_varchar_token(other)
            .map(|n| CanonicalType::Varchar(Some(n)))
            .or_else(|| parse_char_token(other).map(CanonicalType::Char)),
    }
}

/// Map a resolved [`CanonicalType`] back to the canonical Ferro `db_type` token
/// vocabulary used in SchemaIR and cross-emitter parity tests.
pub fn canonical_to_db_type_token(canonical: CanonicalType, dialect: Dialect) -> String {
    match canonical {
        CanonicalType::Integer => "int".to_string(),
        CanonicalType::SmallInt => "smallint".to_string(),
        CanonicalType::BigInt => "bigint".to_string(),
        CanonicalType::Double => "double".to_string(),
        CanonicalType::Decimal => "numeric".to_string(),
        CanonicalType::Boolean => "boolean".to_string(),
        CanonicalType::Json => "json".to_string(),
        CanonicalType::Jsonb => "jsonb".to_string(),
        CanonicalType::Text => "text".to_string(),
        CanonicalType::Varchar(None) => "varchar".to_string(),
        CanonicalType::Varchar(Some(n)) => format!("varchar({n})"),
        CanonicalType::Char(n) => match (dialect, n) {
            (Dialect::Sqlite, 32) => "uuid".to_string(),
            _ => format!("char({n})"),
        },
        CanonicalType::Uuid => "uuid".to_string(),
        CanonicalType::DateTime | CanonicalType::Timestamp => "timestamp".to_string(),
        CanonicalType::TimestampTz => "timestamptz".to_string(),
        CanonicalType::Date => "date".to_string(),
        CanonicalType::Time => "time".to_string(),
        CanonicalType::Blob => "bytea".to_string(),
    }
}

/// Map `information_schema.columns` spellings to the canonical Ferro `db_type` token
/// vocabulary (mirrors legacy `pg_type_matches` / sqlite storage classes).
pub fn information_schema_to_db_type_token(
    declared_type: &str,
    char_max_len: Option<i64>,
    dialect: Dialect,
) -> String {
    let lower = declared_type.to_ascii_lowercase();
    // SQLite's `PRAGMA table_info` reports the declared type verbatim, length
    // included. SQLite does not enforce that length, so it is not schema
    // there (ADR-0034): a column created at any width reads as `varchar`.
    if dialect == Dialect::Sqlite && parse_varchar_token(&lower).is_some() {
        return "varchar".to_string();
    }
    let base = match lower.as_str() {
        "boolean" => match dialect {
            Dialect::Sqlite => "int",
            Dialect::Postgres => "boolean",
        },
        "double precision" | "double" | "real" => "double",
        "numeric" => "numeric",
        "json" => "json",
        // Honest introspection (ADR-0004): live jsonb reads back as jsonb on
        // Postgres so declared-vs-live diffs are truthful. On SQLite the
        // jsonb token has no storage of its own (Storage lowering), so any
        // hand-created JSONB spelling normalizes to json.
        "jsonb" => match dialect {
            Dialect::Postgres => "jsonb",
            Dialect::Sqlite => "json",
        },
        "bytea" => "bytea",
        "blob" => "blob",
        "text" => "text",
        "integer" => "int",
        "smallint" => "smallint",
        "bigint" => "bigint",
        "uuid" => "uuid",
        "date" => "date",
        "time without time zone" => "time",
        "timestamp without time zone" => "timestamp",
        "timestamp with time zone" => "timestamptz",
        _ if lower.contains("character varying") || lower == "varchar" => "varchar",
        _ if lower == "character" => "char",
        _ if lower.contains("smallint") => "smallint",
        _ if lower.contains("bigint") => "bigint",
        _ if lower.contains("int") => "int",
        _ if lower.contains("uuid") || lower.contains("char(32)") => "uuid",
        _ if lower.contains("timestamp with time zone") => "timestamptz",
        _ if lower.contains("timestamp") || lower.contains("datetime") => "timestamp",
        _ if lower == "date" || lower.contains("date_") => "date",
        _ if lower == "time" || lower.contains("time_") => "time",
        _ => "text",
    };
    match base {
        "varchar" => char_max_len
            .and_then(|n| u32::try_from(n).ok())
            .filter(|n| *n > 0)
            .map(|n| format!("varchar({n})"))
            .unwrap_or_else(|| "varchar".to_string()),
        "char" => char_max_len
            .and_then(|n| u32::try_from(n).ok())
            .filter(|n| *n > 0)
            .map(|n| format!("char({n})"))
            .unwrap_or_else(|| "char".to_string()),
        other => other.to_string(),
    }
}

/// Whether two [`SchemaColumn`] snapshots differ in resolved storage type.
///
/// `old_col` is the live/introspected side, `new_col` the model side. When the
/// model resolves to a native Postgres enum, drift is decided by whether the
/// live column already IS a native enum (`postgres_native_enum` from
/// introspection) — a matching live enum is a no-op; a live scalar (the old
/// varchar lowering) is drift, which the emitters then REFUSE (warn + skip).
pub fn schema_columns_storage_drift(
    old_col: &SchemaColumn,
    new_col: &SchemaColumn,
    dialect: Dialect,
) -> bool {
    if let Ok(ResolvedStorage::PgEnum { .. }) = resolve_column_storage(new_col, dialect) {
        return !old_col.postgres_native_enum;
    }
    // Both sides' scalar storage comes from the one storage decision (I-1
    // item 3). A live column carries no enum metadata, so for it this is the
    // cascade over its introspected token.
    let scalar = |col: &SchemaColumn| match resolve_column_storage(col, dialect) {
        Ok(ResolvedStorage::Scalar(canonical)) => Ok(canonical),
        _ => canonical_from_schema_column(col, dialect),
    };
    match (scalar(old_col), scalar(new_col)) {
        (Ok(old_c), Ok(new_c)) => {
            // Compare the storage the dialect actually renders, not the token
            // or the raw canonical: two canonicals that store identically are
            // the same column. On SQLite `Uuid`/`Char(32)` both store as
            // `CHAR(32)` (#141) and `DateTime`/`Timestamp`/`TimestampTz` all
            // store as `DATETIME`, so a declared `datetime` (`timestamptz`)
            // does not drift against the live `DATETIME` (token `timestamp`).
            // Real changes (int → bigint everywhere; timestamp → timestamptz
            // on Postgres) render different storage and still differ. On
            // SQLite a declared length is not storage (ADR-0034): `varchar(8)`
            // and `varchar` are the same column.
            rendered_storage_type(old_c, dialect) != rendered_storage_type(new_c, dialect)
        }
        // Reached only when canonical resolution fails for both columns. At runtime
        // both sides come from producers that always populate Some(...), so this
        // Option comparison is behavior-equivalent to the old String comparison.
        _ => old_col.db_type != new_col.db_type,
    }
}

/// The column type a canonical renders to on `dialect` — the spelling the
/// emitters write ([`sqlite_declared_type`] on SQLite, [`pg_alter_type_target`]
/// on Postgres), folded to lowercase because SQL type names are
/// case-insensitive (`CHAR(32)` from `Uuid` is `char(32)` from `Char(32)`).
/// Two canonicals with equal rendered storage are the same column type.
/// SQLite does not enforce the length in `varchar(n)` or `char(n)`, so there
/// the length is left out: `varchar(8)` and `varchar` are both `varchar`.
fn rendered_storage_type(canonical: CanonicalType, dialect: Dialect) -> String {
    match (dialect, canonical) {
        (Dialect::Sqlite, CanonicalType::Varchar(_)) => "varchar".to_string(),
        (Dialect::Sqlite, CanonicalType::Char(_) | CanonicalType::Uuid) => "char".to_string(),
        (Dialect::Sqlite, _) => sqlite_declared_type(canonical).to_ascii_lowercase(),
        (Dialect::Postgres, _) => pg_alter_type_target(canonical).to_ascii_lowercase(),
    }
}

/// Resolve a model property's `(logical_type, format, db_type)` to a canonical
/// type. A recognized `db_type` token wins; otherwise the logical-type + format
/// cascade decides. An empty/unrecognized `db_type` falls through.
///
/// Accepts both raw JSON Schema type values (`"string"` + format) **and** the
/// domain-specific `logical_type` tokens emitted by the Python SchemaIR compiler
/// (`"datetime"`, `"date"`, `"time"`, `"uuid"`, `"json"`, `"decimal"`), so that
/// compiled IR envelopes can be consumed directly by the migration planner.
pub fn canonical_from_parts(
    logical_type: &str,
    format: Option<&str>,
    db_type: &str,
    dialect: Dialect,
) -> Result<CanonicalType, String> {
    if let Some(canonical) = db_type_token_to_canonical(db_type, dialect) {
        return Ok(canonical);
    }
    match (logical_type, format) {
        // Domain-specific logical_type tokens emitted by the Python SchemaIR
        // compiler (compiler.py `_logical_type`).
        (_, Some("decimal")) => Ok(CanonicalType::Decimal),
        ("binary", _) => Ok(CanonicalType::Blob),
        ("datetime", _) => Ok(CanonicalType::TimestampTz),
        ("date", _) => Ok(CanonicalType::Date),
        // FF-B B2: `datetime.time` stores as `time` on both dialects.
        ("time", _) => Ok(CanonicalType::Time),
        ("uuid", _) => Ok(CanonicalType::Uuid),
        // Default flip (ADR-0005): derived json-family storage is JSONB on
        // Postgres — the type Postgres itself recommends. Explicit
        // db_type="json" (handled above, token wins) is the opt-out for
        // key-order/byte fidelity. SQLite lowers to JSON either way.
        ("json", _) => Ok(match dialect {
            Dialect::Sqlite => CanonicalType::Json,
            Dialect::Postgres => CanonicalType::Jsonb,
        }),
        ("decimal", _) => Ok(CanonicalType::Decimal),
        // Raw JSON Schema primitive types (introspection / token round-trip).
        ("integer", _) => Ok(CanonicalType::Integer),
        ("string", _) => Ok(CanonicalType::Varchar(None)),
        ("number", _) => Ok(CanonicalType::Double),
        ("boolean", _) => Ok(match dialect {
            Dialect::Sqlite => CanonicalType::Integer,
            Dialect::Postgres => CanonicalType::Boolean,
        }),
        ("object" | "array", _) => Ok(match dialect {
            // Same default flip as the compiled `"json"` token above.
            Dialect::Sqlite => CanonicalType::Json,
            Dialect::Postgres => CanonicalType::Jsonb,
        }),
        _ => Err(format!("unknown logical_type '{logical_type}'")),
    }
}

/// Resolve a [`SchemaColumn`] to its canonical storage type.
pub fn canonical_from_schema_column(
    col: &SchemaColumn,
    dialect: Dialect,
) -> Result<CanonicalType, String> {
    canonical_from_parts(
        &col.logical_type,
        col.format.as_deref(),
        col.db_type.as_deref().unwrap_or(""),
        dialect,
    )
    .map_err(|reason| format!("unresolvable type on column '{}': {reason}", col.name))
}

/// Resolve a [`SchemaColumn`] to its logical codec type — the Python-facing
/// value family — without applying an explicit `db_type` override. Storage may
/// legally widen away from this family (e.g. UUID stored as `text`); the
/// logical canonical preserves bind/decode shapes.
pub fn logical_canonical_from_schema_column(
    col: &SchemaColumn,
    dialect: Dialect,
) -> Result<CanonicalType, String> {
    canonical_from_parts(&col.logical_type, col.format.as_deref(), "", dialect).map_err(|reason| {
        format!(
            "unresolvable logical type on column '{}': {reason}",
            col.name
        )
    })
}

/// A column's fully resolved storage: either a scalar [`CanonicalType`] or a
/// native Postgres enum type. This is THE derived-type decision table for
/// every emitter (FF-B B2) — the Alembic bridge consumes it mechanically over
/// FFI, so no Python code re-derives storage from `(logical_type, format)`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ResolvedStorage {
    /// An ordinary scalar column type.
    Scalar(CanonicalType),
    /// A native Postgres enum: `CREATE TYPE <type_name> AS ENUM (<labels>)`,
    /// column typed as `<type_name>`. Postgres dialect only — on SQLite enum
    /// columns resolve to `Scalar(Varchar(max label length))`, matching what
    /// SQLAlchemy renders for `sa.Enum`.
    PgEnum {
        type_name: String,
        labels: Vec<String>,
    },
}

/// Stringify enum label values exactly as the Alembic bridge does (`str(v)` on
/// each member value): strings as-is, numbers via their decimal spelling,
/// booleans Python-style. Pinned by the int-enum bridge tests
/// (`test_standard_enum_generates_with_name`: labels `{"1", "2", "3"}`).
pub fn enum_label_strings(values: &[serde_json::Value]) -> Vec<String> {
    values
        .iter()
        .map(|v| match v {
            serde_json::Value::String(s) => s.clone(),
            serde_json::Value::Number(n) => n.to_string(),
            serde_json::Value::Bool(true) => "True".to_string(),
            serde_json::Value::Bool(false) => "False".to_string(),
            other => other.to_string(),
        })
        .collect()
}

/// Resolve a [`SchemaColumn`] to its storage decision. An EXPLICIT `db_type`
/// token wins (the user's override; `db_type_explicit` marks it); otherwise
/// `enum_values` selects native enum storage; otherwise the
/// [`canonical_from_parts`] cascade decides — where a non-explicit `db_type`
/// (live introspected columns; derived tokens) still resolves the scalar.
pub fn resolve_column_storage(
    col: &SchemaColumn,
    dialect: Dialect,
) -> Result<ResolvedStorage, String> {
    if col.db_type_explicit.unwrap_or(false)
        && let Some(canonical) =
            db_type_token_to_canonical(col.db_type.as_deref().unwrap_or(""), dialect)
    {
        return Ok(ResolvedStorage::Scalar(canonical));
    }
    if let Some(values) = col.enum_values.as_ref().filter(|v| !v.is_empty()) {
        let labels = enum_label_strings(values);
        return Ok(match dialect {
            Dialect::Postgres => ResolvedStorage::PgEnum {
                type_name: col
                    .enum_type_name
                    .clone()
                    .unwrap_or_else(|| col.name.clone()),
                labels,
            },
            Dialect::Sqlite => {
                let max_len = labels.iter().map(|l| l.chars().count()).max().unwrap_or(0);
                let max_len = u32::try_from(max_len).unwrap_or(u32::MAX);
                ResolvedStorage::Scalar(CanonicalType::Varchar(if max_len == 0 {
                    None
                } else {
                    Some(max_len)
                }))
            }
        });
    }
    canonical_from_schema_column(col, dialect).map(ResolvedStorage::Scalar)
}

/// The SQLite range guard of generated column `col` of a table with
/// `columns`, as its constraint name and CHECK body: the one decision every
/// emitter's SQLite `CREATE TABLE` frames as `CONSTRAINT "<name>" CHECK
/// (<body>)` after the column's `STORED`. `None` for a plain column, a
/// column whose Postgres storage is no scalar, or an expression nothing in
/// which can overflow.
///
/// # Errors
/// The column's storage does not resolve, or its expression does not
/// render ([`render_value_expr`]).
pub fn sqlite_generated_guard(
    col: &SchemaColumn,
    columns: &[SchemaColumn],
) -> Result<Option<(String, String)>, String> {
    let Some(expr) = &col.generated else {
        return Ok(None);
    };
    let ResolvedStorage::Scalar(storage) = resolve_column_storage(col, Dialect::Postgres)? else {
        return Ok(None);
    };
    Ok(
        render_sqlite_generated_guard(&col.name, storage, expr, columns)?
            .map(|body| (sqlite_guard_name(&col.name), body)),
    )
}

/// The idempotent `CREATE TYPE ... AS ENUM` guard for a native Postgres enum.
/// Same DO-block pattern as [`render_db_check`]: it only *adds when absent*
/// (schema-scoped via `current_schema()`), so a second boot against an
/// already-migrated schema is a no-op. The runtime create pass never drops a
/// type or removes a label: emission there is additive, and removals belong
/// in reviewed migrations — which is where [`render_pg_enum_drop_type`] is
/// consumed (a generated revision's `downgrade()`, ADR-0020).
pub fn render_pg_enum_create_type(type_name: &str, labels: &[String]) -> String {
    let rendered_labels: Vec<String> = labels
        .iter()
        .map(|l| format!("'{}'", l.replace('\'', "''")))
        .collect();
    format!(
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_type t \
         JOIN pg_namespace n ON n.oid = t.typnamespace \
         WHERE t.typname = '{typname}' AND n.nspname = current_schema()) THEN \
         CREATE TYPE {quoted} AS ENUM ({labels}); \
         END IF; END $$",
        typname = type_name.replace('\'', "''"),
        quoted = quote_ident(type_name),
        labels = rendered_labels.join(", "),
    )
}

/// The label-addition decision (ADR-0011): which model-declared labels a live
/// ferro-owned enum type is missing, in declared order. This is the single
/// decision table for enum label drift — the auto-migrate planner and the
/// Alembic autogenerate comparator both consume it mechanically (AGENTS.md
/// § I-1); neither side re-derives it. Append-only by construction: labels the
/// live type has but the model lacks are not this function's concern.
pub fn missing_enum_labels(declared: &[String], live: &[String]) -> Vec<String> {
    declared
        .iter()
        .filter(|label| !live.contains(label))
        .cloned()
        .collect()
}

/// The warn-never-act half of the label-addition decision (ADR-0011): labels
/// the live type carries that the model no longer declares, in live (enum
/// sort) order. Rows may still hold these labels and older code may still be
/// running against the schema, so callers warn loudly and never remove —
/// removal and rename are reviewed-migration territory.
pub fn extra_enum_labels(declared: &[String], live: &[String]) -> Vec<String> {
    live.iter()
        .filter(|label| !declared.contains(label))
        .cloned()
        .collect()
}

/// The warn-never-act message for one drifted enum type, or `None` when
/// nothing is extra. Single-sourced like [`refused_conversion_warning`]:
/// callers emit it verbatim, never re-derive the wording.
pub fn extra_enum_labels_warning(type_name: &str, extra: &[String]) -> Option<Report> {
    if extra.is_empty() {
        return None;
    }
    let listed: Vec<String> = extra.iter().map(|l| format!("'{l}'")).collect();
    Some(Report::new(
        ReportKind::ExtraEnumLabels {
            labels: extra.to_vec(),
        },
        Subject::enum_type(type_name),
        format!(
            "Enum type '{}' has label(s) {} that the model no longer declares. \
             Label addition is append-only: ferro never removes enum labels \
             (existing rows may still hold them). Remove or rename labels with \
             a reviewed Alembic migration.",
            type_name,
            listed.join(", ")
        ),
    ))
}

/// One `ALTER TYPE ... ADD VALUE IF NOT EXISTS` for a label addition.
/// `IF NOT EXISTS` makes concurrent boots and shared-type replans harmless;
/// executed outside transactions (autocommit) so the statement is legal on
/// every supported Postgres version and the label is committed before any
/// table plan that references it.
pub fn render_pg_enum_add_value(type_name: &str, label: &str) -> String {
    render_pg_enum_add_value_at(type_name, label, None)
}

/// Where an added label goes among a type's labels: Postgres's
/// `ADD VALUE … BEFORE` / `AFTER`. No position appends it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum EnumLabelPosition {
    /// Right before this label.
    Before(String),
    /// Right after this label.
    After(String),
}

/// One `ALTER TYPE … ADD VALUE IF NOT EXISTS`, at `position` when there is
/// one. The one renderer of a label addition: [`render_pg_enum_add_value`]
/// (the reconciliation pass's append) is this without a position.
pub fn render_pg_enum_add_value_at(
    type_name: &str,
    label: &str,
    position: Option<&EnumLabelPosition>,
) -> String {
    let at = match position {
        None => String::new(),
        Some(EnumLabelPosition::Before(anchor)) => format!(" BEFORE {}", quote_label(anchor)),
        Some(EnumLabelPosition::After(anchor)) => format!(" AFTER {}", quote_label(anchor)),
    };
    format!(
        "ALTER TYPE {} ADD VALUE IF NOT EXISTS {}{at}",
        quote_ident(type_name),
        quote_label(label),
    )
}

/// The labels of `declared` a type holding only `present` lacks, in declared
/// order, each with the position that puts it back where `declared` has it
/// once the ones before it are back: after the declared label before it, or,
/// for a first label, before the first declared label present. Appended
/// only when nothing present anchors it. A removed label's down restores the
/// parent's order this way (ADR-0033), where an append would reorder the
/// type's comparisons and `ORDER BY`.
pub fn positioned_missing_enum_labels(
    declared: &[String],
    present: &[String],
) -> Vec<(String, Option<EnumLabelPosition>)> {
    let mut held: Vec<&String> = declared
        .iter()
        .filter(|label| present.contains(label))
        .collect();
    let mut out = Vec::new();
    for (i, label) in declared.iter().enumerate() {
        if held.contains(&label) {
            continue;
        }
        let position = match i.checked_sub(1).map(|prev| &declared[prev]) {
            Some(prev) => Some(EnumLabelPosition::After(prev.clone())),
            None => declared[1..]
                .iter()
                .find(|next| held.contains(next))
                .map(|next| EnumLabelPosition::Before(next.clone())),
        };
        held.push(label);
        out.push((label.clone(), position));
    }
    out
}

/// One enum label as a SQL string literal: single-quoted, every `'` doubled.
/// The one quoter for a label written into a statement, a check body or a
/// header line.
pub fn quote_label(label: &str) -> String {
    format!("'{}'", label.replace('\'', "''"))
}

/// One `ALTER TYPE … RENAME VALUE` for a declared label rename
/// (`__ferro_renamed_labels__`, ADR-0032). Postgres 10+; the rows holding the
/// label follow it, since they store the label's OID, not its text.
pub fn render_pg_enum_rename_value(type_name: &str, old: &str, new: &str) -> String {
    format!(
        "ALTER TYPE {} RENAME VALUE {} TO {}",
        quote_ident(type_name),
        quote_label(old),
        quote_label(new),
    )
}

/// One `ALTER TYPE … RENAME TO` for an enum type whose every column moved to
/// one new type name (ADR-0032: inferred from the columns, no hint).
pub fn render_pg_enum_rename_type(old: &str, new: &str) -> String {
    format!(
        "ALTER TYPE {} RENAME TO {}",
        quote_ident(old),
        quote_ident(new)
    )
}

/// A label rename for one column that stores the label as text in its rows
/// (every enum column on SQLite; a `db_type="text"` one on Postgres): the rows
/// carrying `from` are rewritten to `to`. Plain SQL on every dialect.
pub fn render_label_update(table: &str, column: &str, from: &str, to: &str) -> String {
    let column = quote_ident(column);
    format!(
        "UPDATE {} SET {column} = {} WHERE {column} = {}",
        quote_ident(table),
        quote_label(to),
        quote_label(from),
    )
}

/// Whether any row of `table` still holds `label` in `column`: one existence
/// query, the liveness read for a label rename on a column that keeps its
/// labels as text in its rows (ADR-0032: a hint is live while the old name is
/// held).
pub fn render_label_held_probe(table: &str, column: &str, label: &str) -> String {
    format!(
        "SELECT 1 FROM {} WHERE {} = {} LIMIT 1",
        quote_ident(table),
        quote_ident(column),
        quote_label(label),
    )
}

/// Whether the CHECK `definition` (as the catalog holds it) lists `label`:
/// it carries the label's SQL literal ([`quote_label`]).
pub fn check_lists_label(definition: &str, label: &str) -> bool {
    let literal = quote_label(label);
    definition.match_indices(&literal).any(|(at, _)| {
        // A literal opened by a doubled quote is the tail of a longer one.
        !definition[..at].ends_with('\'') && !definition[at + literal.len()..].starts_with('\'')
    })
}

/// The reconciliation pass's warning for a live label rename on SQLite
/// (`__ferro_renamed_labels__`): rows of `table.column` (or its `db_check`)
/// still hold `old`, which the model now declares as `new`. The pass changes
/// the schema and never rows (ADR-0014), so the relabel is a generated
/// migration's. Emitted verbatim; never re-derived.
pub fn stranded_label_rename_warning(table: &str, column: &str, old: &str, new: &str) -> Report {
    Report::recurring(
        ReportKind::StrandedLabelRename,
        Subject::column(table, column),
        format!(
            "Column '{table}.{column}' still holds the enum label {old_q}, which the model \
             now declares as {new_q} (__ferro_renamed_labels__). SQLite keeps enum labels as \
             text in the rows, and auto-migrate changes the schema, never the rows: they keep \
             {old_q}, which the model no longer reads or writes. Generate the migration that \
             relabels them with `ferro migrate new`.",
            old_q = quote_label(old),
            new_q = quote_label(new),
        ),
    )
}

/// The value a SQLite table rebuild copies into a text-stored enum column
/// whose labels the same step renames: each `(from, to)` pair relabelled, every
/// other value as it stands. The rebuild's copy is where the rows meet the
/// table's new check, so the relabel happens there rather than in an `UPDATE`
/// the old check would refuse.
pub fn render_relabel_copy(column: &str, renames: &[(String, String)]) -> String {
    let column = quote_ident(column);
    let arms: Vec<String> = renames
        .iter()
        .map(|(from, to)| format!("WHEN {} THEN {}", quote_label(from), quote_label(to)))
        .collect();
    format!("CASE {column} {} ELSE {column} END", arms.join(" "))
}

/// How a generated revision brings a native enum type it introduces into
/// being (#439). SQLAlchemy creates a named enum type inline with
/// `create_table` and nowhere else: an `add_column` of the type runs against
/// a type that does not exist and fails with `UndefinedObject`. GLOSSARY.md's
/// *Type creation* names the `Statement` mode only — the statement ferro
/// renders — not the inline creation SQLAlchemy performs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EnumTypeCreation {
    /// At least one column of the type is on a table the revision creates,
    /// so SQLAlchemy's `create_table` issues the `CREATE TYPE`; the revision
    /// renders nothing for it.
    Inline,
    /// Every column of the type is an `add_column` on a surviving table:
    /// nothing creates the type, so the revision must execute
    /// [`render_pg_enum_create_type`] itself, ahead of its table operations.
    Statement,
}

/// A generated revision's relationship to one native enum type (#438, #443,
/// #439; ADR-0020, ADR-0021, ADR-0022). A type the revision touches has
/// exactly one verdict.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EnumTypeProvenance {
    /// Every column declaring the type is one the revision adds: the revision
    /// brings the type into being — inline with one of its `create_table`s,
    /// or by an explicit statement when it only ever `add_column`s it
    /// ([`EnumTypeCreation`]) — and its `downgrade()` must drop it after the
    /// last `DROP TABLE` / `DROP COLUMN`.
    Introduced { creation: EnumTypeCreation },
    /// A column the revision adds declares the type, but so does a column the
    /// downgrade leaves standing or puts back: the type already lives on every
    /// database the revision can run against, so the revision's `create_table`
    /// columns render `create_type=False` and the downgrade leaves it alone.
    Reused,
}

/// The type-provenance decision for a generated revision (ADR-0020, ADR-0021,
/// ADR-0022): for each named enum type the revision touches, whether it
/// introduces the type — and if so, whether a `create_table` creates it inline
/// or the revision must execute the `CREATE TYPE` itself — or reuses it. A
/// type with no added column is absent — the revision does not touch it.
///
/// Example: `category(color categorycolor)` lives; the revision creates
/// `card(color categorycolor, size cardsize)`. Every column of `cardsize` is
/// one the revision adds, so `cardsize` is `Introduced`: the downgrade drops
/// the table and must then drop the type, or the next upgrade fails with
/// "type already exists" (#438). `card.color` is added but `category.color`
/// is not, so `categorycolor` is `Reused`: the revision's `create_table`
/// must not re-issue `CREATE TYPE` for it (#443), and the downgrade keeps it.
/// Had the revision instead added `member.kind memberkind` to the existing
/// `member` table, `memberkind` would be `Introduced` with
/// `EnumTypeCreation::Statement`: no `create_table` creates the type, and an
/// `add_column` alone never does, so the revision executes the `CREATE TYPE`
/// before its table operations (#439).
///
/// A type with any column the downgrade leaves standing (a pre-existing
/// column on a surviving table, including one `include_object` hides from
/// the revision) or puts back (a column the revision drops) is reused, never
/// introduced. The decision is made from the revision alone, never from the
/// live catalog, so the rendered file means the same thing on every database
/// it runs against (ADR-0020).
///
/// `declaring_columns` maps each declared type name to the `(table, column)`
/// pairs that declare it; `added_columns` lists the `(table, column)` pairs
/// the revision adds, and `inline_created_columns` the subset of those on
/// tables the revision creates (SQLAlchemy creates their enum types inline).
/// Keyed by type name so the rendered revision is stable. The Alembic
/// autogenerate comparator consumes this mechanically over FFI (AGENTS.md
/// § I-1 item 17); it never re-derives a verdict.
pub fn enum_type_provenance(
    declaring_columns: &BTreeMap<String, Vec<(String, String)>>,
    added_columns: &[(String, String)],
    inline_created_columns: &[(String, String)],
) -> BTreeMap<String, EnumTypeProvenance> {
    declaring_columns
        .iter()
        .filter_map(|(type_name, columns)| {
            let added = columns.iter().filter(|c| added_columns.contains(c)).count();
            let provenance = if added == 0 {
                return None;
            } else if added == columns.len() {
                let creation = if columns.iter().any(|c| inline_created_columns.contains(c)) {
                    EnumTypeCreation::Inline
                } else {
                    EnumTypeCreation::Statement
                };
                EnumTypeProvenance::Introduced { creation }
            } else {
                EnumTypeProvenance::Reused
            };
            Some((type_name.clone(), provenance))
        })
        .collect()
}

/// One `DROP TYPE` for a native Postgres enum type this revision created.
/// Always-quoted like [`render_pg_enum_create_type`]'s `CREATE TYPE`, so the
/// drop names the same object whatever the case of the type name.
pub fn render_pg_enum_drop_type(type_name: &str) -> String {
    format!("DROP TYPE {}", quote_ident(type_name))
}

/// Single-column index name (`idx_<table>_<col>`), cut to 63 bytes.
pub fn single_index_name(table_lower: &str, col_name: &str) -> String {
    truncate_identifier_bytes(&format!("idx_{table_lower}_{col_name}"), "_idx")
}

/// Foreign-key constraint name (`fk_<table>_<col>_<to_table>`), cut to 63 bytes.
/// Single source for both emitters (AGENTS.md § I-1); the IR compiler sets
/// `SchemaForeignKey.name` with this and both emitters render it.
pub fn fk_name(table_lower: &str, col_name: &str, to_table: &str) -> String {
    truncate_identifier_bytes(&format!("fk_{table_lower}_{col_name}_{to_table}"), "_fk")
}

/// The column-constraint `REFERENCES "<to_table>"("<to_column>") ON DELETE <action>`
/// that SQLite's `ALTER TABLE ... ADD COLUMN` accepts for a foreign-key column
/// (#514; ADR-0034).
///
/// SQLite cannot add a table constraint to an existing table, but its
/// `ADD COLUMN` takes a column-level `REFERENCES` clause as long as the added
/// column's default is `NULL` — so this is how a nullable FK column gets its
/// constraint without a table rebuild. The caller decides that shape; a
/// `NOT NULL` column with a backfill default cannot carry it. A missing
/// `on_delete` resolves to `CASCADE`, as on the create path.
pub fn render_sqlite_add_column_references(fk: &ferro_schema_ir::SchemaForeignKey) -> String {
    format!(
        "REFERENCES {}({}) ON DELETE {}",
        quote_ident(&fk.to_table),
        quote_ident(&fk.to_column),
        fk_action_sql(fk_action_from_str(fk.on_delete.as_deref())),
    )
}

/// Whether a live constraint name follows the ferro FK convention above — the
/// ownership test: reconciliation only ever rebuilds names ferro emits;
/// constraints named any other way belong to the user and are never altered.
pub fn is_ferro_fk_name(name: &str) -> bool {
    name.starts_with("fk_")
}

/// Single-column unique name (`uq_<table>_<col>`), cut to 63 bytes.
pub fn single_unique_index_name(table_lower: &str, col_name: &str) -> String {
    truncate_identifier_bytes(&format!("uq_{table_lower}_{col_name}"), "_uq")
}

/// Composite index name (`idx_<table>_<cols>`), cut to 63 bytes.
pub fn composite_index_name(table_lower: &str, col_names: &[&str]) -> String {
    let joined = col_names.join("_");
    truncate_identifier_bytes(&format!("idx_{table_lower}_{joined}"), "_idx")
}

/// Composite unique name (`uq_<table>_<cols>`), cut to 63 bytes.
pub fn composite_unique_index_name(table_lower: &str, col_names: &[&str]) -> String {
    let joined = col_names.join("_");
    truncate_identifier_bytes(&format!("uq_{table_lower}_{joined}"), "_uq")
}

/// Check constraint name (`ck_<table>_<col>`).
pub fn db_check_constraint_name(table_lower: &str, col_name: &str) -> String {
    table_check_constraint_name(table_lower, col_name)
}

/// Table-check constraint name (`ck_<table>_<suffix>`), cut to 63 bytes.
pub fn table_check_constraint_name(table_lower: &str, suffix: &str) -> String {
    truncate_identifier_bytes(&format!("ck_{table_lower}_{suffix}"), "_ck")
}

/// Render a structured check predicate to its CHECK body SQL fragment, for
/// `dialect` over the table's `columns`.
///
/// Every kind but `compare` renders the same on both dialects. A `compare`
/// renders each operand through [`render_value_expr`], the whole comparison
/// parenthesised, so a check calling a value function reads as a generated
/// column's expression does.
///
/// On SQLite each comparison with a step that can fail ([`value_step_can_fail`]) is
/// `CASE WHEN NOT (<step terms>) THEN abs(-9223372036854775807 - 1) ELSE (<comparison>) END`:
/// one [`sqlite_step_terms`] term per step of its operands. Postgres raises
/// on a step that overflows when it evaluates the comparison; a failed term
/// makes SQLite raise there too (`integer overflow`) instead of judging a
/// real or `inf`, so both report a `DataError`. The guard sits on the
/// comparison, so a conjunct both databases skip (`kind = 2 AND ...` with
/// `kind` 1) computes nothing on either, and since it raises rather than
/// returning false, `NOT` cannot invert it. A `NULL` step passes. A check
/// with such a step under an `OR` is refused when it is declared, as
/// Postgres does not define which side of an `OR` it evaluates. The
/// Postgres body carries no terms.
///
/// # Errors
/// As [`render_value_expr`]: a call of a function the table lacks.
pub fn render_check_expr(
    expr: &ferro_schema_ir::CheckExpr,
    dialect: Dialect,
    columns: &[ferro_schema_ir::SchemaColumn],
) -> Result<String, String> {
    render_check_predicate(expr, dialect, columns)
}

/// Whether a table check computes a step that can fail ([`value_step_can_fail`]): a write to
/// its table can then fail computing the check, on either database.
pub fn table_check_computes(
    check: &ferro_schema_ir::SchemaTableCheck,
    columns: &[ferro_schema_ir::SchemaColumn],
) -> bool {
    check_step_terms(&check.predicate, columns).is_ok_and(|terms| !terms.is_empty())
}

/// The [`sqlite_step_terms`] of every comparison in a check, in order.
fn check_step_terms(
    expr: &ferro_schema_ir::CheckExpr,
    columns: &[ferro_schema_ir::SchemaColumn],
) -> Result<Vec<String>, String> {
    let mut terms = Vec::new();
    let mut stack = vec![expr];
    while let Some(expr) = stack.pop() {
        match expr {
            ferro_schema_ir::CheckExpr::And { left, right }
            | ferro_schema_ir::CheckExpr::Or { left, right } => {
                stack.push(right);
                stack.push(left);
            }
            ferro_schema_ir::CheckExpr::Not { child } => stack.push(child),
            ferro_schema_ir::CheckExpr::Compare { left, right, .. } => {
                terms.extend(sqlite_step_terms(left, columns)?);
                terms.extend(sqlite_step_terms(right, columns)?);
            }
            _ => {}
        }
    }
    Ok(terms)
}

/// The check body, each SQLite comparison with arithmetic guarded.
fn render_check_predicate(
    expr: &ferro_schema_ir::CheckExpr,
    dialect: Dialect,
    columns: &[ferro_schema_ir::SchemaColumn],
) -> Result<String, String> {
    let render = |expr: &ferro_schema_ir::CheckExpr| render_check_predicate(expr, dialect, columns);
    Ok(match expr {
        ferro_schema_ir::CheckExpr::And { left, right } => {
            format!("({}) AND ({})", render(left)?, render(right)?)
        }
        ferro_schema_ir::CheckExpr::Or { left, right } => {
            format!("({}) OR ({})", render(left)?, render(right)?)
        }
        ferro_schema_ir::CheckExpr::Not { child } => format!("NOT ({})", render(child)?),
        ferro_schema_ir::CheckExpr::IsNull { column } => {
            format!("{} IS NULL", quote_ident(column))
        }
        ferro_schema_ir::CheckExpr::IsNotNull { column } => {
            format!("{} IS NOT NULL", quote_ident(column))
        }
        ferro_schema_ir::CheckExpr::Cmp { column, op, other } => {
            // A plain comparison is outside value parity (ADR-0059): it renders
            // as it always has, and each database compares it its own way.
            let rhs = match other {
                ferro_schema_ir::CheckOperand::Column { name } => quote_ident(name),
                ferro_schema_ir::CheckOperand::Literal { token } => token.clone(),
            };
            format!("{} {} {}", quote_ident(column), check_cmp_op_sql(*op), rhs)
        }
        ferro_schema_ir::CheckExpr::Compare { left, op, right } => {
            // The declaration's typing refuses an operand it cannot type;
            // one that reaches the renderer untyped never meets a float.
            let family = |operand: &ValueExpr| {
                type_value_expr(operand, &|name| schema_value_column(columns, name))
                    .ok()
                    .map(|typed| typed.family)
            };
            let (lhs, rhs) = sqlite_double_operands(
                dialect,
                (
                    left,
                    family(left),
                    render_value_expr(left, dialect, columns)?,
                ),
                (
                    right,
                    family(right),
                    render_value_expr(right, dialect, columns)?,
                ),
            );
            let comparison = format!("({lhs} {} {rhs})", check_cmp_op_sql(*op));
            let terms = if dialect == Dialect::Sqlite {
                check_step_terms(expr, columns)?
            } else {
                Vec::new()
            };
            if terms.is_empty() {
                comparison
            } else {
                // abs() of the smallest 64-bit integer is SQLite's own runtime
                // `integer overflow` error: the CHECK raises it where Postgres raises.
                format!(
                    "CASE WHEN NOT ({}) THEN abs(-9223372036854775807 - 1) ELSE {comparison} END",
                    terms.join(" AND ")
                )
            }
        }
        ferro_schema_ir::CheckExpr::In { column, values } => {
            format!("{} IN ({})", quote_ident(column), values.join(", "))
        }
        ferro_schema_ir::CheckExpr::Like { column, pattern } => {
            format!("{} LIKE {}", quote_ident(column), pattern)
        }
    })
}

/// The two operands of a check comparison as rendered, an integer beside
/// a float cast to `real` on SQLite ([`sqlite_computes_as_double`]), so
/// both databases compare it as a double. Postgres already does.
fn sqlite_double_operands(
    dialect: Dialect,
    left: (&ValueExpr, Option<ValueType>, String),
    right: (&ValueExpr, Option<ValueType>, String),
) -> (String, String) {
    let side = |(operand, family, sql): &(&ValueExpr, Option<ValueType>, String),
                other: Option<ValueType>| {
        match (family, other) {
            (Some(family), Some(other))
                if dialect == Dialect::Sqlite
                    && sqlite_computes_as_double(operand, *family, other) =>
            {
                sqlite_double(sql)
            }
            _ => sql.clone(),
        }
    };
    (side(&left, right.1), side(&right, left.1))
}

fn check_cmp_op_sql(op: ferro_schema_ir::CheckCmpOp) -> &'static str {
    match op {
        ferro_schema_ir::CheckCmpOp::Eq => "=",
        ferro_schema_ir::CheckCmpOp::Ne => "<>",
        ferro_schema_ir::CheckCmpOp::Lt => "<",
        ferro_schema_ir::CheckCmpOp::Le => "<=",
        ferro_schema_ir::CheckCmpOp::Gt => ">",
        ferro_schema_ir::CheckCmpOp::Ge => ">=",
    }
}

/// The CHECK body for a table check on `dialect`, over its table's
/// `columns` — byte-identical across emitters (I-1).
///
/// # Errors
/// As [`render_check_expr`], naming the check.
pub fn render_table_check_body(
    check: &ferro_schema_ir::SchemaTableCheck,
    dialect: Dialect,
    columns: &[ferro_schema_ir::SchemaColumn],
) -> Result<String, String> {
    render_check_expr(&check.predicate, dialect, columns)
        .map_err(|message| format!("Cannot render CHECK constraint '{}': {message}", check.name))
}

/// The CHECK body for a `db_check` enum constraint — byte-identical across the
/// CREATE and ALTER emitters (and mirrored, escaping-free, by the Alembic emitter).
/// Quoting is double-quote on both backends; Postgres wraps it in an
/// `ALTER ... ADD CONSTRAINT`, SQLite in a column constraint (see `render_db_check`).
pub fn render_check_body(check: &ferro_schema_ir::SchemaCheck) -> String {
    format!(
        "{} IN ({})",
        quote_ident(&check.column),
        check.values.join(", ")
    )
}

/// How a foreign key or check is added (ADR-0043).
///
/// ```text
/// Plain     ALTER TABLE "post" ADD CONSTRAINT "ck_post_title_set" CHECK ("title" <> '')
/// NotValid  ALTER TABLE "post" ADD CONSTRAINT "ck_post_title_set" CHECK ("title" <> '') NOT VALID
/// ```
///
/// `Plain` is every emitter's statement: the create pass, the reconciliation
/// pass, the Alembic bridge. `NotValid` is the generator's staged constraint
/// on an existing Postgres table: installed without a scan, refusing every new
/// violating write at once, and validated by a later step
/// ([`render_validate_constraint`]). The two differ by the one trailing token.
/// SQLite has no unvalidated constraint; its renderings ignore the mode.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum ConstraintMode {
    /// Added and validated by the one statement.
    #[default]
    Plain,
    /// Added `NOT VALID`; validated later.
    NotValid,
}

impl ConstraintMode {
    /// What the mode appends to an `ADD CONSTRAINT`.
    pub fn suffix(self) -> &'static str {
        match self {
            ConstraintMode::Plain => "",
            ConstraintMode::NotValid => " NOT VALID",
        }
    }
}

/// How an index is built or dropped (ADR-0044).
///
/// ```text
/// Plain       CREATE UNIQUE INDEX IF NOT EXISTS "uq_author_email" ON "author" ("email")
/// Concurrent  CREATE UNIQUE INDEX CONCURRENTLY "uq_author_email" ON "author" ("email")
/// ```
///
/// `Plain` is every emitter's statement, idempotent inside a transaction.
/// `Concurrent` is the generator's index step on an existing Postgres table:
/// built without blocking writers and outside any transaction, and never
/// `IF NOT EXISTS`, which would skip over an invalid leftover of a failed
/// build — the step drops that first ([`render_drop_index_sql`]). The create
/// renderings differ by the one token after `INDEX`. Postgres only.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum IndexMode {
    /// In the caller's transaction, `IF NOT EXISTS` / `IF EXISTS`.
    #[default]
    Plain,
    /// `CONCURRENTLY`, outside a transaction.
    Concurrent,
}

impl IndexMode {
    /// The token a `CREATE [UNIQUE] INDEX` carries before the index name.
    pub fn create_token(self) -> &'static str {
        match self {
            IndexMode::Plain => "IF NOT EXISTS",
            IndexMode::Concurrent => "CONCURRENTLY",
        }
    }
}

/// `DROP INDEX` for one index, by name: index names are schema-scoped on both
/// dialects. Always `IF EXISTS`; [`IndexMode::Concurrent`] adds
/// `CONCURRENTLY`, the first statement of every Postgres index step (it clears
/// an invalid leftover of a failed concurrent build, ADR-0044).
pub fn render_drop_index_sql(name: &str, mode: IndexMode) -> String {
    match mode {
        IndexMode::Plain => format!("DROP INDEX IF EXISTS {}", quote_ident(name)),
        IndexMode::Concurrent => format!("DROP INDEX CONCURRENTLY IF EXISTS {}", quote_ident(name)),
    }
}

/// `ALTER TABLE … DROP CONSTRAINT` for one named constraint of any kind (a
/// foreign key or a check). Postgres only: SQLite drops a table constraint by
/// rebuilding the table.
pub fn render_drop_constraint(table: &str, name: &str) -> String {
    format!(
        "ALTER TABLE {} DROP CONSTRAINT {}",
        quote_ident(table),
        quote_ident(name),
    )
}

/// `ALTER TABLE "old" RENAME TO "new"` — a declared table rename (ADR-0032).
/// Native on both dialects; SQLite (3.26+) rewrites the foreign keys of every
/// table that references it.
pub fn render_rename_table(old: &str, new: &str) -> String {
    format!(
        "ALTER TABLE {} RENAME TO {}",
        quote_ident(old),
        quote_ident(new)
    )
}

/// Whether the create pass writes `col` as a Postgres `serial` /
/// `bigserial` / `smallserial`: an integer primary key flagged
/// autoincrement, which owns a sequence Postgres names after its table and
/// column ([`pg_serial_sequence_name`]).
pub fn is_pg_serial_column(col: &SchemaColumn) -> bool {
    col.primary_key
        && col.autoincrement
        && matches!(
            resolve_column_storage(col, Dialect::Postgres),
            Ok(ResolvedStorage::Scalar(
                CanonicalType::Integer | CanonicalType::BigInt | CanonicalType::SmallInt
            ))
        )
}

/// The name Postgres gives the sequence a `serial` column `table.column`
/// owns when the table is created: `<table>_<column>_seq`, cut as Postgres's
/// `makeObjectName` cuts it to fit 63 bytes (the longer of the two names
/// loses a byte at a time, never splitting a character).
pub fn pg_serial_sequence_name(table: &str, column: &str) -> String {
    const NAME_BYTES: usize = 63;
    const LABEL: &str = "seq";
    let available = NAME_BYTES - (1 + LABEL.len() + 1);
    let (mut t, mut c) = (table.len(), column.len());
    while t + c > available {
        if t > c {
            t -= 1;
        } else {
            c -= 1;
        }
    }
    let clip = |name: &str, mut len: usize| {
        while !name.is_char_boundary(len) {
            len -= 1;
        }
        name[..len].to_string()
    };
    format!("{}_{}_{LABEL}", clip(table, t), clip(column, c))
}

/// After a table or column rename on Postgres, the sequence the `serial`
/// column `table.column` owns takes the name a table created under the new
/// names would give it ([`pg_serial_sequence_name`]): `ALTER TABLE … RENAME`
/// leaves `author_id_seq` behind, so the column's default would read
/// `nextval('author_id_seq')` where a fresh `writer` reads
/// `nextval('writer_id_seq')`.
///
/// The sequence is found through `pg_get_serial_sequence`, the column's own
/// ownership link (a table created outside ferro may have named it anything),
/// inside a guard: a column that owns no sequence, or one already under the
/// name, is left alone, so the statement never fails a migration over a
/// sequence that is not there (`ALTER SEQUENCE` has no `IF EXISTS` for a
/// rename). Another relation already holding the name in the sequence's
/// schema is a refusal naming it and the fix, never Postgres's bare
/// `relation already exists` ([`PG_SERIAL_SEQUENCE_NAME_TAKEN`]). The
/// statement is the same on every emitter; only its run reads the catalog, as
/// the guarded `CREATE TYPE` does.
pub fn render_pg_serial_sequence_rename(table: &str, column: &str) -> String {
    let literal = |text: &str| text.replace('\'', "''");
    let target = pg_serial_sequence_name(table, column);
    format!(
        "DO $$ DECLARE seq regclass := pg_get_serial_sequence('{table}', '{column}')::regclass; \
         holder regclass; kind text; \
         BEGIN IF seq IS NOT NULL AND (SELECT relname FROM pg_class WHERE oid = seq) <> \
         '{target}' THEN \
         SELECT c.oid, CASE c.relkind WHEN 'S' THEN 'sequence' WHEN 'r' THEN 'table' \
         WHEN 'p' THEN 'table' WHEN 'i' THEN 'index' WHEN 'I' THEN 'index' \
         WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized view' ELSE 'relation' END \
         INTO holder, kind FROM pg_class c WHERE c.relname = '{target}' \
         AND c.relnamespace = (SELECT relnamespace FROM pg_class WHERE oid = seq); \
         IF holder IS NOT NULL THEN RAISE EXCEPTION USING ERRCODE = 'duplicate_table', \
         MESSAGE = format('{taken}', seq, '{owner}', '{target}', '{table}', kind, holder, kind); \
         END IF; \
         EXECUTE format('ALTER SEQUENCE %s RENAME TO %I', seq, '{target}'); \
         END IF; END $$",
        table = literal(&quote_ident(table)),
        column = literal(column),
        owner = literal(&format!("{}.{}", quote_ident(table), quote_ident(column))),
        target = literal(&target),
        taken = literal(PG_SERIAL_SEQUENCE_NAME_TAKEN),
    )
}

/// The refusal [`render_pg_serial_sequence_rename`] raises when another
/// relation already holds the sequence's canonical name, as Postgres
/// `format()` fills it: the sequence, the owning column, the name, the
/// table, then the holder's kind, the holder, and its kind again.
///
/// ```text
/// Cannot rename sequence writer_id_seq, owned by "author"."id", to
/// author_id_seq, the name a table created as "author" gives it: table
/// author_id_seq already holds that name. Rename or drop that table, then
/// run the change again.
/// ```
const PG_SERIAL_SEQUENCE_NAME_TAKEN: &str = "Cannot rename sequence %s, owned by %s, to %I, \
     the name a table created as %s gives it: %s %s already holds that name. Rename or drop \
     that %s, then run the change again.";

/// `ALTER TABLE "t" RENAME COLUMN "old" TO "new"` — a declared column rename
/// (ADR-0032). Native on both dialects; SQLite (3.25+) rewrites the indexes
/// and checks that name the column.
pub fn render_rename_column(table: &str, old: &str, new: &str) -> String {
    format!(
        "ALTER TABLE {} RENAME COLUMN {} TO {}",
        quote_ident(table),
        quote_ident(old),
        quote_ident(new)
    )
}

/// `ALTER TABLE "t" ALTER COLUMN "c" SET EXPRESSION AS (<body>)`: a stored
/// generated column's expression changed in place, every row recomputed.
/// Postgres 17 and later; SQLite rebuilds the table instead. `body` is the
/// rendered value expression ([`render_value_expr`]).
pub fn render_set_generated_expression(table: &str, column: &str, body: &str) -> String {
    format!(
        "ALTER TABLE {} ALTER COLUMN {} SET EXPRESSION AS ({body})",
        quote_ident(table),
        quote_ident(column)
    )
}

/// `ALTER TABLE "t" ALTER COLUMN "c" DROP EXPRESSION`: a generated column
/// made plain, its stored values kept. Postgres only; SQLite rebuilds the
/// table instead.
pub fn render_drop_generated_expression(table: &str, column: &str) -> String {
    format!(
        "ALTER TABLE {} ALTER COLUMN {} DROP EXPRESSION",
        quote_ident(table),
        quote_ident(column)
    )
}

/// `ALTER INDEX "old" RENAME TO "new"` — an `idx_` / `uq_` name a rename
/// drags (ADR-0032). Postgres only: SQLite has no index rename, so it drops
/// the index and creates it under the new name.
pub fn render_rename_index(old: &str, new: &str) -> String {
    format!(
        "ALTER INDEX {} RENAME TO {}",
        quote_ident(old),
        quote_ident(new)
    )
}

/// `ALTER TABLE "t" RENAME CONSTRAINT "old" TO "new"` — a `ck_` / `fk_` name
/// a rename drags (ADR-0032). Postgres only: SQLite renames a table
/// constraint by rebuilding the table (ADR-0046).
pub fn render_rename_constraint(table: &str, old: &str, new: &str) -> String {
    format!(
        "ALTER TABLE {} RENAME CONSTRAINT {} TO {}",
        quote_ident(table),
        quote_ident(old),
        quote_ident(new)
    )
}

/// `ALTER POLICY "old" ON "t" RENAME TO "new"` — an `rls_` name a table rename
/// drags (ADR-0032). Postgres only, like every row-security statement
/// (ADR-0014).
pub fn render_rename_policy(table: &str, old: &str, new: &str) -> String {
    format!(
        "ALTER POLICY {} ON {} RENAME TO {}",
        quote_ident(old),
        quote_ident(table),
        quote_ident(new)
    )
}

/// The outcome of emitting one CHECK constraint for one dialect.
///
/// At most one of `statement` / `inline` is set: a standalone statement the
/// caller executes, or a column-constraint fragment the caller appends to the
/// owning column's definition. `warning` is set when the dialect cannot emit
/// the constraint at all; the caller surfaces it verbatim.
#[derive(Debug)]
pub struct CheckEmission {
    /// A standalone statement (`ALTER TABLE ... ADD CONSTRAINT ...` or `DROP
    /// CONSTRAINT`) to execute.
    pub statement: Option<String>,
    /// The named column constraint `CONSTRAINT "ck_..." CHECK (...)` to append to
    /// the owning column's definition in `CREATE TABLE` or `ALTER TABLE ... ADD
    /// COLUMN` (SQLite `db_check` only).
    pub inline: Option<String>,
    /// The skip report when the dialect cannot emit the constraint.
    pub warning: Option<Report>,
}

/// Single source for db_check emission: wrapper + dialect decision + body.
///
/// Postgres emits a post-create `ALTER`. SQLite cannot add a constraint to an
/// existing table, but it accepts a column constraint wherever the column is
/// defined, so SQLite returns the named `inline` fragment
/// `CONSTRAINT "ck_<table>_<col>" CHECK (<body>)` for the caller to append to
/// the column's definition in `CREATE TABLE` or `ALTER TABLE ... ADD COLUMN`
/// (#514; ADR-0034). Both dialects embed the same [`render_check_body`].
///
/// The Postgres emission is idempotent: the `ALTER TABLE ... ADD CONSTRAINT` is
/// guarded by a `DO $$ ... IF NOT EXISTS (pg_constraint) ...` block so a second
/// `connect(auto_migrate=True)` against an already-migrated schema is a no-op
/// rather than a hard `constraint "..." already exists` failure. Postgres has no
/// `ADD CONSTRAINT IF NOT EXISTS`, so the guard checks `pg_constraint` first — it
/// only *adds when absent* (it does not swallow an "already exists" error). The
/// CHECK body from [`render_check_body`] is embedded byte-identically inside the
/// guard, preserving the cross-emitter parity the Alembic mirror depends on.
///
/// `mode` is [`ConstraintMode::NotValid`] only for the generator's staged
/// constraint on an existing Postgres table (ADR-0043): the guarded ADD gains
/// ` NOT VALID` and nothing else changes. SQLite has no unvalidated
/// constraint; the mode changes nothing there.
pub fn render_db_check(
    table: &str,
    check: &ferro_schema_ir::SchemaCheck,
    dialect: Dialect,
    mode: ConstraintMode,
) -> CheckEmission {
    match dialect {
        Dialect::Postgres => CheckEmission {
            statement: Some(format!(
                "DO $$ BEGIN \
                 IF NOT EXISTS (SELECT 1 FROM pg_constraint \
                 WHERE conname = '{conname}' AND conrelid = '\"{table}\"'::regclass) THEN \
                 ALTER TABLE \"{table}\" ADD CONSTRAINT \"{name}\" CHECK ({body}){validity}; \
                 END IF; END $$",
                conname = check.name.replace('\'', "''"),
                table = table,
                name = check.name,
                body = render_check_body(check),
                validity = mode.suffix(),
            )),
            inline: None,
            warning: None,
        },
        Dialect::Sqlite => CheckEmission {
            statement: None,
            inline: Some(format!(
                "CONSTRAINT {} CHECK ({})",
                quote_ident(&check.name),
                render_check_body(check),
            )),
            warning: None,
        },
    }
}

/// The check-addition decision (ADR-0013): which of the target's CHECK
/// constraints (`target_names`, in its order: a declaration's table checks,
/// then its column checks — [`declared_check_names`]) have no constraint of
/// that name on the side the plan starts from, in the target's order.
///
/// This is the single decision table for missing CHECKs: every emitter
/// reads it through the one planner (AGENTS.md § I-1).
///
/// The comparison is by NAME only. A live constraint whose *body* drifted from
/// the declared predicate is a constraint rebuild, not an addition (ADR-0015,
/// #344), and a live name ferro does not own cannot collide with a declared
/// `ck_*` name — so a user-owned CHECK is never added over.
pub fn missing_check_names(target_names: &[String], live_names: &[String]) -> Vec<String> {
    target_names
        .iter()
        .filter(|name| !live_names.contains(name))
        .cloned()
        .collect()
}

/// Every CHECK constraint name the model declares, table checks first.
pub fn declared_check_names(model: &ferro_schema_ir::SchemaModel) -> Vec<String> {
    model
        .table_checks
        .iter()
        .map(|check| check.name.clone())
        .chain(model.checks.iter().map(|check| check.name.clone()))
        .collect()
}

/// Render the ADD for one declared CHECK constraint, or `None` when `name` is
/// not declared on `model`.
///
/// The single source both emitters consume for a missing CHECK
/// (AGENTS.md § I-1). A **table check** is one plain
/// `ALTER TABLE … ADD CONSTRAINT … CHECK (…)`: the caller only asks for it when
/// the name is absent live, so no existence guard is needed. A **column check**
/// reuses [`render_db_check`], the same idempotent DO-block the create path
/// emits. On SQLite both are skipped with a warning that names the constraint
/// (ADR-0014): the column already exists, and attaching a constraint to an
/// existing table or column needs a full table rebuild, which is the
/// Generator (`ferro migrate new`). A column check over a column added
/// in the same pass never reaches here: it rides that `ADD COLUMN` inline.
///
/// `mode` appends ` NOT VALID` to the Postgres ADD ([`ConstraintMode`]); every
/// emitter but the generator's staged constraint passes `Plain`.
///
/// # Errors
/// A table check whose body does not render ([`render_table_check_body`]).
pub fn render_check_addition(
    table: &str,
    model: &ferro_schema_ir::SchemaModel,
    name: &str,
    dialect: Dialect,
    mode: ConstraintMode,
) -> Result<Option<CheckEmission>, String> {
    if let Some(check) = model.table_checks.iter().find(|check| check.name == name) {
        return render_add_table_check(table, model, check, dialect, mode).map(Some);
    }
    let Some(check) = model.checks.iter().find(|check| check.name == name) else {
        return Ok(None);
    };
    Ok(Some(match dialect {
        Dialect::Postgres => render_db_check(table, check, dialect, mode),
        Dialect::Sqlite => CheckEmission {
            statement: None,
            inline: None,
            warning: Some(sqlite_in_place_report(
                InPlaceChange::AddCheck,
                Subject::column(table, &check.column),
                format!(
                    "Check constraint '{}' on column '{}.{}' is declared but missing from the \
                     live table, and SQLite cannot add a constraint to an existing column (it \
                     requires a full table rebuild). The invariant is not database-enforced.",
                    check.name, table, check.column
                ),
            )),
        },
    }))
}

/// `ALTER TABLE … ADD CONSTRAINT <name> <definition>` for a CHECK put back
/// with the body the catalog printed for it (`pg_get_constraintdef`, which
/// is already `CHECK (…)`): the sibling of [`render_check_addition`] for a
/// constraint whose body is the live database's, not a declaration — the
/// reverse of a plan that dropped or rebuilt it (ADR-0041). Postgres only.
pub fn render_check_restore(table: &str, name: &str, definition: &str) -> String {
    format!(
        "ALTER TABLE {} ADD CONSTRAINT {} {}",
        quote_ident(table),
        quote_ident(name),
        definition
    )
}

/// The table-check half of [`render_check_addition`].
fn render_add_table_check(
    table: &str,
    model: &ferro_schema_ir::SchemaModel,
    check: &ferro_schema_ir::SchemaTableCheck,
    dialect: Dialect,
    mode: ConstraintMode,
) -> Result<CheckEmission, String> {
    Ok(match dialect {
        Dialect::Postgres => CheckEmission {
            statement: Some(format!(
                "ALTER TABLE {} ADD CONSTRAINT {} CHECK ({}){}",
                quote_ident(table),
                quote_ident(&check.name),
                render_table_check_body(check, dialect, &model.columns)?,
                mode.suffix(),
            )),
            inline: None,
            warning: None,
        },
        Dialect::Sqlite => CheckEmission {
            statement: None,
            inline: None,
            warning: Some(sqlite_in_place_report(
                InPlaceChange::AddCheck,
                Subject::table(table),
                format!(
                    "Table check '{}' is declared on '{}' but missing from the live table, and \
                     SQLite cannot add a table constraint to an existing table (it requires a \
                     full table rebuild). The invariant is not database-enforced.",
                    check.name, table
                ),
            )),
        },
    })
}

/// Outcome of rendering a CHECK constraint rebuild (ADR-0015).
///
/// Postgres emits two statements — drop the live constraint, then a **bare**
/// `ALTER TABLE … ADD CONSTRAINT … CHECK (…)` so the new body actually
/// replaces the old one. The idempotent `render_db_check` DO-block is the
/// create/add path; using it here would no-op against the still-present name.
/// SQLite cannot alter constraints in place (ADR-0014).
#[derive(Debug)]
pub struct CheckRebuildEmission {
    /// DROP + ADD on Postgres; empty on SQLite.
    pub statements: Vec<String>,
    /// The SQLite skip report (SQLite only).
    pub warning: Option<Report>,
}

/// Canonicalize a CHECK definition so catalog wrapping, identifier quotes,
/// whitespace, and associative grouping are not drift (ADR-0015).
///
/// Both ferro's rendered CHECK body and a live catalog definition
/// (`pg_get_constraintdef`, SQLite's `CHECK (…)` fragment) pass through this
/// one function. A leading `CHECK` keyword is stripped; wrapping parentheses
/// that enclose the whole expression are unwrapped; simple identifiers are
/// compared unquoted. Postgres also paints `::type` casts onto operands
/// (a `varchar` compared to a literal prints as `(name)::text <> ''::text`),
/// spells `LIKE` as `~~`, and may rewrite `IN (…)` as `= ANY (ARRAY[…])` —
/// those are the same predicate (see [`strip_type_casts`]).
///
/// A chain of one associative connective is compared flat (#437): ferro
/// renders `a | b | c` left-nested as `((a) OR (b)) OR (c)`, while Postgres
/// parses that into one n-ary `BoolExpr` and `pg_get_constraintdef` prints
/// `(a) OR (b) OR (c)`. Same predicate, so both normalize to the flat form
/// (see [`flatten_associative_chains`]).
///
/// Postgres prints an unvalidated constraint as `CHECK (…) NOT VALID`. That
/// trailing `NOT VALID` is the catalog's validity annotation, not part of
/// the body, so it is stripped like the leading `CHECK` keyword. Validity is
/// its own field (`pg_constraint.convalidated`) and its own op
/// (`VALIDATE CONSTRAINT`, [`render_validate_constraint`]); ADR-0043.
pub fn normalize_check_definition(definition: &str) -> String {
    let tokens = flatten_associative_chains(unwrap_outer_parens(strip_pg_in_any(
        fold_pg_like_operator(strip_type_casts(strip_trailing_not_valid(
            strip_leading_check(tokenize_check_sql(definition)),
        ))),
    )));
    render_check_tokens(&tokens)
}

/// Render the one `VALIDATE CONSTRAINT` statement for a foreign key or check
/// that exists live `NOT VALID` (ADR-0043).
///
/// The single renderer for that statement (AGENTS.md § I-1): the
/// reconciliation pass executes it through `ferro-migrate`'s
/// `ValidateConstraint` op, and the generator's validate step and the
/// Alembic bridge render it through this same function. `VALIDATE` flips
/// only the constraint's validity flag — the name and body stay as they are.
/// Postgres-only: SQLite has no unvalidated constraints.
pub fn render_validate_constraint(table: &str, name: &str) -> String {
    format!(
        "ALTER TABLE {} VALIDATE CONSTRAINT {}",
        quote_ident(table),
        quote_ident(name),
    )
}

/// The target's CHECK names whose counterpart on the side the plan starts
/// from exists and whose normalized body differs, in the target's order.
/// `target` is `(name, body)` pairs: a declaration's canonical renderings
/// ([`declared_check_bodies`]), or a live database's catalog text when the
/// plan leads to one. One normalizer compares them
/// ([`normalize_check_definition`], ADR-0015). This decides check drift on
/// SQLite, which stores the body as written; on Postgres the planner
/// compares the bodies as Postgres printed them (ADR-0060).
///
/// Absent-live names are an add (`missing_check_names`, #343), not a rebuild.
/// Live names the target does not hold are leftover handling (#345).
pub fn drifted_check_names(target: &[(String, String)], live: &[(String, String)]) -> Vec<String> {
    target
        .iter()
        .filter(|(name, body)| {
            live.iter()
                .find(|(live_name, _)| live_name == name)
                .is_some_and(|(_, live_def)| {
                    normalize_check_definition(body) != normalize_check_definition(live_def)
                })
        })
        .map(|(name, _)| name.clone())
        .collect()
}

/// Every CHECK the model declares as `(name, canonical body)` on `dialect`,
/// table checks first: the bodies [`render_check_addition`] writes.
///
/// # Errors
/// The first table check whose body does not render.
pub fn declared_check_bodies(
    model: &ferro_schema_ir::SchemaModel,
    dialect: Dialect,
) -> Result<Vec<(String, String)>, String> {
    model
        .table_checks
        .iter()
        .map(|check| {
            render_table_check_body(check, dialect, &model.columns)
                .map(|body| (check.name.clone(), body))
        })
        .chain(
            model
                .checks
                .iter()
                .map(|check| Ok((check.name.clone(), render_check_body(check)))),
        )
        .collect()
}

/// Render the DROP+ADD (Postgres) or warn-skip (SQLite) for one declared
/// CHECK whose live body drifted. `None` when `name` is not on `model`.
///
/// `mode` stages the ADD half ([`ConstraintMode`]; ADR-0043 stages the `ADD`
/// half of a rebuild on an existing Postgres table like any other add).
///
/// # Errors
/// A table check whose body does not render ([`render_table_check_body`]).
pub fn render_check_rebuild(
    table: &str,
    model: &ferro_schema_ir::SchemaModel,
    name: &str,
    dialect: Dialect,
    mode: ConstraintMode,
) -> Result<Option<CheckRebuildEmission>, String> {
    let Some(body) = declared_check_body(model, name, dialect)? else {
        return Ok(None);
    };
    Ok(Some(match dialect {
        Dialect::Postgres => CheckRebuildEmission {
            statements: vec![
                render_drop_constraint(table, name),
                format!(
                    "ALTER TABLE {} ADD CONSTRAINT {} CHECK ({}){}",
                    quote_ident(table),
                    quote_ident(name),
                    body,
                    mode.suffix(),
                ),
            ],
            warning: None,
        },
        Dialect::Sqlite => CheckRebuildEmission {
            statements: Vec::new(),
            warning: Some(sqlite_in_place_report(
                InPlaceChange::RebuildCheck,
                Subject::table(table),
                format!(
                    "CHECK constraint '{name}' on table '{table}' has a declared body that \
                     differs from the live constraint, and SQLite cannot alter constraints in \
                     place (it requires a full table rebuild). The live body remains."
                ),
            )),
        },
    }))
}

/// The canonical body on `dialect` of the check `name` that `model`
/// declares, a table check or a column check; `None` when it declares none
/// of that name.
///
/// # Errors
/// A table check whose body does not render ([`render_table_check_body`]).
pub fn declared_check_body(
    model: &ferro_schema_ir::SchemaModel,
    name: &str,
    dialect: Dialect,
) -> Result<Option<String>, String> {
    if let Some(check) = model.table_checks.iter().find(|check| check.name == name) {
        return render_table_check_body(check, dialect, &model.columns).map(Some);
    }
    Ok(model
        .checks
        .iter()
        .find(|check| check.name == name)
        .map(render_check_body))
}

/// Live ferro-owned CHECK names the model no longer declares, in live order
/// (ADR-0013, #345).
///
/// Set-difference only: callers pass *already-filtered* ferro-owned names
/// (`LiveCheck.ferro_owned`, Alembic `ck_*`). This function does not inspect
/// the prefix — a user-owned name that leaked into `live_ferro_owned_names`
/// would be reported as extra. Missing names are an add
/// (`missing_check_names`, #343); same-name body drift is a rebuild
/// (`drifted_check_names`, #344).
pub fn extra_check_names(
    declared_names: &[String],
    live_ferro_owned_names: &[String],
) -> Vec<String> {
    live_ferro_owned_names
        .iter()
        .filter(|name| !declared_names.contains(name))
        .cloned()
        .collect()
}

/// The leftover-CHECK warning for one table, or `None` when nothing is extra.
/// Single-sourced like [`extra_enum_labels_warning`]: callers emit it verbatim,
/// never re-derive the wording. Names every leftover and points at
/// `migrate_destructive` / a reviewed migration (`ferro migrate new`).
pub fn extra_check_names_warning(table: &str, extra: &[String]) -> Option<Report> {
    if extra.is_empty() {
        return None;
    }
    let listed: Vec<String> = extra.iter().map(|name| format!("'{name}'")).collect();
    Some(Report::new(
        ReportKind::LeftoverChecks {
            names: extra.to_vec(),
        },
        Subject::table(table),
        format!(
            "Table '{table}' has CHECK constraint(s) {} that the model no longer \
             declares. Leftover CHECKs keep rejecting rows the model now allows. \
             They stay in place unless you pass migrate_destructive=True (Postgres) \
             or drop them with a reviewed migration (`ferro migrate new`).",
            listed.join(", "),
        ),
    ))
}

/// Render the DROP for one leftover CHECK constraint (ADR-0013, ADR-0014).
///
/// Postgres: one `ALTER TABLE … DROP CONSTRAINT`. SQLite: no statement, a
/// warning that names the constraint and points at migrations
/// (`ferro migrate new`) — SQLite cannot drop a table constraint without a
/// full table rebuild.
pub fn render_check_drop(table: &str, name: &str, dialect: Dialect) -> CheckEmission {
    match dialect {
        Dialect::Postgres => CheckEmission {
            statement: Some(render_drop_constraint(table, name)),
            inline: None,
            warning: None,
        },
        Dialect::Sqlite => CheckEmission {
            statement: None,
            inline: None,
            warning: Some(sqlite_in_place_report(
                InPlaceChange::DropCheck,
                Subject::table(table),
                format!(
                    "CHECK constraint '{name}' on table '{table}' is no longer declared, \
                     and SQLite cannot drop a table constraint in place (it requires a \
                     full table rebuild). The live constraint remains."
                ),
            )),
        },
    }
}

// ---------------------------------------------------------------------------
// Row security (PRD #406, #409): the single decision seam for `__ferro_rls__`.
// Every emitter — the runtime create pass and the reconciliation pass today,
// the Alembic autogenerate operation (#414) tomorrow — renders policies
// through these functions and never re-derives a name, a cast, or a statement
// (AGENTS.md § I-1).
// ---------------------------------------------------------------------------

/// Postgres's identifier limit. `NAMEDATALEN - 1` — and it counts BYTES, not
/// characters: the server truncates on the raw byte length.
const NAMEDATALEN_BYTES: usize = 63;

/// Truncate an identifier to Postgres's byte limit, keeping `suffix` on the end
/// and never splitting a UTF-8 character.
///
/// Byte-accurate on purpose: a name of 63 multi-byte characters is well over
/// the server's limit, so a character-counted guard would hand Postgres a
/// long name it cuts itself, and the live name would never match the declared
/// one. Every `idx_`/`uq_`/`fk_`/`ck_`/`rls_` builder cuts here. For an ASCII
/// name a byte is a character, so its cut is the one the old character-counted
/// guard made and no ASCII artifact is renamed (I-1). Two names can still agree
/// once cut; the IR compiler refuses that rather than make them unique.
fn truncate_identifier_bytes(raw: &str, suffix: &str) -> String {
    if raw.len() <= NAMEDATALEN_BYTES {
        return raw.to_string();
    }
    let mut end = NAMEDATALEN_BYTES - suffix.len();
    while end > 0 && !raw.is_char_boundary(end) {
        end -= 1;
    }
    format!("{}{}", &raw[..end], suffix)
}

/// Row policy name (`rls_<table>_<name>`) with the 63-BYTE guard Postgres
/// itself applies. `rls_` is the ferro-owned prefix for policies, the way `ck_`
/// is for checks and `fk_` is for foreign keys.
///
/// Truncation makes distinct declarations collide, so the IR compiler dedups on
/// the name this returns — never on the un-truncated suffix.
pub fn row_policy_name(table_lower: &str, name: &str) -> String {
    truncate_identifier_bytes(&format!("rls_{table_lower}_{name}"), "_rls")
}

/// The short name `row_policy_name(table_lower, name)` was built from, read
/// back off `name` by the same function (`None` when `name` is not one of
/// `table_lower`'s). A truncated name yields its truncated tail.
pub fn row_policy_short_name<'a>(table_lower: &str, name: &'a str) -> Option<&'a str> {
    name.strip_prefix(row_policy_name(table_lower, "").as_str())
}

/// The suffix `table_check_constraint_name(table_lower, suffix)` was built
/// from, read back off `name` by the same function (`None` when `name` is not
/// one of `table_lower`'s). A truncated name yields its truncated tail.
pub fn table_check_suffix<'a>(table_lower: &str, name: &'a str) -> Option<&'a str> {
    name.strip_prefix(table_check_constraint_name(table_lower, "").as_str())
}

/// Whether a live policy name follows the ferro row-policy convention — the
/// ownership test reconciliation uses; policies named any other way belong to
/// the user and are never altered or dropped.
pub fn is_ferro_row_policy_name(name: &str) -> bool {
    name.starts_with("rls_")
}

/// The cast token the column/setting shorthand appends to
/// `NULLIF(current_setting(...), '')`, or `None` when the column already stores
/// text and no cast is needed.
///
/// The storage decision itself stays in [`resolve_column_storage`] (I-1); this
/// function only maps its Postgres result onto the shorthand allowlist —
/// `uuid`, `text`/`varchar`, and the integer families. Every other storage
/// (native enums, timestamps, numerics, json, …) is an `Err`: those comparisons
/// need an author's judgement about coercion, which is the raw `using=` form.
pub fn row_policy_shorthand_cast(
    col: &ferro_schema_ir::SchemaColumn,
) -> Result<Option<String>, String> {
    let storage = resolve_column_storage(col, Dialect::Postgres)?;
    let canonical = match storage {
        ResolvedStorage::Scalar(canonical) => canonical,
        ResolvedStorage::PgEnum { type_name, .. } => {
            return Err(format!(
                "column '{}' stores the native enum type '{}', which the RowPolicy \
                 column/setting shorthand does not support",
                col.name, type_name
            ));
        }
    };
    match canonical {
        CanonicalType::Uuid => Ok(Some("uuid".to_string())),
        CanonicalType::Text | CanonicalType::Varchar(_) => Ok(None),
        CanonicalType::SmallInt => Ok(Some("smallint".to_string())),
        CanonicalType::Integer => Ok(Some("integer".to_string())),
        CanonicalType::BigInt => Ok(Some("bigint".to_string())),
        other => Err(format!(
            "column '{}' stores '{}', which the RowPolicy column/setting shorthand \
             does not support",
            col.name,
            canonical_to_db_type_token(other, Dialect::Postgres)
        )),
    }
}

/// The shorthand's rendered comparison:
/// `"<col>" = NULLIF(current_setting('<key>', true), '')::<cast>`.
///
/// `NULLIF` is load-bearing. `current_setting(key, true)` returns NULL for a
/// setting that was never set, but a setting that was set and then `RESET`
/// reads back as the empty string — and `''::uuid` is an error, not a NULL. So
/// without the `NULLIF` a fail-closed policy would turn into a hard error on
/// every query for the whole recycled-connection case. With it, both shapes
/// evaluate to `col = NULL` → NULL → no rows.
pub fn render_row_policy_setting_expr(column: &str, setting: &str, cast: Option<&str>) -> String {
    let cast_suffix = match cast {
        Some(token) => format!("::{token}"),
        None => String::new(),
    };
    format!(
        "{} = NULLIF(current_setting('{}', true), ''){}",
        quote_ident(column),
        setting.replace('\'', "''"),
        cast_suffix,
    )
}

/// Every command a row policy may be scoped to. Adding a command here is the
/// one edit that teaches both emitters and the Python declaration surface about
/// it — the declaration reads this list over FFI rather than keeping its own.
pub const ROW_POLICY_COMMANDS: [ferro_schema_ir::RowPolicyCommand; 5] = [
    ferro_schema_ir::RowPolicyCommand::All,
    ferro_schema_ir::RowPolicyCommand::Select,
    ferro_schema_ir::RowPolicyCommand::Insert,
    ferro_schema_ir::RowPolicyCommand::Update,
    ferro_schema_ir::RowPolicyCommand::Delete,
];

/// The command's wire token — what `RowPolicy(command=...)` accepts and what
/// `SchemaRowPolicy.command` serializes to. Pinned against serde by a unit test
/// so it cannot drift from the IR.
pub fn row_policy_command_token(command: ferro_schema_ir::RowPolicyCommand) -> &'static str {
    match command {
        ferro_schema_ir::RowPolicyCommand::All => "all",
        ferro_schema_ir::RowPolicyCommand::Select => "select",
        ferro_schema_ir::RowPolicyCommand::Insert => "insert",
        ferro_schema_ir::RowPolicyCommand::Update => "update",
        ferro_schema_ir::RowPolicyCommand::Delete => "delete",
    }
}

fn row_policy_command_sql(command: ferro_schema_ir::RowPolicyCommand) -> &'static str {
    match command {
        ferro_schema_ir::RowPolicyCommand::All => "ALL",
        ferro_schema_ir::RowPolicyCommand::Select => "SELECT",
        ferro_schema_ir::RowPolicyCommand::Insert => "INSERT",
        ferro_schema_ir::RowPolicyCommand::Update => "UPDATE",
        ferro_schema_ir::RowPolicyCommand::Delete => "DELETE",
    }
}

/// Whether Postgres accepts a `USING` clause for this command.
/// `FOR INSERT` policies are write-only: they take `WITH CHECK` alone.
pub fn row_policy_command_takes_using(command: ferro_schema_ir::RowPolicyCommand) -> bool {
    !matches!(command, ferro_schema_ir::RowPolicyCommand::Insert)
}

/// Whether Postgres accepts a `WITH CHECK` clause for this command.
/// `FOR SELECT` and `FOR DELETE` policies only read rows; they take `USING` alone.
pub fn row_policy_command_takes_with_check(command: ferro_schema_ir::RowPolicyCommand) -> bool {
    matches!(
        command,
        ferro_schema_ir::RowPolicyCommand::All
            | ferro_schema_ir::RowPolicyCommand::Insert
            | ferro_schema_ir::RowPolicyCommand::Update
    )
}

/// The `(USING, WITH CHECK)` expressions one policy renders, already filtered
/// to the clauses its command accepts.
///
/// The shorthand renders the SAME comparison into both clauses — reads and
/// writes are scoped by one declaration — so a `FOR ALL` shorthand policy both
/// hides other tenants' rows and rejects a write that would create one.
pub fn row_policy_clauses(
    model: &ferro_schema_ir::SchemaModel,
    policy: &ferro_schema_ir::SchemaRowPolicy,
) -> Result<(Option<String>, Option<String>), String> {
    let (using, with_check) = match &policy.expr {
        ferro_schema_ir::RowPolicyExpr::Setting { column, setting } => {
            let col = model
                .columns
                .iter()
                .find(|candidate| &candidate.name == column)
                .ok_or_else(|| {
                    format!(
                        "row policy '{}' references column '{}', which table '{}' does not have",
                        policy.name, column, model.table_name
                    )
                })?;
            let cast = row_policy_shorthand_cast(col)?;
            let rendered = render_row_policy_setting_expr(column, setting, cast.as_deref());
            (Some(rendered.clone()), Some(rendered))
        }
        ferro_schema_ir::RowPolicyExpr::Raw { using, with_check } => {
            (using.clone(), with_check.clone())
        }
    };
    Ok((
        using.filter(|_| row_policy_command_takes_using(policy.command)),
        with_check.filter(|_| row_policy_command_takes_with_check(policy.command)),
    ))
}

/// The full `CREATE POLICY` statement for one declared policy.
///
/// Shape: `CREATE POLICY "<name>" ON "<table>" [AS RESTRICTIVE] FOR <COMMAND>
/// [USING (...)] [WITH CHECK (...)]`. `AS PERMISSIVE` is Postgres's default and
/// stays implicit, so a permissive policy's catalog definition round-trips
/// without a phantom diff.
pub fn render_create_row_policy(
    model: &ferro_schema_ir::SchemaModel,
    policy: &ferro_schema_ir::SchemaRowPolicy,
) -> Result<String, String> {
    let (using, with_check) = row_policy_clauses(model, policy)?;
    let mut statement = format!(
        "CREATE POLICY {} ON {}",
        quote_ident(&policy.name),
        quote_ident(&model.table_name),
    );
    if policy.restrictive {
        statement.push_str(" AS RESTRICTIVE");
    }
    statement.push_str(&format!(" FOR {}", row_policy_command_sql(policy.command)));
    if let Some(expr) = using {
        statement.push_str(&format!(" USING ({expr})"));
    }
    if let Some(expr) = with_check {
        statement.push_str(&format!(" WITH CHECK ({expr})"));
    }
    Ok(statement)
}

/// `ALTER TABLE "<table>" ENABLE ROW LEVEL SECURITY`.
pub fn render_enable_row_security(table: &str) -> String {
    format!(
        "ALTER TABLE {} ENABLE ROW LEVEL SECURITY",
        quote_ident(table)
    )
}

/// `ALTER TABLE "<table>" FORCE ROW LEVEL SECURITY`.
pub fn render_force_row_security(table: &str) -> String {
    format!(
        "ALTER TABLE {} FORCE ROW LEVEL SECURITY",
        quote_ident(table)
    )
}

/// `ALTER TABLE "<table>" DISABLE ROW LEVEL SECURITY`. Teardown only — the
/// reconciliation pass never emits this outside `migrate_destructive` (#413).
pub fn render_disable_row_security(table: &str) -> String {
    format!(
        "ALTER TABLE {} DISABLE ROW LEVEL SECURITY",
        quote_ident(table)
    )
}

/// `ALTER TABLE "<table>" NO FORCE ROW LEVEL SECURITY`. Teardown only.
pub fn render_no_force_row_security(table: &str) -> String {
    format!(
        "ALTER TABLE {} NO FORCE ROW LEVEL SECURITY",
        quote_ident(table)
    )
}

/// The row-security DDL for one freshly created table, or the SQLite skip.
#[derive(Debug, Default)]
pub struct RowSecurityEmission {
    /// ENABLE, FORCE (when declared), then one CREATE POLICY per policy.
    pub statements: Vec<String>,
    /// The SQLite skip report — one per table, never one per policy.
    pub warning: Option<Report>,
}

/// Every row-security statement a newly created table needs, in execution
/// order: `ENABLE ROW LEVEL SECURITY`, `FORCE ROW LEVEL SECURITY` when the
/// declaration asks for it, then one `CREATE POLICY` per declared policy in
/// declaration order.
///
/// Postgres-only (the glossary's "Postgres-only schema object" posture,
/// ADR-0014): on SQLite the model still registers and its table is still
/// created; the row-security DDL is skipped with one loud warning naming the
/// table, because SQLite has no row-level security to skip *to*.
pub fn row_security_statements(
    model: &ferro_schema_ir::SchemaModel,
    dialect: Dialect,
) -> Result<RowSecurityEmission, String> {
    let Some(declaration) = model.row_security.as_ref() else {
        return Ok(RowSecurityEmission::default());
    };
    if dialect == Dialect::Sqlite {
        return Ok(RowSecurityEmission {
            statements: Vec::new(),
            warning: Some(sqlite_row_security_warning(&model.table_name)),
        });
    }
    let mut statements = vec![render_enable_row_security(&model.table_name)];
    if declaration.force {
        statements.push(render_force_row_security(&model.table_name));
    }
    for policy in &declaration.policies {
        statements.push(render_create_row_policy(model, policy)?);
    }
    Ok(RowSecurityEmission {
        statements,
        warning: None,
    })
}

/// The SQLite skip report — one per table, single-sourced so the create path
/// and the existing-table path say the same thing.
fn sqlite_row_security_warning(table: &str) -> Report {
    Report::new(
        ReportKind::RowSecuritySkipped,
        Subject::table(table),
        format!(
            "Table '{table}' declares __ferro_rls__, but row-level security is a \
             PostgreSQL-only feature: the table is created without its policies and \
             rows are NOT filtered on SQLite. Run against PostgreSQL for enforcement."
        ),
    )
}

/// The warning for a model that declares row security whose table ALREADY
/// exists, or `None` when there is nothing to say.
///
/// The create pass owns only missing tables (ADR-0010), so a declaration added
/// to a live table emits no DDL — and silence there is the one failure mode
/// this feature must never have. The author believes their rows are fenced; the
/// database has no policy.
///
/// `migrate_updates` closes that gap ([`plan_row_security_reconcile`]), so the
/// caller emits this ONLY on a connect that does not reconcile — plain
/// `auto_migrate=True`, a bare `create_tables()`, or SQLite, where there is no
/// row-level security to reconcile to (ADR-0014). On those paths it fires on
/// every connect so the gap is impossible to miss.
///
/// Single-sourced like [`extra_check_names_warning`]: callers emit it verbatim.
pub fn row_security_existing_table_warning(
    model: &ferro_schema_ir::SchemaModel,
    dialect: Dialect,
) -> Option<Report> {
    model.row_security.as_ref()?;
    let report = match dialect {
        Dialect::Sqlite => sqlite_row_security_warning(&model.table_name),
        Dialect::Postgres => Report::new(
            ReportKind::RowSecuritySkipped,
            Subject::table(&model.table_name),
            format!(
                "Table '{}' declares __ferro_rls__, but the table already exists and the \
                 create pass never alters an existing table. Its row-security \
                 flags and policies were NOT applied — rows are NOT filtered. Connect with \
                 migrate_updates=True to reconcile them, or apply them with a reviewed \
                 migration.",
                model.table_name
            ),
        ),
    };
    Some(Report {
        recurs: true,
        ..report
    })
}

// ---------------------------------------------------------------------------
// Row-security reconciliation (PRD #406, #413): bringing a LIVE table to its
// declared row security. Everything the reconciliation pass and the Alembic
// autogenerate operation decide about a live table lives here (AGENTS.md I-1).
// ---------------------------------------------------------------------------

/// One live policy as `pg_policy` reports it.
///
/// `using` / `with_check` are the catalog's own rendering
/// (`pg_get_expr(polqual, polrelid)`), not ferro's — Postgres re-spells what it
/// was given, and [`normalize_row_policy_expr`] is what makes the two
/// comparable. `ferro_owned` is [`is_ferro_row_policy_name`] applied to `name`:
/// a policy ferro does not own is never altered or dropped, only reported.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Deserialize)]
pub struct LiveRowPolicy {
    /// Live policy name (`pg_policy.polname`).
    pub name: String,
    /// Command token in ferro's vocabulary: `all`, `select`, `insert`,
    /// `update`, `delete` (from `pg_policy.polcmd` via
    /// [`row_policy_command_from_catalog_code`]).
    pub command: String,
    /// `true` when the policy is `AS RESTRICTIVE` (`polpermissive` is false).
    #[serde(default)]
    pub restrictive: bool,
    /// `pg_get_expr(polqual, polrelid)`, absent for a write-only policy.
    #[serde(default)]
    pub using: Option<String>,
    /// `pg_get_expr(polwithcheck, polrelid)`, absent for a read-only policy.
    #[serde(default)]
    pub with_check: Option<String>,
    /// The roles the policy applies to (`pg_policy.polroles`), resolved to
    /// names, with the catalog's `{0}` marker reported as `public`.
    ///
    /// Ferro's `CREATE POLICY` never writes a `TO` clause, so every policy it
    /// owns is `TO PUBLIC`. An empty vector means "no role information" and is
    /// read the same way — see [`is_default_row_policy_roles`].
    #[serde(default)]
    pub roles: Vec<String>,
    /// Whether the name follows ferro's `rls_` convention.
    #[serde(default)]
    pub ferro_owned: bool,
}

/// Whether a live policy still applies to everyone, the way ferro wrote it.
///
/// `CREATE POLICY` with no `TO` clause stores `polroles = {0}` — PUBLIC. An
/// `ALTER POLICY … TO admin_role` narrows that, and the narrowing is invisible
/// in the policy's expression: a RESTRICTIVE tenant fence that now applies only
/// to `admin_role` stops restricting the application role entirely, and the
/// table fails **open**. So the role list is compared like any other piece of
/// policy metadata (#413 gate).
///
/// An empty list means the caller had no role information (an older test
/// fixture, a hand-built plan input) and is read as the default rather than as
/// drift — ferro never invents drift from an absent fact.
pub fn is_default_row_policy_roles(roles: &[String]) -> bool {
    roles.is_empty() || (roles.len() == 1 && roles[0] == "public")
}

/// A live table's whole row-security state: the two `pg_class` flags plus its
/// policies, ferro-owned and foreign alike.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Deserialize)]
pub struct LiveRowSecurity {
    /// `pg_class.relrowsecurity`.
    #[serde(default)]
    pub enabled: bool,
    /// `pg_class.relforcerowsecurity`.
    #[serde(default)]
    pub forced: bool,
    /// Every policy on the table, in catalog order.
    #[serde(default)]
    pub policies: Vec<LiveRowPolicy>,
}

/// Map `pg_policy.polcmd` to ferro's command vocabulary. The one place the
/// catalog's single-letter codes are decoded.
pub fn row_policy_command_from_catalog_code(code: &str) -> Option<&'static str> {
    match code {
        "*" => Some("all"),
        "r" => Some("select"),
        "a" => Some("insert"),
        "w" => Some("update"),
        "d" => Some("delete"),
        _ => None,
    }
}

/// Reduce a row-policy expression to a canonical form, so Postgres's own
/// re-spelling of a body is never mistaken for drift.
///
/// Ferro writes
/// `"ledger_id" = NULLIF(current_setting('pinch.ledger_id', true), '')::uuid`;
/// the catalog hands back
/// `(ledger_id = (NULLIF(current_setting('pinch.ledger_id'::text, true), ''::text))::uuid)`.
/// Both reduce to the same string here, so an unchanged declaration plans
/// nothing (ADR-0015's pattern: canonical render vs catalog, both through one
/// normalizer).
///
/// What it equates: wrapping parentheses and those a *modeled* operator's
/// precedence makes redundant, identifier quoting and case, the `::text` the
/// server paints onto a string literal or a column reference,
/// `CAST(x AS t)` versus `x::t`, `!=` versus `<>`, `IN (…)` versus
/// `= ANY (ARRAY[…])`, the output alias the deparser gives every select-list
/// item, the relation qualifier it gives column references, and all
/// whitespace.
///
/// What it does **not** equate, stated because ferro acts on the answer:
///
/// * A rewrite that changes the expression's structure. `BETWEEN a AND b` is
///   stored as `(x >= a) AND (x <= b)` and reads as a difference.
/// * Parentheses around an operator ferro does not model (`&`, `|`, `<<`,
///   `@@`, `~~`, …). It cannot say how those group, so it keeps their
///   parentheses on both sides rather than guess — `perm & (1 | 4)` never
///   equals `perm & 1 | 4`.
/// * An expression carrying SQL this module cannot lex safely — an `E'…'`
///   escape, `$$…$$` dollar quoting, or a comment — is not canonicalized at
///   all and is compared verbatim.
///
/// Every one of those errs toward reporting a difference that may not be one,
/// which for a raw body is a warning and never DDL: ferro does not rebuild a
/// raw policy on a textual difference (see [`row_policy_drift`]).
///
/// Two limits go the other way and are equally deliberate. Select-list aliases
/// and relation qualifiers are dropped **everywhere**, not only inside
/// sub-selects, so renaming an alias or swapping `a.id` for `b.id` does not
/// read as drift. And an author's explicit `col::text` on a bare column
/// reference is indistinguishable from the server's own painting of the same
/// cast, so removing one does not read as drift either.
pub fn normalize_row_policy_expr(expr: &str) -> String {
    policy_expr::canonicalize(expr)
}

fn normalize_optional_expr(expr: Option<&str>) -> Option<String> {
    expr.map(normalize_row_policy_expr)
}

/// Whether a declaration's rendered clauses and a live policy's stored ones are
/// the same predicate. The one body comparison in the family: the drift
/// decision and the "this rebuild replaced your raw body" report must agree
/// about what "matches" means.
fn row_policy_bodies_match(
    using: &Option<String>,
    with_check: &Option<String>,
    live: &LiveRowPolicy,
) -> bool {
    normalize_optional_expr(using.as_deref()) == normalize_optional_expr(live.using.as_deref())
        && normalize_optional_expr(with_check.as_deref())
            == normalize_optional_expr(live.with_check.as_deref())
}

/// What reconciliation should do about one declared policy that exists live.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RowPolicyDrift {
    /// The live policy already matches the declaration.
    None,
    /// Something ferro decides exactly differs — the command, permissive
    /// versus restrictive, which clauses exist, or the body of a policy ferro
    /// itself renders (the column/setting shorthand). Rebuild it.
    Rebuild,
    /// A **raw** policy's body differs textually from the declaration. Ferro
    /// cannot tell an edited expression from the server's own re-spelling of
    /// an unedited one, so it changes nothing and says so.
    Unverifiable,
}

/// Compare one declared policy against its live counterpart.
///
/// The rule in one line: **ferro rebuilds the bodies it writes and reports the
/// bodies you write.** The shorthand is ferro's own rendering, and the exact
/// text Postgres stores for it is pinned by tests, so a difference there is
/// real drift. A raw `using=`/`with_check=` is author SQL that the server
/// re-spells; rebuilding on a textual difference would mean re-issuing
/// `DROP POLICY` + `CREATE POLICY` on every connect forever for a policy
/// nobody changed (ADR-0015 rejected that shape for checks, and taking an
/// exclusive lock every boot is worse than the difference). So a raw body that
/// no longer matches is reported with both texts and left alone.
///
/// `command`, `restrictive`, and which clauses exist are decided exactly for
/// both forms — those are ferro's own metadata, not the server's rendering.
pub fn row_policy_drift(
    model: &ferro_schema_ir::SchemaModel,
    policy: &ferro_schema_ir::SchemaRowPolicy,
    live: &LiveRowPolicy,
) -> Result<RowPolicyDrift, String> {
    // `TO <role>` is metadata ferro never writes, so anything but PUBLIC is
    // someone else's ALTER — and on a RESTRICTIVE policy it fails OPEN, which
    // no expression comparison would ever notice.
    if live.restrictive != policy.restrictive
        || live.command != row_policy_command_token(policy.command)
        || !is_default_row_policy_roles(&live.roles)
    {
        return Ok(RowPolicyDrift::Rebuild);
    }
    let (using, with_check) = row_policy_clauses(model, policy)?;
    // Clause *presence* is exact for both forms: a declaration that stopped
    // asking for WITH CHECK is drift no matter how the body is spelled.
    if using.is_some() != live.using.is_some() || with_check.is_some() != live.with_check.is_some()
    {
        return Ok(RowPolicyDrift::Rebuild);
    }
    if row_policy_bodies_match(&using, &with_check, live) {
        return Ok(RowPolicyDrift::None);
    }
    Ok(match policy.expr {
        ferro_schema_ir::RowPolicyExpr::Setting { .. } => RowPolicyDrift::Rebuild,
        ferro_schema_ir::RowPolicyExpr::Raw { .. } => RowPolicyDrift::Unverifiable,
    })
}

/// Declared policy names with no live policy of that name — the additions
/// (`missing_check_names`'s shape).
pub fn missing_row_policy_names(
    model: &ferro_schema_ir::SchemaModel,
    live: &LiveRowSecurity,
) -> Vec<String> {
    declared_row_policy_names(model)
        .into_iter()
        .filter(|name| !live.policies.iter().any(|policy| &policy.name == name))
        .collect()
}

/// Every policy name the model declares, in declaration order.
pub fn declared_row_policy_names(model: &ferro_schema_ir::SchemaModel) -> Vec<String> {
    model
        .row_security
        .as_ref()
        .map(|declaration| {
            declaration
                .policies
                .iter()
                .map(|policy| policy.name.clone())
                .collect()
        })
        .unwrap_or_default()
}

/// `DROP POLICY "<name>" ON "<table>"`.
pub fn render_drop_row_policy(table: &str, name: &str) -> String {
    format!(
        "DROP POLICY {} ON {}",
        quote_ident(name),
        quote_ident(table)
    )
}

/// The DROP + CREATE one drifted policy is rebuilt with, or `None` when the
/// model does not declare `name`.
///
/// Metadata-only: a policy rebuild rewrites the catalog entry and never reads,
/// validates, or rewrites a row — unlike a CHECK rebuild, which revalidates
/// the table.
pub fn row_policy_rebuild_statements(
    model: &ferro_schema_ir::SchemaModel,
    name: &str,
) -> Result<Option<Vec<String>>, String> {
    let Some(policy) = declared_row_policy(model, name) else {
        return Ok(None);
    };
    Ok(Some(vec![
        render_drop_row_policy(&model.table_name, name),
        render_create_row_policy(model, policy)?,
    ]))
}

fn declared_row_policy<'a>(
    model: &'a ferro_schema_ir::SchemaModel,
    name: &str,
) -> Option<&'a ferro_schema_ir::SchemaRowPolicy> {
    model
        .row_security
        .as_ref()?
        .policies
        .iter()
        .find(|policy| policy.name == name)
}

/// Live ferro-owned policy names the model no longer declares, in live order
/// (the `extra_check_names` shape). Set-difference only: callers pass
/// already-filtered ferro-owned names.
pub fn extra_row_policy_names(
    declared_names: &[String],
    live_ferro_owned_names: &[String],
) -> Vec<String> {
    live_ferro_owned_names
        .iter()
        .filter(|name| !declared_names.contains(name))
        .cloned()
        .collect()
}

/// The orphaned-policy warning for one table, or `None` when nothing is extra.
///
/// Stricter in tone than the leftover-CHECK warning it mirrors: a leftover
/// CHECK rejects rows the model now allows, while a leftover policy may be the
/// only thing standing between two tenants — so ferro never drops one outside
/// `migrate_destructive` (ADR-0013's ladder).
pub fn extra_row_policy_names_warning(table: &str, extra: &[String]) -> Option<Report> {
    if extra.is_empty() {
        return None;
    }
    let listed: Vec<String> = extra.iter().map(|name| format!("'{name}'")).collect();
    Some(Report::recurring(
        ReportKind::ExtraPolicies {
            names: extra.to_vec(),
        },
        Subject::table(table),
        format!(
            "Table '{table}' has row policy/policies {} that the model no longer \
             declares. They are still filtering rows. Ferro leaves them in place \
             unless you pass migrate_destructive=True — dropping a policy removes \
             protection, so it is never automatic.",
            listed.join(", "),
        ),
    ))
}

/// The warning for live policies ferro does not own (their names do not start
/// with `rls_`). Ferro never alters or drops one — but it never pretends the
/// table is only what the model declares, either.
pub fn foreign_row_policy_warning(table: &str, foreign: &[String]) -> Option<Report> {
    if foreign.is_empty() {
        return None;
    }
    let listed: Vec<String> = foreign.iter().map(|name| format!("'{name}'")).collect();
    Some(Report::recurring(
        ReportKind::ForeignPolicies {
            names: foreign.to_vec(),
        },
        Subject::table(table),
        format!(
            "Table '{table}' carries row policy/policies {} that ferro does not own \
             (their names do not start with 'rls_'). They still filter rows and \
             compose with the declared policies. Ferro never alters or drops them.",
            listed.join(", "),
        ),
    ))
}

/// The report for a raw policy whose live body no longer normalizes to the
/// declared one. Both texts are printed because the author is the only one who
/// can tell an edit from the server's re-spelling.
pub fn unverifiable_row_policy_warning(
    table: &str,
    name: &str,
    declared: &str,
    live: &str,
) -> Report {
    Report::recurring(
        ReportKind::UnverifiablePolicy {
            name: name.to_string(),
        },
        Subject::table(table),
        format!(
            "Row policy '{name}' on table '{table}' is declared with a raw \
             using=/with_check= expression whose live definition no longer matches \
             the declaration as ferro reads it.\n  declared: {declared}\n  live:     \
             {live}\nPostgres stores its own rewriting of raw SQL, so ferro cannot \
             tell an edited expression from a re-spelled one and does NOT rebuild \
             it. If you changed the declaration, apply it with a reviewed migration \
             (or drop the policy and reconnect, and ferro will create it from the \
             declaration)."
        ),
    )
}

/// The report for a raw policy that IS being rebuilt — its command, its
/// composition, its clauses or its roles drifted — whose live body ferro also
/// could not match to the declaration.
///
/// The declaration is the truth and the rebuild goes ahead, but it carries the
/// declared body along with it, so whatever the live body had become is gone.
/// Ferro says so rather than letting a metadata fix quietly overwrite SQL it
/// had just finished saying it could not verify.
pub fn row_policy_body_replaced_warning(
    table: &str,
    name: &str,
    declared: &str,
    live: &str,
) -> Report {
    Report::recurring(
        ReportKind::PolicyBodyReplaced {
            name: name.to_string(),
        },
        Subject::table(table),
        format!(
            "Row policy '{name}' on table '{table}' was rebuilt because its \
             metadata (command, permissive/restrictive, clauses or roles) no longer \
             matched the declaration, and the rebuild REPLACED its live raw body \
             with the declared one.\n  declared: {declared}\n  live was:  \
             {live}\nFerro cannot tell an edited raw expression from Postgres's own \
             re-spelling of it, so if the live body held a change that is not in \
             your model, it is gone. Re-apply it in the declaration."
        ),
    )
}

/// Whether the live table carries evidence that ferro manages its row
/// security: at least one policy named the ferro way (`rls_*`).
///
/// This is the ownership question for the *table*, and it gates everything
/// that removes protection or accuses someone of removing it. A table a DBA
/// enabled RLS on by hand, with only their own policies, is mapped by a plain
/// ferro model like any other table — and ferro must neither disable it under
/// `migrate_destructive` (which would tear down security it never installed,
/// while the foreign-policy report in the same run promises it never touches
/// them) nor warn about it on every connect (which would make the one warning
/// class that must never be noise into exactly that).
///
/// Policies, not flags, are the evidence: `relrowsecurity` carries no
/// authorship, while an `rls_*` name is ferro's signature (#413 gate).
pub fn ferro_manages_row_security(live: &LiveRowSecurity) -> bool {
    live.policies.iter().any(|policy| policy.ferro_owned)
}

/// One row-security flag change on a table: what the flag deciders return
/// ([`missing_row_security_flags`], [`excess_row_security_flags`]) and what
/// the planner turns into one op each. Only the planner's renderer writes the
/// statement (`ALTER TABLE … ENABLE / FORCE / NO FORCE / DISABLE ROW LEVEL
/// SECURITY`); nothing maps a statement back to a flag.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum RowSecurityFlag {
    /// `ENABLE ROW LEVEL SECURITY`.
    Enable,
    /// `FORCE ROW LEVEL SECURITY`.
    Force,
    /// `NO FORCE ROW LEVEL SECURITY`.
    NoForce,
    /// `DISABLE ROW LEVEL SECURITY`.
    Disable,
}

/// The `ENABLE` / `FORCE ROW LEVEL SECURITY` flags a live table is missing,
/// in execution order. One-way by construction: this function can only ever
/// turn a flag on. Turning row security off is `migrate_destructive`
/// territory ([`excess_row_security_flags`]).
pub fn missing_row_security_flags(
    model: &ferro_schema_ir::SchemaModel,
    live: &LiveRowSecurity,
) -> Vec<RowSecurityFlag> {
    let Some(declaration) = model.row_security.as_ref() else {
        return Vec::new();
    };
    let mut flags = Vec::new();
    if !live.enabled {
        flags.push(RowSecurityFlag::Enable);
    }
    if declaration.force && !live.forced {
        flags.push(RowSecurityFlag::Force);
    }
    flags
}

/// The warning for a live table whose row security is on but whose model no
/// longer asks for it — the whole declaration removed, or just `force=False`.
///
/// Ferro never turns a flag off on `migrate_updates`: a table that stops
/// filtering rows because someone deleted a ClassVar is the failure this
/// feature exists to prevent. So the flags stay and this fires on **every**
/// connect until the author either restores the declaration or tears it down
/// with `migrate_destructive`.
pub fn dropped_row_security_warning(
    model: &ferro_schema_ir::SchemaModel,
    live: &LiveRowSecurity,
) -> Option<Report> {
    let table = &model.table_name;
    let text = match model.row_security.as_ref() {
        // Only a table ferro managed can have had its declaration dropped.
        // RLS someone else enabled by hand is theirs, and accusing them of it
        // on every connect is how a warning becomes noise
        // ([`ferro_manages_row_security`]).
        None if live.enabled && ferro_manages_row_security(live) => Some(format!(
            "Table '{table}' has row-level security enabled in the database, but \
             the model no longer declares __ferro_rls__. Ferro never disables row \
             security on migrate_updates — the table keeps filtering rows, and any \
             ferro-owned policy keeps applying. Restore the declaration, or tear it \
             down with migrate_destructive=True."
        )),
        Some(declaration) if !declaration.force && live.forced => Some(format!(
            "Table '{table}' has FORCE ROW LEVEL SECURITY set in the database, but \
             the model declares force=False. Ferro never clears the flag on \
             migrate_updates — the table owner stays bound by the policies. Clear it \
             with migrate_destructive=True if that is what you want."
        )),
        _ => None,
    }?;
    Some(Report::recurring(
        ReportKind::DroppedRowSecurity,
        Subject::table(table),
        text,
    ))
}

/// The flags that undo row security a live table carries but the model no
/// longer asks for, in execution order (`NO FORCE` before `DISABLE`).
/// `migrate_destructive` ONLY — this is the one function in the family that
/// can turn protection off (#413).
///
/// `installed_by_ferro` is the evidence that ferro put the table's row
/// security there: without it, a table whose declaration is gone keeps every
/// flag. A live table proves it with a ferro-named policy
/// ([`ferro_manages_row_security`]); a declared snapshot that declares row
/// security is itself the proof (ADR-0033).
pub fn excess_row_security_flags(
    model: &ferro_schema_ir::SchemaModel,
    live: &LiveRowSecurity,
    installed_by_ferro: bool,
) -> Vec<RowSecurityFlag> {
    match model.row_security.as_ref() {
        // Teardown reaches exactly as far as ferro's own footprint. Without
        // evidence that ferro enabled row security here, disabling a DBA's
        // hand-managed fence because an unrelated column was dropped is not a
        // migration — it is a security incident ([`ferro_manages_row_security`]).
        None if installed_by_ferro => {
            let mut flags = Vec::new();
            if live.forced {
                flags.push(RowSecurityFlag::NoForce);
            }
            if live.enabled {
                flags.push(RowSecurityFlag::Disable);
            }
            flags
        }
        None => Vec::new(),
        Some(declaration) if !declaration.force && live.forced => vec![RowSecurityFlag::NoForce],
        Some(_) => Vec::new(),
    }
}

/// What `migrate_destructive` just took away, or `None` when it took nothing.
///
/// Ferro says this out loud rather than logging it: the run that removes row
/// security is the run whose output someone will read when they later wonder
/// why a table stopped filtering.
pub fn row_security_teardown_warning(
    table: &str,
    dropped_policies: &[String],
    flags: &[RowSecurityFlag],
) -> Option<Report> {
    if dropped_policies.is_empty() && flags.is_empty() {
        return None;
    }
    let mut parts = Vec::new();
    if !dropped_policies.is_empty() {
        let listed: Vec<String> = dropped_policies
            .iter()
            .map(|name| format!("'{name}'"))
            .collect();
        parts.push(format!("dropped row policy/policies {}", listed.join(", ")));
    }
    for flag in flags {
        match flag {
            RowSecurityFlag::NoForce => parts.push("cleared FORCE ROW LEVEL SECURITY".to_string()),
            RowSecurityFlag::Disable => parts.push("disabled ROW LEVEL SECURITY".to_string()),
            RowSecurityFlag::Enable | RowSecurityFlag::Force => {}
        }
    }
    Some(Report::recurring(
        ReportKind::RowSecurityTeardown {
            names: dropped_policies.to_vec(),
        },
        Subject::table(table),
        format!(
            "migrate_destructive tore down row security on table '{table}': {}. \
             Rows on this table are no longer filtered by the artifacts ferro \
             owned.",
            parts.join("; "),
        ),
    ))
}

/// The connect-time warning for a migrating role that its own DML may be
/// filtered, or `None` when there is nothing to warn about.
///
/// `forced_tables` are the live tables this pass will bring under
/// `FORCE ROW LEVEL SECURITY`. Callers only pass them when the connected role
/// is neither a superuser nor `BYPASSRLS` — those roles are exempt and get no
/// warning.
pub fn row_security_migrator_warning(forced_tables: &[String]) -> Option<Report> {
    if forced_tables.is_empty() {
        return None;
    }
    let listed: Vec<String> = forced_tables
        .iter()
        .map(|name| format!("'{name}'"))
        .collect();
    Some(Report::recurring(
        ReportKind::RowSecurityUnderMigrator,
        Subject::Modelset,
        format!(
            "The connected role is neither a superuser nor BYPASSRLS, and this \
             migration touches table(s) {} with FORCE ROW LEVEL SECURITY. Row policies \
             apply to the migrating role too, so a backfill or data step can silently \
             see and update zero rows. Migrate as a role with BYPASSRLS if this pass \
             moves data.",
            listed.join(", "),
        ),
    ))
}

/// Everything reconciliation decides for one live table's row security.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct RowSecurityReconcilePlan {
    /// Declared policies with no live policy of that name.
    pub missing: Vec<String>,
    /// Live policies rebuilt to match the declaration.
    pub drifted: Vec<String>,
    /// Raw policies whose body differs but which ferro will not rewrite.
    pub unverifiable: Vec<String>,
    /// Live ferro-owned policies the model no longer declares.
    pub extra: Vec<String>,
    /// Live policies ferro does not own; never touched.
    pub foreign: Vec<String>,
    /// The flags the table is missing ([`missing_row_security_flags`]), set
    /// ahead of every policy.
    pub missing_flags: Vec<RowSecurityFlag>,
    /// Only under `destructive`: the flags torn down after the orphan drops
    /// ([`excess_row_security_flags`], on the live table's own evidence).
    pub excess_flags: Vec<RowSecurityFlag>,
    /// Reports the caller surfaces, every one recurring.
    pub reports: Vec<Report>,
}

/// The row-security reconciliation decision for ONE live table — the single
/// seam every emitter reads through the planner (AGENTS.md § I-1).
/// It decides names and flags only; the planner turns them into ops and only
/// the plan's renderer writes SQL.
///
/// In execution order: the missing `ENABLE`/`FORCE` flags first (so a policy
/// is never created onto an unenforced table), then the missing policies,
/// then the drifted ones, then — under `destructive` only — the ferro-owned
/// orphans and, last, the `NO FORCE` / `DISABLE` teardown (policies go before
/// the flag that made them matter). Everything but `extra`'s drops and
/// `excess_flags` is the same with and without `destructive`.
///
/// Postgres-only (ADR-0014): SQLite has no row-level security, so this returns
/// an empty plan and the create pass's one warning per table stands alone.
pub fn plan_row_security_reconcile(
    model: &ferro_schema_ir::SchemaModel,
    live: &LiveRowSecurity,
    dialect: Dialect,
    destructive: bool,
) -> Result<RowSecurityReconcilePlan, String> {
    let mut plan = RowSecurityReconcilePlan::default();
    if dialect != Dialect::Postgres {
        return Ok(plan);
    }
    let table = model.table_name.as_str();

    // Under `migrate_updates` a declaration the model dropped is reported and
    // nothing else; under `migrate_destructive` it is torn down and the
    // teardown is reported (below). Warning about a flag on the very run that
    // clears it would be telling the author to do what ferro just did.
    if !destructive && let Some(warning) = dropped_row_security_warning(model, live) {
        plan.reports.push(warning);
    }

    plan.foreign = live
        .policies
        .iter()
        .filter(|policy| !policy.ferro_owned)
        .map(|policy| policy.name.clone())
        .collect();
    if let Some(warning) = foreign_row_policy_warning(table, &plan.foreign) {
        plan.reports.push(warning);
    }

    plan.missing_flags = missing_row_security_flags(model, live);
    plan.missing = missing_row_policy_names(model, live);

    for policy in model
        .row_security
        .as_ref()
        .map(|declaration| declaration.policies.as_slice())
        .unwrap_or_default()
    {
        let Some(live_policy) = live
            .policies
            .iter()
            .find(|candidate| candidate.name == policy.name)
        else {
            continue;
        };
        match row_policy_drift(model, policy, live_policy)? {
            RowPolicyDrift::None => {}
            RowPolicyDrift::Rebuild => {
                plan.drifted.push(policy.name.clone());
                // A raw policy rebuilt for its metadata carries the DECLARED
                // body with it. When that body is also one ferro could not
                // match to the live one, the rebuild overwrites SQL ferro had
                // just called unverifiable — so it says which text it replaced.
                if matches!(policy.expr, ferro_schema_ir::RowPolicyExpr::Raw { .. }) {
                    let (using, with_check) = row_policy_clauses(model, policy)?;
                    if !row_policy_bodies_match(&using, &with_check, live_policy) {
                        plan.reports.push(row_policy_body_replaced_warning(
                            table,
                            &policy.name,
                            &describe_clauses(using.as_deref(), with_check.as_deref()),
                            &describe_clauses(
                                live_policy.using.as_deref(),
                                live_policy.with_check.as_deref(),
                            ),
                        ));
                    }
                }
            }
            RowPolicyDrift::Unverifiable => {
                let (using, with_check) = row_policy_clauses(model, policy)?;
                plan.unverifiable.push(policy.name.clone());
                plan.reports.push(unverifiable_row_policy_warning(
                    table,
                    &policy.name,
                    &describe_clauses(using.as_deref(), with_check.as_deref()),
                    &describe_clauses(
                        live_policy.using.as_deref(),
                        live_policy.with_check.as_deref(),
                    ),
                ));
            }
        }
    }

    let live_ferro_owned: Vec<String> = live
        .policies
        .iter()
        .filter(|policy| policy.ferro_owned)
        .map(|policy| policy.name.clone())
        .collect();
    plan.extra = extra_row_policy_names(&declared_row_policy_names(model), &live_ferro_owned);
    if destructive {
        plan.excess_flags =
            excess_row_security_flags(model, live, ferro_manages_row_security(live));
        if let Some(warning) = row_security_teardown_warning(table, &plan.extra, &plan.excess_flags)
        {
            plan.reports.push(warning);
        }
    } else if let Some(warning) = extra_row_policy_names_warning(table, &plan.extra) {
        plan.reports.push(warning);
    }

    Ok(plan)
}

/// Render a policy's clauses for a human — the shape used in warnings.
fn describe_clauses(using: Option<&str>, with_check: Option<&str>) -> String {
    let mut parts = Vec::new();
    if let Some(expr) = using {
        parts.push(format!("USING ({expr})"));
    }
    if let Some(expr) = with_check {
        parts.push(format!("WITH CHECK ({expr})"));
    }
    if parts.is_empty() {
        "<no clauses>".to_string()
    } else {
        parts.join(" ")
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum CheckToken {
    Word(String),
    String(String),
    Punct(char),
}

fn tokenize_check_sql(input: &str) -> Vec<CheckToken> {
    lex_check_sql(input)
        .into_iter()
        .map(|(token, _)| token)
        .collect()
}

/// The tokens of a check's SQL, each with whether it is a double-quoted
/// identifier: the one lexer of a check body.
fn lex_check_sql(input: &str) -> Vec<(CheckToken, bool)> {
    lex_check_spanned(input)
        .into_iter()
        .map(|(token, quoted, _, _)| (token, quoted))
        .collect()
}

/// [`lex_check_sql`]'s tokens, each with its `start..end` in characters, so a
/// reader can tell two tokens that touch (`1e-3`) from two that do not.
fn lex_check_spanned(input: &str) -> Vec<(CheckToken, bool, usize, usize)> {
    let chars: Vec<char> = input.chars().collect();
    let mut tokens = Vec::new();
    let mut i = 0usize;
    while i < chars.len() {
        let ch = chars[i];
        if ch.is_whitespace() {
            i += 1;
            continue;
        }
        let start = i;
        if ch == '\'' {
            let (lit, next) = take_quoted(&chars, i, '\'');
            tokens.push((CheckToken::String(lit), false, start, next));
            i = next;
            continue;
        }
        if ch == '"' {
            let (ident, next) = take_quoted(&chars, i, '"');
            let inner = ident[1..ident.len() - 1].replace("\"\"", "\"");
            if is_simple_ident(&inner) {
                tokens.push((CheckToken::Word(inner), true, start, next));
            } else {
                tokens.push((CheckToken::Word(ident), true, start, next));
            }
            i = next;
            continue;
        }
        if ch == ':' && i + 1 < chars.len() && chars[i + 1] == ':' {
            tokens.push((CheckToken::Punct(':'), false, i, i + 1));
            tokens.push((CheckToken::Punct(':'), false, i + 1, i + 2));
            i += 2;
            continue;
        }
        if is_ident_start(ch) {
            i += 1;
            while i < chars.len() && is_ident_continue(chars[i]) {
                i += 1;
            }
            tokens.push((
                CheckToken::Word(chars[start..i].iter().collect()),
                false,
                start,
                i,
            ));
            continue;
        }
        tokens.push((CheckToken::Punct(ch), false, i, i + 1));
        i += 1;
    }
    tokens
}

/// What [`check_definition_reads_column`] reads a check as: a numeric
/// literal in one piece (`1.`, `.5`, `1.5e-3`, `0x1F`) rather than the
/// digits, dots and word the lexer splits it into.
enum CheckUnit {
    Number,
    Token(CheckToken, bool),
}

fn check_units(definition: &str) -> Vec<CheckUnit> {
    let toks = lex_check_spanned(definition);
    let digit = |t: &CheckToken| matches!(t, CheckToken::Punct(c) if c.is_ascii_digit());
    let mut units = Vec::new();
    let mut i = 0;
    while i < toks.len() {
        let (token, quoted, _, mut end) = toks[i].clone();
        let starts_number = digit(&token)
            || (token == CheckToken::Punct('.')
                && toks
                    .get(i + 1)
                    .is_some_and(|(t, _, s, _)| digit(t) && *s == end));
        if !starts_number {
            units.push(CheckUnit::Token(token, quoted));
            i += 1;
            continue;
        }
        // Take every token that touches the last: digits, dots, a hex or
        // exponent word, and the sign right after an exponent's `e`.
        let (mut hex, mut after_e, mut only_zero) = (false, false, token == CheckToken::Punct('0'));
        i += 1;
        while let Some((t, q, s, e)) = toks.get(i) {
            if *s != end || *q {
                break;
            }
            let mut next_after_e = false;
            match t {
                CheckToken::Punct(c) if c.is_ascii_digit() || *c == '.' => only_zero = false,
                CheckToken::Punct('+' | '-') if after_e => {}
                CheckToken::Word(w) => {
                    let lower = w.to_ascii_lowercase();
                    if only_zero && lower.starts_with('x') {
                        hex = true;
                    } else if !hex
                        && lower.starts_with('e')
                        && lower[1..].chars().all(|c| c.is_ascii_digit())
                    {
                        next_after_e = lower == "e";
                    } else {
                        break;
                    }
                    only_zero = false;
                }
                _ => break,
            }
            after_e = next_after_e;
            end = *e;
            i += 1;
        }
        units.push(CheckUnit::Number);
    }
    units
}

/// The words of a check's SQL that are not a bare column reference: a column
/// a keyword names is written quoted. `any` and `valid` are not here, since
/// SQLite never reads either as an operator in a check. The
/// [`POSITIONAL_KEYWORDS`] are here but count only where they act as the
/// keyword. `true` and `false` stay: SQLite lets that drop run, so nothing
/// fails.
const CHECK_KEYWORDS: &[&str] = &[
    "all", "and", "as", "between", "case", "cast", "check", "collate", "distinct", "else", "end",
    "escape", "exists", "false", "from", "glob", "in", "is", "isnull", "like", "match", "not",
    "notnull", "null", "or", "regexp", "then", "true", "when",
];

/// The keywords SQLite reads as one only after an operand (`name LIKE 'a%'`,
/// `... ELSE 0 END`) and as a column name anywhere else (`x > end`).
const POSITIONAL_KEYWORDS: &[&str] = &["end", "glob", "like", "match", "regexp"];

/// Whether the check whose stored SQL is `definition` (`CHECK (…)`, as the
/// catalog holds it) references `column`: a quoted identifier (`"…"`, `[…]`
/// or backticks) that is its name, or a bare one that is no keyword
/// ([`CHECK_KEYWORDS`]). A positional keyword is the keyword when the token
/// before it closes an operand. What closes one is what SQLite ends an
/// operand with: a string; a whole numeric literal (`1`, `1.`, `.5`, `1e5`,
/// `1.5e-3`, `0x1F`); `)`; a quoted name's closing `"`, `]` or backtick; a
/// bare word that is no keyword; `null`, `true`, `false`, `isnull`,
/// `notnull`; an `end` (the keyword closes the `CASE`, a column is an
/// operand); a positional word read as a column; or a `not` whose own
/// previous token closes an operand. A name followed by `(` is a call and a
/// string literal's contents are text, so neither is a reference. Names
/// compare without case, as SQLite resolves them. A word the read cannot
/// place counts as a reference, so its column is kept. A `/* */` or `--`
/// comment is not lexed: its words are read as SQL.
pub fn check_definition_reads_column(definition: &str, column: &str) -> bool {
    let units = check_units(definition);
    // Whether the unit before the current one closes an operand, and whether
    // a `[` or backtick name is open.
    let mut closes_before = false;
    let mut in_name = false;
    for (at, unit) in units.iter().enumerate() {
        let CheckUnit::Token(token, quoted) = unit else {
            closes_before = true;
            continue;
        };
        closes_before = match token {
            CheckToken::String(_) => true,
            CheckToken::Punct('[') => {
                in_name = true;
                false
            }
            CheckToken::Punct(']') => {
                in_name = false;
                true
            }
            CheckToken::Punct('`') => {
                in_name = !in_name;
                !in_name
            }
            CheckToken::Punct(ch) => *ch == ')',
            CheckToken::Word(word) => {
                // A quoted name that is no simple identifier keeps its quotes.
                let name = match word.strip_prefix('"').and_then(|w| w.strip_suffix('"')) {
                    Some(inner) if *quoted => inner.replace("\"\"", "\""),
                    _ => word.clone(),
                };
                let lower = name.to_ascii_lowercase();
                let called = matches!(
                    units.get(at + 1),
                    Some(CheckUnit::Token(CheckToken::Punct('('), _))
                );
                let listed = !quoted && !in_name && CHECK_KEYWORDS.contains(&lower.as_str());
                let positional = POSITIONAL_KEYWORDS.contains(&lower.as_str());
                let keyword = listed && (closes_before || !positional);
                if name.eq_ignore_ascii_case(column) && !called && !keyword {
                    return true;
                }
                if !listed {
                    true
                } else {
                    match lower.as_str() {
                        "null" | "true" | "false" | "isnull" | "notnull" | "end" => true,
                        "not" => closes_before,
                        // A positional word read as a column closes the operand.
                        _ => positional && !keyword,
                    }
                }
            }
        };
    }
    false
}

fn take_quoted(chars: &[char], start: usize, quote: char) -> (String, usize) {
    let mut out = String::from(quote);
    let mut i = start + 1;
    while i < chars.len() {
        let ch = chars[i];
        out.push(ch);
        if ch == quote {
            if i + 1 < chars.len() && chars[i + 1] == quote {
                out.push(quote);
                i += 2;
                continue;
            }
            return (out, i + 1);
        }
        i += 1;
    }
    (out, i)
}

fn is_ident_start(ch: char) -> bool {
    ch.is_ascii_alphabetic() || ch == '_'
}

fn is_ident_continue(ch: char) -> bool {
    ch.is_ascii_alphanumeric() || ch == '_'
}

fn is_simple_ident(s: &str) -> bool {
    let mut chars = s.chars();
    matches!(chars.next(), Some(ch) if is_ident_start(ch)) && chars.all(is_ident_continue)
}

fn strip_leading_check(mut tokens: Vec<CheckToken>) -> Vec<CheckToken> {
    if matches!(tokens.first(), Some(CheckToken::Word(w)) if w.eq_ignore_ascii_case("check")) {
        tokens.remove(0);
    }
    tokens
}

/// Drop a trailing `NOT VALID` (Postgres's validity annotation on an
/// unvalidated constraint; see [`normalize_check_definition`]).
///
/// Only after a closing parenthesis: the catalog always prints the body
/// parenthesized, and `) NOT valid` cannot end an expression (`NOT` is a
/// prefix operator), so a body that negates a column named `valid`
/// (`NOT "valid"`) is never mistaken for the annotation.
fn strip_trailing_not_valid(mut tokens: Vec<CheckToken>) -> Vec<CheckToken> {
    let n = tokens.len();
    if n >= 3
        && tokens[n - 3] == CheckToken::Punct(')')
        && matches!(&tokens[n - 2], CheckToken::Word(w) if w.eq_ignore_ascii_case("not"))
        && matches!(&tokens[n - 1], CheckToken::Word(w) if w.eq_ignore_ascii_case("valid"))
    {
        tokens.truncate(n - 2);
    }
    tokens
}

fn unwrap_outer_parens(mut tokens: Vec<CheckToken>) -> Vec<CheckToken> {
    loop {
        if tokens.len() < 2 {
            return tokens;
        }
        if tokens.first() != Some(&CheckToken::Punct('('))
            || tokens.last() != Some(&CheckToken::Punct(')'))
        {
            return tokens;
        }
        let mut depth = 0i32;
        let mut wraps_all = true;
        for (idx, token) in tokens.iter().enumerate() {
            match token {
                CheckToken::Punct('(') => depth += 1,
                CheckToken::Punct(')') => {
                    depth -= 1;
                    if depth == 0 && idx != tokens.len() - 1 {
                        wraps_all = false;
                        break;
                    }
                }
                _ => {}
            }
        }
        if !wraps_all || depth != 0 {
            return tokens;
        }
        tokens = tokens[1..tokens.len() - 1].to_vec();
    }
}

/// Fold the `::type` casts Postgres paints onto a check body for display.
///
/// Ferro never writes a cast (`CheckExpr` has no cast node; literals render
/// bare), so a cast in the catalog is either a coercion Postgres inserted
/// while resolving an operator, or a hand edit. Only the first kind folds:
///
/// - any cast on a **literal** (`''::text`, `'a'::character varying`,
///   `(10)::numeric`): Postgres types an untyped literal against the column
///   it is compared with;
/// - a **text-family** cast (`text`, `character varying`, `varchar`,
///   `bpchar`, `character`, and their `[]` arrays) on an **identifier** or an
///   `ARRAY[…]` constructor: a `varchar` compared to a literal comes back as
///   `(name)::text <> ''::text`, an `IN` list over `varchar` as
///   `(status)::text = ANY ((ARRAY['a'::character varying])::text[])`.
///
/// A folded cast takes its type name (multi-word spellings, a schema
/// qualifier, `(n)`, `[]`) and the display parentheses around its lone
/// operand with it. Every other cast — `(price)::integer`, or any cast on a
/// parenthesized expression such as `((price + 1))::integer` — is part of
/// the predicate and stays verbatim, so a hand edit to it is drift.
fn strip_type_casts(tokens: Vec<CheckToken>) -> Vec<CheckToken> {
    let mut out: Vec<CheckToken> = Vec::with_capacity(tokens.len());
    let mut i = 0usize;
    while i < tokens.len() {
        if tokens[i] == CheckToken::Punct(':')
            && i + 1 < tokens.len()
            && tokens[i + 1] == CheckToken::Punct(':')
        {
            let type_end = skip_cast_type_name(&tokens, i + 2);
            let (operand, parens) = cast_operand(&out);
            let display = match operand {
                CastOperand::Literal => true,
                CastOperand::Identifier | CastOperand::Array => {
                    is_text_family_cast(&tokens[i + 2..type_end])
                }
                CastOperand::Expression => false,
            };
            if display {
                if let Some((open, close)) = parens {
                    out.remove(close);
                    out.remove(open);
                }
            } else {
                out.extend(tokens[i..type_end].iter().cloned());
            }
            i = type_end;
            continue;
        }
        out.push(tokens[i].clone());
        i += 1;
    }
    out
}

/// What a cast applies to (see [`strip_type_casts`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum CastOperand {
    /// A string or numeric literal.
    Literal,
    /// One column reference.
    Identifier,
    /// An `ARRAY[…]` constructor.
    Array,
    /// Anything else: a parenthesized expression, a function call, ….
    Expression,
}

/// `10`, `1.5`, `-1` as tokens (the tokenizer emits digits as punctuation).
fn is_numeric_literal(tokens: &[CheckToken]) -> bool {
    let digits = match tokens {
        [CheckToken::Punct('-'), rest @ ..] => rest,
        all => all,
    };
    digits
        .iter()
        .any(|t| matches!(t, CheckToken::Punct(ch) if ch.is_ascii_digit()))
        && digits
            .iter()
            .all(|t| matches!(t, CheckToken::Punct(ch) if ch.is_ascii_digit() || *ch == '.'))
}

/// Whether a cast's type name (the tokens after `::`) is in the text family
/// Postgres coerces string comparisons through.
fn is_text_family_cast(type_tokens: &[CheckToken]) -> bool {
    let words: Vec<String> = type_tokens
        .iter()
        .filter_map(|t| match t {
            CheckToken::Word(w) => Some(w.to_ascii_lowercase()),
            _ => None,
        })
        .collect();
    let name = match words.as_slice() {
        [schema, name, ..] if schema == "pg_catalog" => name.as_str(),
        [name, ..] => name.as_str(),
        [] => return false,
    };
    // `character` / `char` alone is bpchar; `character varying` is varchar.
    matches!(name, "text" | "varchar" | "bpchar" | "character" | "char")
}

/// Classify the operand that ends `out`, with the positions of the display
/// parentheses around it when Postgres printed it as `(operand)::type`.
fn cast_operand(out: &[CheckToken]) -> (CastOperand, Option<(usize, usize)>) {
    let Some(last) = out.last() else {
        return (CastOperand::Expression, None);
    };
    if *last != CheckToken::Punct(')') {
        let bare = match last {
            CheckToken::String(_) => CastOperand::Literal,
            CheckToken::Punct(ch) if ch.is_ascii_digit() => CastOperand::Literal,
            CheckToken::Word(_) => CastOperand::Identifier,
            CheckToken::Punct(']') => CastOperand::Array,
            CheckToken::Punct(_) => CastOperand::Expression,
        };
        return (bare, None);
    }
    let close = out.len() - 1;
    let mut depth = 0i32;
    let mut open = None;
    for idx in (0..=close).rev() {
        match out[idx] {
            CheckToken::Punct(')') => depth += 1,
            CheckToken::Punct('(') => {
                depth -= 1;
                if depth == 0 {
                    open = Some(idx);
                    break;
                }
            }
            _ => {}
        }
    }
    let Some(open) = open else {
        return (CastOperand::Expression, None);
    };
    // A function call `f(x)::t` casts the call, not a parenthesized operand
    // (`AND (x)::t` / `NOT (x)::t` are operators, not calls).
    let called = open > 0
        && matches!(&out[open - 1], CheckToken::Word(w)
        if !matches!(
            w.to_ascii_lowercase().as_str(),
            "and" | "or" | "not" | "in" | "any" | "all" | "like" | "is"
        ));
    if called {
        return (CastOperand::Expression, None);
    }
    let inner = &out[open + 1..close];
    let operand = match inner {
        [CheckToken::String(_)] => CastOperand::Literal,
        [CheckToken::Word(_)] => CastOperand::Identifier,
        [
            CheckToken::Word(w),
            CheckToken::Punct('['),
            ..,
            CheckToken::Punct(']'),
        ] if w.eq_ignore_ascii_case("array") => CastOperand::Array,
        _ if is_numeric_literal(inner) => CastOperand::Literal,
        _ => CastOperand::Expression,
    };
    (operand, Some((open, close)))
}

/// The index just past a cast's type name starting at `start` (right after
/// `::`): `[schema.]name`, the multi-word spellings `format_type` prints
/// (`character varying`, `double precision`, `time[stamp] with[out] time
/// zone`, `bit varying`), an optional `(…)` modifier, and any `[]` suffixes.
fn skip_cast_type_name(tokens: &[CheckToken], start: usize) -> usize {
    let word_at = |idx: usize| match tokens.get(idx) {
        Some(CheckToken::Word(w)) => Some(w.to_ascii_lowercase()),
        _ => None,
    };
    let mut i = start;
    let Some(mut name) = word_at(i) else {
        return i;
    };
    i += 1;
    if tokens.get(i) == Some(&CheckToken::Punct('.'))
        && let Some(qualified) = word_at(i + 1)
    {
        name = qualified;
        i += 2;
    }
    match name.as_str() {
        "character" | "bit" if word_at(i).as_deref() == Some("varying") => i += 1,
        "double" if word_at(i).as_deref() == Some("precision") => i += 1,
        "timestamp" | "time"
            if matches!(word_at(i).as_deref(), Some("with" | "without"))
                && word_at(i + 1).as_deref() == Some("time")
                && word_at(i + 2).as_deref() == Some("zone") =>
        {
            i += 3
        }
        _ => {}
    }
    // varchar(n) / numeric(p, s)
    if tokens.get(i) == Some(&CheckToken::Punct('(')) {
        while i < tokens.len() && tokens[i] != CheckToken::Punct(')') {
            i += 1;
        }
        if i < tokens.len() {
            i += 1;
        }
    }
    // text[] / int[3]
    while tokens.get(i) == Some(&CheckToken::Punct('[')) {
        while i < tokens.len() && tokens[i] != CheckToken::Punct(']') {
            i += 1;
        }
        if i < tokens.len() {
            i += 1;
        }
    }
    i
}

/// Postgres prints `LIKE` as its operator spelling `~~` (`!~~` / `~~*` are
/// other operators and stay as they are).
fn fold_pg_like_operator(tokens: Vec<CheckToken>) -> Vec<CheckToken> {
    let mut out: Vec<CheckToken> = Vec::with_capacity(tokens.len());
    let mut i = 0usize;
    while i < tokens.len() {
        let is_like = tokens[i] == CheckToken::Punct('~')
            && tokens.get(i + 1) == Some(&CheckToken::Punct('~'))
            && out.last() != Some(&CheckToken::Punct('!'))
            && tokens.get(i + 2) != Some(&CheckToken::Punct('*'));
        if is_like {
            out.push(CheckToken::Word("LIKE".to_string()));
            i += 2;
            continue;
        }
        out.push(tokens[i].clone());
        i += 1;
    }
    out
}

fn strip_pg_in_any(tokens: Vec<CheckToken>) -> Vec<CheckToken> {
    // `col = ANY (ARRAY[a, b])` is how Postgres stores `col IN (a, b)`.
    let mut out = Vec::new();
    let mut i = 0usize;
    while i < tokens.len() {
        let is_eq_any = tokens[i] == CheckToken::Punct('=')
            && i + 1 < tokens.len()
            && matches!(&tokens[i + 1], CheckToken::Word(w) if w.eq_ignore_ascii_case("any"));
        if is_eq_any {
            let mut j = i + 2;
            if j < tokens.len() && tokens[j] == CheckToken::Punct('(') {
                j += 1;
            }
            if j < tokens.len()
                && matches!(&tokens[j], CheckToken::Word(w) if w.eq_ignore_ascii_case("array"))
            {
                j += 1;
            }
            if j < tokens.len() && tokens[j] == CheckToken::Punct('[') {
                j += 1;
                let values_start = j;
                let mut depth = 1i32;
                while j < tokens.len() && depth > 0 {
                    match &tokens[j] {
                        CheckToken::Punct('[') => depth += 1,
                        CheckToken::Punct(']') => depth -= 1,
                        _ => {}
                    }
                    if depth > 0 {
                        j += 1;
                    }
                }
                let values_end = j;
                if j < tokens.len() && tokens[j] == CheckToken::Punct(']') {
                    j += 1;
                }
                if j < tokens.len() && tokens[j] == CheckToken::Punct(')') {
                    j += 1;
                }
                out.push(CheckToken::Word("IN".to_string()));
                out.push(CheckToken::Punct('('));
                out.extend(tokens[values_start..values_end].iter().cloned());
                out.push(CheckToken::Punct(')'));
                i = j;
                continue;
            }
        }
        out.push(tokens[i].clone());
        i += 1;
    }
    out
}

/// A parenthesis tree over check tokens: the shape the associative-chain
/// pass works on. Leaves are the tokens outside any nested group.
#[derive(Clone, Debug, PartialEq, Eq)]
enum CheckNode {
    Leaf(CheckToken),
    Group(Vec<CheckNode>),
}

fn parse_check_groups(tokens: &[CheckToken]) -> Vec<CheckNode> {
    fn parse(tokens: &[CheckToken], pos: &mut usize) -> Vec<CheckNode> {
        let mut nodes = Vec::new();
        while *pos < tokens.len() {
            match &tokens[*pos] {
                CheckToken::Punct('(') => {
                    *pos += 1;
                    nodes.push(CheckNode::Group(parse(tokens, pos)));
                }
                CheckToken::Punct(')') => {
                    *pos += 1;
                    return nodes;
                }
                token => {
                    nodes.push(CheckNode::Leaf(token.clone()));
                    *pos += 1;
                }
            }
        }
        nodes
    }
    let mut pos = 0usize;
    parse(tokens, &mut pos)
}

fn flatten_check_groups(nodes: &[CheckNode], out: &mut Vec<CheckToken>) {
    for node in nodes {
        match node {
            CheckNode::Leaf(token) => out.push(token.clone()),
            CheckNode::Group(children) => {
                out.push(CheckToken::Punct('('));
                flatten_check_groups(children, out);
                out.push(CheckToken::Punct(')'));
            }
        }
    }
}

fn is_connective(node: &CheckNode, connective: &str) -> bool {
    matches!(node, CheckNode::Leaf(CheckToken::Word(word)) if word.eq_ignore_ascii_case(connective))
}

/// The one boolean connective (`AND` / `OR`) joining this sequence's
/// operands, or `None` when the sequence is not a chain of exactly one
/// connective (a bare operand, or a mix — which SQL precedence already
/// groups, so a mix never occurs at one level of a parsed tree).
fn chain_connective(nodes: &[CheckNode]) -> Option<&'static str> {
    let has_and = nodes.iter().any(|node| is_connective(node, "AND"));
    let has_or = nodes.iter().any(|node| is_connective(node, "OR"));
    match (has_and, has_or) {
        (true, false) => Some("AND"),
        (false, true) => Some("OR"),
        _ => None,
    }
}

/// Whether the group at `idx` is an operand of the chain around it: an
/// operand sits at the start of the sequence or right after a connective,
/// and at the end or right before one. A group after `NOT`, after a function
/// name, after `IN`, or after a comparison operator is that construct's
/// argument, not a chain operand, and keeps its parentheses.
fn is_chain_operand(nodes: &[CheckNode], idx: usize, connective: &str) -> bool {
    let before_ok = idx == 0 || is_connective(&nodes[idx - 1], connective);
    let after_ok = idx + 1 == nodes.len() || is_connective(&nodes[idx + 1], connective);
    before_ok && after_ok
}

/// Splice every parenthesized operand that is itself a chain of the same
/// connective into the enclosing chain, bottom-up, so
/// `((a) OR (b)) OR (c)`, `(a) OR ((b) OR (c))` and `(a) OR (b) OR (c)` all
/// become the last form. `AND` inside `OR` (and vice versa) keeps its
/// parentheses: precedence grouping is the predicate, not noise.
fn flatten_chain_nodes(nodes: Vec<CheckNode>) -> Vec<CheckNode> {
    let nodes: Vec<CheckNode> = nodes
        .into_iter()
        .map(|node| match node {
            CheckNode::Group(children) => CheckNode::Group(flatten_chain_nodes(children)),
            leaf => leaf,
        })
        .collect();
    let Some(connective) = chain_connective(&nodes) else {
        return nodes;
    };
    let mut out = Vec::with_capacity(nodes.len());
    for idx in 0..nodes.len() {
        let splice = match &nodes[idx] {
            CheckNode::Group(children) => {
                chain_connective(children) == Some(connective)
                    && is_chain_operand(&nodes, idx, connective)
            }
            CheckNode::Leaf(_) => false,
        };
        match &nodes[idx] {
            CheckNode::Group(children) if splice => out.extend(children.iter().cloned()),
            node => out.push(node.clone()),
        }
    }
    out
}

/// Token-level entry for the associative-chain pass (see
/// [`flatten_chain_nodes`]). Runs after [`unwrap_outer_parens`], so the
/// top-level sequence is itself a candidate chain.
fn flatten_associative_chains(tokens: Vec<CheckToken>) -> Vec<CheckToken> {
    let nodes = flatten_chain_nodes(parse_check_groups(&tokens));
    let mut out = Vec::with_capacity(tokens.len());
    flatten_check_groups(&nodes, &mut out);
    out
}

fn render_check_tokens(tokens: &[CheckToken]) -> String {
    let mut out = String::new();
    for (idx, token) in tokens.iter().enumerate() {
        let rendered = match token {
            CheckToken::Word(word) => canonicalize_sql_word(word),
            CheckToken::String(s) => s.clone(),
            CheckToken::Punct(ch) => ch.to_string(),
        };
        if idx > 0 && needs_space(&tokens[idx - 1], token) {
            out.push(' ');
        }
        out.push_str(&rendered);
    }
    out
}

fn canonicalize_sql_word(word: &str) -> String {
    const KEYWORDS: &[&str] = &[
        "AND", "OR", "NOT", "IS", "NULL", "IN", "LIKE", "ANY", "ARRAY", "CHECK", "TRUE", "FALSE",
    ];
    for keyword in KEYWORDS {
        if word.eq_ignore_ascii_case(keyword) {
            return (*keyword).to_string();
        }
    }
    word.to_string()
}

fn needs_space(prev: &CheckToken, next: &CheckToken) -> bool {
    match (prev, next) {
        (CheckToken::Punct('('), _) | (_, CheckToken::Punct(')')) => false,
        (_, CheckToken::Punct(',')) => false,
        (CheckToken::Punct(','), _) => true,
        (CheckToken::Punct(')'), CheckToken::Word(_)) => true,
        (CheckToken::Word(_), CheckToken::Punct('(')) => false,
        (CheckToken::Punct(_), CheckToken::Punct(_)) => false,
        _ => true,
    }
}

/// Postgres `ALTER COLUMN ... TYPE` target spelling.
pub fn pg_alter_type_target(canonical: CanonicalType) -> String {
    match canonical {
        CanonicalType::Integer => "integer".to_string(),
        CanonicalType::SmallInt => "smallint".to_string(),
        CanonicalType::BigInt => "bigint".to_string(),
        CanonicalType::Double => "double precision".to_string(),
        CanonicalType::Decimal => "numeric".to_string(),
        CanonicalType::Boolean => "boolean".to_string(),
        CanonicalType::Json => "json".to_string(),
        CanonicalType::Jsonb => "jsonb".to_string(),
        CanonicalType::Text => "text".to_string(),
        CanonicalType::Varchar(None) => "varchar".to_string(),
        CanonicalType::Varchar(Some(n)) => format!("varchar({n})"),
        CanonicalType::Char(n) => format!("char({n})"),
        CanonicalType::Uuid => "uuid".to_string(),
        CanonicalType::DateTime | CanonicalType::Timestamp => "timestamp".to_string(),
        CanonicalType::TimestampTz => "timestamptz".to_string(),
        CanonicalType::Date => "date".to_string(),
        CanonicalType::Time => "time".to_string(),
        CanonicalType::Blob => "bytea".to_string(),
    }
}

/// The expression after `USING` in a Postgres `ALTER COLUMN ... TYPE`.
///
/// Postgres has no cast to `json` or `jsonb` from a number, boolean, date or
/// UUID, so those sources convert with `to_jsonb` / `to_json`, which store
/// each value as JSON. A text source (or a live type Ferro cannot read, `old`
/// is `None`) keeps the cast, which reads the stored text as JSON.
pub fn pg_alter_type_using(column: &str, old: Option<CanonicalType>, new: CanonicalType) -> String {
    use CanonicalType::*;
    let col = quote_ident(column);
    let reads_text = matches!(old, None | Some(Text | Varchar(_) | Char(_) | Json | Jsonb));
    match new {
        Jsonb if !reads_text => format!("to_jsonb({col})"),
        Json if !reads_text => format!("to_json({col})"),
        _ => format!("{col}::{}", pg_alter_type_target(new)),
    }
}

/// A `timestamp` ⇄ `timestamptz` change. Casting between them silently
/// reinterprets stored values under the session `TimeZone`, so auto-migrate
/// refuses it on Postgres (warn + skip) instead of executing it. `DateTime`
/// is the naive side (it lowers to the same `"timestamp"` token as `Timestamp`).
pub fn is_timestamp_tz_conversion(old: CanonicalType, new: CanonicalType) -> bool {
    use CanonicalType::*;
    matches!(
        (old, new),
        (Timestamp | DateTime, TimestampTz) | (TimestampTz, Timestamp | DateTime)
    )
}

/// The single-source warning for a refused `timestamp`⇄`timestamptz` auto-migrate
/// conversion on Postgres. Emitted identically by the IR emitter and the legacy
/// migrate planner so the shadow comparator sees matching plans.
pub fn timestamp_tz_conversion_warning(
    table: &str,
    column: &str,
    old_db_type: &str,
    new_target: &str,
    keep_db_type: &str,
) -> String {
    format!(
        "Column '{table}.{column}' is '{old_db_type}' in the database but the model maps \
         `datetime` to '{new_target}'. Ferro will not auto-convert it — a \
         timestamp/timestamptz cast reinterprets existing values under the \
         connection's timezone and can silently shift your data. To keep the column \
         as-is, annotate the field with db_type=\"{keep_db_type}\". To convert it \
         intentionally, use a reviewed migration (Alembic) with an explicit source \
         timezone."
    )
}

/// A storage conversion auto-migrate refuses to execute (warn + skip, never a
/// silent ALTER). Each variant is a cast that can reinterpret or destroy stored
/// values, so it is left to a reviewed migration. `TimestampTz` is the original
/// #154 case; `VarcharToTime` extends the same policy to the FF-B derived-type
/// change (times created by the old lowering as varchar).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RefusedConversion {
    /// `timestamp` ⇄ `timestamptz` (reinterprets under the session TimeZone).
    TimestampTz,
    /// live `varchar`/`text` → `time` (old lowering stored `datetime.time` as varchar).
    VarcharToTime,
}

/// Detect a refused conversion between two scalar canonical storages. A move
/// to or from a native enum type is no conversion: it is the planner's
/// [`ReportKind::EnumTypeMove`] ([`enum_type_move_report`]).
pub fn refused_scalar_conversion(
    old: CanonicalType,
    new: CanonicalType,
) -> Option<RefusedConversion> {
    use CanonicalType::*;
    if is_timestamp_tz_conversion(old, new) {
        return Some(RefusedConversion::TimestampTz);
    }
    if matches!((old, new), (Varchar(_) | Text, Time)) {
        return Some(RefusedConversion::VarcharToTime);
    }
    None
}

/// The single-source warning for any refused auto-migrate conversion. Emitted
/// identically by the IR emitter and the legacy migrate planner so the shadow
/// comparator sees matching plans. The `TimestampTz` arm returns the exact
/// legacy #154 text (already pinned by tests on both planner paths).
pub fn refused_conversion_warning(
    kind: RefusedConversion,
    table: &str,
    column: &str,
    old_db_type: &str,
    new_target: &str,
    keep_db_type: &str,
) -> Report {
    let text = match kind {
        RefusedConversion::TimestampTz => {
            timestamp_tz_conversion_warning(table, column, old_db_type, new_target, keep_db_type)
        }
        RefusedConversion::VarcharToTime => format!(
            "Column '{table}.{column}' is '{old_db_type}' in the database but the model maps \
             `datetime.time` to '{new_target}'. Ferro will not auto-convert it — stored text \
             that does not parse as a time would make the cast fail mid-migration. To keep \
             the column as-is, annotate the field with db_type=\"{keep_db_type}\". To convert \
             it intentionally, use a reviewed migration (Alembic) with an explicit \
             USING cast."
        ),
    };
    Report::new(
        ReportKind::RefusedConversion,
        Subject::column(table, column),
        text,
    )
}

/// The `db_type` token that stores a string field in a column of the
/// text family `canonical` already is, or `None` for any other storage: a
/// `varchar(N)` keeps its own token, and an unbounded `varchar` or `text`
/// is `text` (the vocabulary has no unbounded `varchar`; widening to `text`
/// keeps every value). [`enum_type_move_report`] offers it as the way to
/// keep a column a model moves to a native enum type.
pub fn string_storage_token(canonical: CanonicalType) -> Option<String> {
    match canonical {
        CanonicalType::Varchar(Some(n)) => Some(format!("varchar({n})")),
        CanonicalType::Varchar(None) | CanonicalType::Text => Some("text".to_string()),
        _ => None,
    }
}

/// SQLite declared-type string for a canonical type (parity-pinned; matches
/// what [`apply_canonical_type_for`] renders on SQLite — SQLAlchemy-compatible
/// spellings since FF-B B5).
pub fn sqlite_declared_type(canonical: CanonicalType) -> String {
    match canonical {
        CanonicalType::Integer => "integer".to_string(),
        CanonicalType::SmallInt => "smallint".to_string(),
        CanonicalType::BigInt => "bigint".to_string(),
        CanonicalType::Double => "double".to_string(),
        CanonicalType::Decimal => "NUMERIC".to_string(),
        CanonicalType::Boolean => "boolean".to_string(),
        // Jsonb is unreachable on SQLite (lowered at the token seam); the arm
        // keeps the match exhaustive and matches apply_canonical_type_for.
        CanonicalType::Json | CanonicalType::Jsonb => "JSON".to_string(),
        CanonicalType::Text => "text".to_string(),
        CanonicalType::Varchar(None) => "varchar".to_string(),
        CanonicalType::Varchar(Some(n)) => format!("varchar({n})"),
        CanonicalType::Char(n) => format!("char({n})"),
        CanonicalType::Uuid => "CHAR(32)".to_string(),
        CanonicalType::DateTime | CanonicalType::Timestamp | CanonicalType::TimestampTz => {
            "DATETIME".to_string()
        }
        CanonicalType::Date => "DATE".to_string(),
        CanonicalType::Time => "TIME".to_string(),
        CanonicalType::Blob => "blob".to_string(),
    }
}

/// The column type the create pass writes for `col` on SQLite: the one
/// storage decision ([`resolve_column_storage`]) in SQLite's spelling
/// ([`sqlite_declared_type`]), an enum's `varchar(<longest label>)` included.
///
/// # Errors
/// A column whose storage does not resolve.
pub fn sqlite_column_type(col: &SchemaColumn) -> Result<String, String> {
    match resolve_column_storage(col, Dialect::Sqlite)? {
        ResolvedStorage::Scalar(canonical) => Ok(sqlite_declared_type(canonical)),
        ResolvedStorage::PgEnum { .. } => Err(format!(
            "column '{}' resolves to a native enum type on SQLite; this is a ferro bug, \
             please file an issue",
            col.name
        )),
    }
}

/// Whether a live SQLite column declared `type_name` holds the name the
/// create pass writes for `col`, the IR the live read gives it
/// ([`sqlite_column_type`]): the same name in any case, with or without a
/// length, which SQLite does not enforce (`INTEGER`, `VARCHAR(8)`). Any other
/// name (`json_text`, `char(5)`, `boolean`, none at all) reads back as a
/// token that does not spell it, and the live read keeps it as a fact.
pub fn sqlite_holds_written_type(type_name: &str, col: &SchemaColumn) -> bool {
    let base = |name: &str| {
        name.split('(')
            .next()
            .unwrap_or_default()
            .trim()
            .to_ascii_lowercase()
    };
    sqlite_column_type(col).is_ok_and(|written| base(&written) == base(type_name))
}

/// Quote a SQL identifier for Postgres/SQLite DDL.
pub fn quote_ident(ident: &str) -> String {
    format!("\"{}\"", ident.replace('"', "\"\""))
}

/// Map an `on_delete` action string to sea-query [`ForeignKeyAction`].
pub fn fk_action_from_str(on_delete: Option<&str>) -> ForeignKeyAction {
    match on_delete.unwrap_or("CASCADE").to_uppercase().as_str() {
        "RESTRICT" => ForeignKeyAction::Restrict,
        "SET NULL" => ForeignKeyAction::SetNull,
        "SET DEFAULT" => ForeignKeyAction::SetDefault,
        "NO ACTION" => ForeignKeyAction::NoAction,
        _ => ForeignKeyAction::Cascade,
    }
}

pub fn fk_action_sql(action: ForeignKeyAction) -> &'static str {
    match action {
        ForeignKeyAction::Restrict => "RESTRICT",
        ForeignKeyAction::SetNull => "SET NULL",
        ForeignKeyAction::SetDefault => "SET DEFAULT",
        ForeignKeyAction::NoAction => "NO ACTION",
        ForeignKeyAction::Cascade => "CASCADE",
    }
}

/// Convert a JSON-schema scalar default into a sea-query literal.
pub fn literal_default_value(default: &serde_json::Value) -> Option<sea_query::Value> {
    match default {
        serde_json::Value::Bool(value) => Some((*value).into()),
        serde_json::Value::Number(value) => value
            .as_i64()
            .map(sea_query::Value::from)
            .or_else(|| value.as_f64().map(sea_query::Value::from)),
        serde_json::Value::String(value) => Some(value.clone().into()),
        _ => None,
    }
}

/// DEFAULT right-hand side for a JSON object/array backfill, or [`None`] when
/// the value is not a container or the resolved storage is not json/jsonb.
///
/// Postgres spells `'<json>'::jsonb` or `'<json>'::json` from the storage
/// token. SQLite has no json/jsonb types: `'<json>'` with no cast. Object and
/// array on any other storage stay non-renderable (the add-column emitter
/// then falls through to [`literal_default_value`] and refuses).
pub fn render_json_backfill_default(
    default: &serde_json::Value,
    storage: &ResolvedStorage,
    dialect: Dialect,
) -> Option<String> {
    if !matches!(
        default,
        serde_json::Value::Object(_) | serde_json::Value::Array(_)
    ) {
        return None;
    }
    let json_token = match storage {
        ResolvedStorage::Scalar(CanonicalType::Json) => "json",
        ResolvedStorage::Scalar(CanonicalType::Jsonb) => "jsonb",
        _ => return None,
    };
    let body = default.to_string().replace('\'', "''");
    Some(match dialect {
        Dialect::Postgres => format!("'{body}'::{json_token}"),
        Dialect::Sqlite => format!("'{body}'"),
    })
}

// ---------------------------------------------------------------------------
// Plan reports (ADR-0050, ADR-0049): what the planner, the renderer and the
// reconciliation pass tell their reader that is not a change they make. One
// vocabulary for every emitter, so a reader acts on the kind and never on the
// sentence. Every `*_warning` builder in this crate returns one; the text is
// the sentence each has always printed.
// ---------------------------------------------------------------------------

/// One thing a plan, a rendering or a pass tells its reader that is not a
/// change it makes. `text` is the sentence printed for a person; `kind` and
/// `subject` are what a program reads. `recurs` says it describes a standing
/// condition of the live database that holds on every run until someone
/// acts, so a caller says it every time (the "always" channel).
///
/// On the wire it also carries `blocks` ([`Report::blocks`]), so a reader in
/// another language acts on the one decision and never re-derives it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Report {
    /// What is reported.
    pub kind: ReportKind,
    /// What it is about.
    pub subject: Subject,
    /// The sentence, exactly as printed.
    pub text: String,
    /// It holds on every run until someone acts, and is said every time.
    pub recurs: bool,
}

impl Report {
    fn new(kind: ReportKind, subject: Subject, text: String) -> Self {
        Self {
            kind,
            subject,
            text,
            recurs: false,
        }
    }

    fn recurring(kind: ReportKind, subject: Subject, text: String) -> Self {
        Self {
            recurs: true,
            ..Self::new(kind, subject, text)
        }
    }

    /// Whether this report stands in for an op that renders no statement: a
    /// rendering that only reports one of these leaves its change undone, so
    /// an emitter that writes a reviewed file refuses it rather than leave it
    /// out. A planner or pass report never blocks, and neither does the
    /// row-security skip on a new SQLite table, whose table is created.
    pub fn blocks(&self) -> bool {
        matches!(
            self.kind,
            ReportKind::RefusedConversion
                | ReportKind::SqliteInPlace { .. }
                | ReportKind::PrimaryKeyKept
                | ReportKind::EnumTypeMove
        )
    }
}

impl serde::Serialize for Report {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeStruct;
        let mut out = serializer.serialize_struct("Report", 5)?;
        out.serialize_field("kind", &self.kind)?;
        out.serialize_field("subject", &self.subject)?;
        out.serialize_field("text", &self.text)?;
        out.serialize_field("recurs", &self.recurs)?;
        out.serialize_field("blocks", &self.blocks())?;
        out.end()
    }
}

impl std::fmt::Display for Report {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.text)
    }
}

/// What a [`Report`] is about.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
#[serde(tag = "scope", rename_all = "snake_case")]
pub enum Subject {
    /// The modelset as a whole (two tables claiming one old name, the tables a
    /// role is forced under).
    Modelset,
    /// One table.
    Table {
        /// The table.
        table: String,
    },
    /// One column.
    Column {
        /// Its table.
        table: String,
        /// The column.
        column: String,
    },
    /// One enum type.
    EnumType {
        /// The type.
        type_name: String,
    },
}

impl Subject {
    /// [`Subject::Table`].
    pub fn table(table: &str) -> Self {
        Subject::Table {
            table: table.to_string(),
        }
    }

    /// [`Subject::Column`].
    pub fn column(table: &str, column: &str) -> Self {
        Subject::Column {
            table: table.to_string(),
            column: column.to_string(),
        }
    }

    /// [`Subject::EnumType`].
    pub fn enum_type(type_name: &str) -> Self {
        Subject::EnumType {
            type_name: type_name.to_string(),
        }
    }
}

/// The kind of a [`Report`]: the planner's, the renderer's, then the
/// reconciliation pass's own. Serializes as its name, or `{name: fields}`.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub enum ReportKind {
    // -- the planner's ----------------------------------------------------
    /// A declared rename hint that cannot be meant (ADR-0032): nothing is
    /// renamed.
    HintRefused(HintError),
    /// Live ferro-owned checks the model no longer declares (ADR-0013),
    /// answered by the plan's drop of each.
    LeftoverChecks {
        /// The checks, in live order.
        names: Vec<String>,
    },
    /// Live labels of an enum type the model no longer declares (ADR-0011:
    /// warn, never act).
    ExtraEnumLabels {
        /// The labels, in live order.
        labels: Vec<String>,
    },
    /// A foreign key that drifts from the model under a name ferro does not
    /// own, left untouched.
    ForeignFkDrift {
        /// The foreign-key column.
        column: String,
        /// The live constraint's name.
        name: String,
    },
    /// Row security the live table carries that the model no longer asks
    /// for (the declaration, or `force`), left in place (#413).
    DroppedRowSecurity,
    /// Live policies ferro does not own; never touched.
    ForeignPolicies {
        /// The policies.
        names: Vec<String>,
    },
    /// A raw policy body ferro cannot verify, left as it is (ADR-0019).
    UnverifiablePolicy {
        /// The policy.
        name: String,
    },
    /// A raw policy rebuilt for its metadata, whose live body the rebuild
    /// replaced.
    PolicyBodyReplaced {
        /// The policy.
        name: String,
    },
    /// What `migrate_destructive` tore down on a table.
    RowSecurityTeardown {
        /// The policies dropped.
        names: Vec<String>,
    },
    /// Live ferro-owned policies the model no longer declares, left in place.
    ExtraPolicies {
        /// The policies.
        names: Vec<String>,
    },
    /// A live server default ferro did not leave (a *foreign default*,
    /// ADR-0027 as amended), left in place by a plan that removes nothing.
    ForeignDefault {
        /// The default as the catalog holds it, a literal's display cast
        /// folded (`''`, `datetime('now')`).
        was: String,
    },
    /// A live plain (or `VIRTUAL`) column the model declares stored
    /// generated, left in place by a plan that drops no data: replacing it
    /// drops the values it holds.
    PlainColumnKept,
    // -- the renderer's ---------------------------------------------------
    /// A storage conversion that could reinterpret or destroy stored values,
    /// not executed.
    RefusedConversion,
    /// A change SQLite cannot make to an existing table in place: it needs a
    /// table rebuild, which only a generated migration writes.
    SqliteInPlace {
        /// The change.
        what: InPlaceChange,
    },
    /// A table's declared primary key differs from its live one, and no emitter
    /// changes a primary key in place.
    PrimaryKeyKept,
    /// A column moves to or from a native Postgres enum type, which no
    /// statement converts in place: the recipe a migration follows instead.
    EnumTypeMove,
    /// Row security a table declares and the database does not apply: SQLite
    /// has none, or the create pass met the table already there.
    RowSecuritySkipped,
    // -- the reconciliation pass's ----------------------------------------
    /// A live table rename hint a pass that does not reconcile leaves
    /// pending.
    PendingTableRename,
    /// A SQLite column whose rows still hold a label the model renamed.
    StrandedLabelRename,
    /// The migrating role is itself bound by the `FORCE` policies it
    /// maintains.
    RowSecurityUnderMigrator,
    /// The pass waited for another run's lock.
    RunLockWait,
    /// A DDL statement timed out waiting for its lock and is retried.
    DdlLockRetry,
}

/// The in-place change a [`ReportKind::SqliteInPlace`] names.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
pub enum InPlaceChange {
    /// Add a foreign key to an existing column, or with an added `NOT NULL`
    /// column.
    AddForeignKey,
    /// Change a foreign key's action or target.
    RebuildForeignKey,
    /// Drop a foreign key from a column the table keeps.
    DropForeignKey,
    /// Add a check constraint.
    AddCheck,
    /// Change a check constraint's body.
    RebuildCheck,
    /// Drop a check constraint.
    DropCheck,
    /// Rename a table constraint.
    RenameConstraint,
    /// Change a column's type.
    AlterColumnType,
    /// Change a column's nullability.
    AlterColumnNullability,
    /// Drop a column's server default.
    DropDefault,
    /// Change a generated column's expression.
    AlterGeneratedExpression,
    /// Turn a generated column into a plain one.
    DropGeneratedExpression,
    /// Add a generated column, or turn a plain column into one.
    AddGeneratedColumn,
    /// Drop a column the table's foreign key or a table check names.
    DropColumn,
}

/// [`ReportKind::ForeignDefault`]: `table.column` has the server default
/// `was` in the database, which the model does not declare (ferro persists
/// none, ADR-0027), and a plan that removes nothing leaves it. The sentence
/// names the fix on `dialect`: `migrate_destructive`, or the statement by
/// hand, on Postgres; a table rebuild on SQLite, which has no `ALTER COLUMN
/// … DROP DEFAULT`. It holds until someone acts, so it recurs.
pub fn foreign_default_warning(table: &str, column: &str, was: &str, dialect: Dialect) -> Report {
    let fix = match dialect {
        Dialect::Postgres => format!(
            "connect(..., migrate_destructive=True) drops it, or run ALTER TABLE {} ALTER \
             COLUMN {} DROP DEFAULT",
            quote_ident(table),
            quote_ident(column)
        ),
        Dialect::Sqlite => SQLITE_DROP_DEFAULT_FIX.to_string(),
    };
    Report::recurring(
        ReportKind::ForeignDefault {
            was: was.to_string(),
        },
        Subject::column(table, column),
        format!(
            "{table}.{column} has default {was} in the database, none declared; it is left \
             in place: {fix}."
        ),
    )
}

/// [`ReportKind::PlainColumnKept`]: `table.column` is a plain column in the
/// database and stored generated in the model, and a plan that drops no data
/// leaves it. Every insert then leaves the column out, which a `NOT NULL`
/// column refuses. The sentence names the fix on `dialect`:
/// `migrate_destructive` or a migration on Postgres; a migration on SQLite,
/// whose pass never rebuilds. It holds until someone acts, so it recurs.
pub fn plain_column_kept_warning(table: &str, column: &str, dialect: Dialect) -> Report {
    let fix = match dialect {
        Dialect::Postgres => {
            "connect(..., migrate_destructive=True) replaces it, or `ferro migrate new` \
             writes the change"
        }
        Dialect::Sqlite => "`ferro migrate new` replaces it by rebuilding the table",
    };
    Report::recurring(
        ReportKind::PlainColumnKept,
        Subject::column(table, column),
        format!(
            "{table}.{column} is a plain column in the database and generated in the model; \
             replacing it drops its values, so it is left in place, and an insert that \
             leaves it out fails while it is NOT NULL: {fix}."
        ),
    )
}

/// What drops a column's server default on SQLite, which has no `ALTER
/// COLUMN … DROP DEFAULT`: a rebuild of its table, which no emitter plans
/// from a declaration (a migration between two snapshots never meets a
/// default the snapshots do not hold).
const SQLITE_DROP_DEFAULT_FIX: &str = "SQLite cannot drop a column default in place, so \
     rebuild the table without it: write the rebuild as a hand-written SQL step \
     (ferro migrate new <name> --sql-step drop_default), or run it once on the database \
     (CREATE TABLE a copy without the DEFAULT, copy the rows across, drop the table, \
     rename the copy)";

/// [`ReportKind::SqliteInPlace`] for dropping the server default `was` of
/// `table.column` on SQLite: the reconciliation pass, which never rebuilds a
/// table (ADR-0014), says so and names the rebuild that does it.
pub fn sqlite_drop_default_report(table: &str, column: &str, was: &str) -> Report {
    Report::new(
        ReportKind::SqliteInPlace {
            what: InPlaceChange::DropDefault,
        },
        Subject::column(table, column),
        format!(
            "{table}.{column} has default {was} in the database, none declared, and it stays: \
             {SQLITE_DROP_DEFAULT_FIX}."
        ),
    )
}

/// The fix every [`ReportKind::SqliteInPlace`] warning but the drop-default
/// one ends with. The pass refuses a database with migration records, so its
/// reader's database is untracked, where `ferro migrate new` alone writes the
/// models as they are now and `ferro migrate baseline` then refuses the very
/// difference: the fix is a rebuild by hand, or adopting migrations at what
/// the database holds first.
fn sqlite_in_place_fix() -> &'static str {
    "To make this change, rebuild the table by hand (create it under a new name as the \
     models declare it, copy the rows, drop the old table, rename the new one); or, if the \
     models can be put back to what the database holds, adopt migrations there (`ferro \
     migrate new`, then `ferro migrate baseline`) and generate this change as the next \
     migration."
}

/// [`ReportKind::SqliteInPlace`] on `subject`: `what_differs` (the sentence
/// saying what differs and that SQLite cannot change it in place), then
/// [`sqlite_in_place_fix`].
pub fn sqlite_in_place_report(
    what: InPlaceChange,
    subject: Subject,
    what_differs: String,
) -> Report {
    Report::new(
        ReportKind::SqliteInPlace { what },
        subject,
        format!("{what_differs} {}", sqlite_in_place_fix()),
    )
}

/// [`ReportKind::ForeignFkDrift`]: the foreign key on `table.column` drifts
/// from the model (`live` and `declared` are each its `(referenced table,
/// ON DELETE action)`), but the live constraint `name` is not ferro-owned, so
/// it is left untouched — and never silently.
pub fn foreign_fk_drift_warning(
    table: &str,
    column: &str,
    name: &str,
    live: (&str, &str),
    declared: (&str, &str),
) -> Report {
    Report::new(
        ReportKind::ForeignFkDrift {
            column: column.to_string(),
            name: name.to_string(),
        },
        Subject::column(table, column),
        format!(
            "Foreign key on '{}.{}' drifts from the model (live: REFERENCES {} \
             ON DELETE {}; declared: REFERENCES {} ON DELETE {}), but the live \
             constraint '{}' is not ferro-owned, so it is left untouched. \
             Migrate it manually or with Alembic.",
            table, column, live.0, live.1, declared.0, declared.1, name,
        ),
    )
}

/// [`ReportKind::EnumTypeMove`]: `table.column` moves to or from a native
/// Postgres enum type (`mood: Mood` becomes `mood: str`, or back). No
/// statement converts it in place, so no emitter does: the generator refuses
/// with this text, and the reconciliation pass and the Alembic bridge report
/// or refuse with the same words (AGENTS.md § I-6: the refusal names its
/// recipe). The sentence holds on every emitter: it says what no statement
/// does, and names the migration that does it.
///
/// `keep` is a `db_type` token on a move *to* a native enum type from a
/// text column (`str` → `Mood`, [`string_storage_token`]): the field keeps
/// its values in a text column by declaring it (`db_type="text"`), and the
/// text names that fix too. A move from an enum type has no such fix
/// (`None`).
pub fn enum_type_move_report(table: &str, column: &str, keep: Option<&str>) -> Report {
    let mut text = format!(
        "\"{table}\".\"{column}\" moves to or from a native enum type, which no statement \
         converts in place: add a column of the new type, copy the values across in a data \
         step (ferro migrate new --data-step …), then drop the old column"
    );
    if let Some(keep) = keep {
        text.push_str(&format!(
            "; or keep the values in a text column by declaring the field with \
             db_type=\"{keep}\""
        ));
    }
    Report::new(
        ReportKind::EnumTypeMove,
        Subject::column(table, column),
        text,
    )
}

/// [`ReportKind::PrimaryKeyKept`]: `table` declares primary key `declared`
/// and holds `live`.
pub fn primary_key_kept_warning(table: &str, declared: &[String], live: &[String]) -> Report {
    Report::new(
        ReportKind::PrimaryKeyKept,
        Subject::table(table),
        format!(
            "Table '{}' declares primary key ({}) but its primary key is ({}). A \
             primary key cannot be changed in place, so the live key remains; \
             generate a reviewed migration with `ferro migrate new`.",
            table,
            declared.join(", "),
            live.join(", "),
        ),
    )
}

/// [`ReportKind::PrimaryKeyKept`]: the primary-key column `table.column`
/// changes type, which no strategy runs in place, so it keeps its type; `recipe`
/// is the primary-key recipe that makes the change.
pub fn primary_key_type_kept_warning(table: &str, column: &str, recipe: &str) -> Report {
    Report::new(
        ReportKind::PrimaryKeyKept,
        Subject::column(table, column),
        format!(
            "column \"{table}\".\"{column}\" is in the primary key and changes type, which \
             no strategy runs in place, so it keeps its type; {recipe}"
        ),
    )
}

/// Whether `model` is a many-to-many's join table: its model is named for its
/// table, where a model class is named for itself.
pub fn is_join_table(model: &SchemaModel) -> bool {
    model.model_name == model.table_name
}

/// The declaration that says table `table` was called `old`: a model's
/// `__ferro_renamed_from__`, or for a join table the `renamed_from` of the
/// `ManyToMany` naming it.
fn table_hint_declared(table: &str, old: &str, join_table: bool) -> String {
    if join_table {
        format!("join table \"{table}\" declares ManyToMany(renamed_from=\"{old}\")")
    } else {
        format!("table \"{table}\" declares __ferro_renamed_from__ = \"{old}\"")
    }
}

/// The pass's warning for a live table hint on a pass that does not
/// reconcile (`connect(auto_migrate=True)`, `create_tables()`): `model`'s
/// table is neither renamed from `old` nor created beside its old self, nor
/// is any new table in `waiting` that references it, and the two strategies
/// that rename it are named. It holds until one of them renames the table, so
/// it recurs.
pub fn pending_table_rename_warning(model: &SchemaModel, old: &str, waiting: &[String]) -> Report {
    let new = &model.table_name;
    let waiting = match waiting {
        [] => String::new(),
        tables => {
            let quoted: Vec<String> = tables.iter().map(|t| format!("\"{t}\"")).collect();
            format!(", nor {}, which reference it", and_list(&quoted))
        }
    };
    Report::recurring(
        ReportKind::PendingTableRename,
        Subject::table(new),
        format!(
            "{}, and the database holds \"{old}\" and no \"{new}\": \"{new}\" was not \
             created{waiting}. The rename runs under connect(..., migrate_updates=True) or in \
             a migration from ferro migrate new.",
            table_hint_declared(new, old, is_join_table(model))
        ),
    )
}

/// [`ReportKind::RunLockWait`]: the auto-migrate pass found the run lock held
/// and waits for it. `call` is the public call running the pass
/// (`connect(auto_migrate=…)`, `create_tables()`, `migrate()`). It is said
/// every time a pass waits, so it recurs.
pub fn run_lock_wait_warning(call: &str) -> Report {
    Report::recurring(
        ReportKind::RunLockWait,
        Subject::Modelset,
        format!(
            "{call} is waiting: another ferro migration run or auto-migrate pass holds the run \
             lock on this database. It goes on once that one finishes."
        ),
    )
}

/// [`ReportKind::DdlLockRetry`]: one attempt of the pass's unit on `subject`
/// (a table, or an enum type) timed out waiting for a lock and is retried;
/// `attempt` is the executor's line for it (`waiting for a lock on "author"
/// (attempt 1 of 10, retry in 1s)`). Said for every attempt, so it recurs.
pub fn ddl_lock_retry_warning(subject: Subject, attempt: &str) -> Report {
    let name = match &subject {
        Subject::Table { table } | Subject::Column { table, .. } => table.clone(),
        Subject::EnumType { type_name } => type_name.clone(),
        Subject::Modelset => String::new(),
    };
    Report::recurring(
        ReportKind::DdlLockRetry,
        subject,
        format!("migrating '{name}': {attempt}"),
    )
}

/// The report for a refused rename hint, on every emitter that plans without
/// refusing outright (the reconciliation pass, `drift`): the hint renames
/// nothing, on every run until the declaration changes.
pub fn hint_refusal_warning(refusal: &HintError) -> Report {
    let subject = match refusal {
        HintError::OldStillDeclared {
            table,
            field: Some(field),
            ..
        } => Subject::column(table, field),
        HintError::OldStillDeclared {
            table, field: None, ..
        }
        | HintError::Ambiguous {
            table: Some(table), ..
        } => Subject::table(table),
        HintError::Ambiguous { table: None, .. } => Subject::Modelset,
        HintError::LabelStillDeclared { type_name, .. }
        | HintError::AmbiguousLabel { type_name, .. } => Subject::enum_type(type_name),
    };
    Report::recurring(
        ReportKind::HintRefused(refusal.clone()),
        subject,
        format!("rename hint refused: {refusal}"),
    )
}

/// A declared rename hint that cannot be meant (ADR-0032). Every hint is
/// checked, live or inert: neither shape can be meant.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub enum HintError {
    /// The hint's old name is still declared: a field (`field`) or a model
    /// (`field` is `None`) cannot be renamed from one the models keep.
    OldStillDeclared {
        /// The table declaring the hint.
        table: String,
        /// The hinted column, or `None` for a table hint.
        field: Option<String>,
        /// The name the hint claims.
        old: String,
        /// Whether `table` is a join table, whose hint is the `renamed_from`
        /// of the `ManyToMany` naming it.
        #[serde(skip_serializing_if = "std::ops::Not::not")]
        join_table: bool,
    },
    /// Two declarations claim one old name: within `table` (two columns), or
    /// across the modelset (`table` is `None`, two tables).
    Ambiguous {
        /// The table whose columns claim it, or `None` for tables.
        table: Option<String>,
        /// The name they all claim.
        old: String,
        /// Every claimant, in declaration order: columns, or tables.
        claimants: Vec<String>,
        /// The claimants that are join tables, whose hint is the
        /// `renamed_from` of the `ManyToMany` naming them.
        #[serde(skip_serializing_if = "Vec::is_empty")]
        join_tables: Vec<String>,
    },
    /// A label rename hint whose old label the enum still declares: a label
    /// cannot be renamed from one the enum keeps.
    LabelStillDeclared {
        /// The enum class declaring the hint.
        enum_class: String,
        /// Its type name.
        type_name: String,
        /// The hinted label.
        new: String,
        /// The label the hint claims it was.
        old: String,
    },
    /// Two labels of one enum declare the same old label.
    AmbiguousLabel {
        /// The enum class declaring the hints.
        enum_class: String,
        /// Its type name.
        type_name: String,
        /// The label they all claim.
        old: String,
        /// Every claimant, in label order.
        claimants: Vec<String>,
    },
}

/// `"a"`, `"a" and "b"`, `"a", "b" and "c"`: the one list joiner, for every
/// refusal and warning that names several things.
pub fn and_list(names: &[String]) -> String {
    match names {
        [] => String::new(),
        [only] => only.clone(),
        [init @ .., last] => format!("{} and {last}", init.join(", ")),
    }
}

impl std::fmt::Display for HintError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            HintError::OldStillDeclared {
                table,
                field: Some(field),
                old,
                ..
            } => write!(
                f,
                "{table}.{field} declares renamed_from=\"{old}\", but {table} still declares \
                 \"{old}\": a field cannot be renamed from one the model keeps; delete the \
                 hint or the old field"
            ),
            HintError::OldStillDeclared {
                table,
                field: None,
                old,
                join_table,
            } => write!(
                f,
                "{}, but the models still declare table \"{old}\": delete the hint or {}",
                table_hint_declared(table, old, *join_table),
                if *join_table {
                    format!("the declaration of table \"{old}\"")
                } else {
                    "the old model".to_string()
                }
            ),
            HintError::Ambiguous {
                table: Some(table),
                old,
                claimants,
                ..
            } => {
                let fields: Vec<String> = claimants
                    .iter()
                    .map(|column| format!("{table}.{column}"))
                    .collect();
                write!(
                    f,
                    "{} all declare renamed_from=\"{old}\": one column becomes one column; \
                     keep the hint on the field \"{old}\" became",
                    and_list(&fields)
                )
            }
            HintError::Ambiguous {
                table: None,
                old,
                claimants,
                join_tables,
            } if !join_tables.is_empty() => {
                let declarations: Vec<String> = claimants
                    .iter()
                    .map(|t| table_hint_declared(t, old, join_tables.contains(t)))
                    .collect();
                write!(
                    f,
                    "{}: one table becomes one table; keep the hint on the table \"{old}\" \
                     became",
                    and_list(&declarations)
                )
            }
            HintError::Ambiguous {
                table: None,
                old,
                claimants,
                ..
            } => {
                let tables: Vec<String> = claimants.iter().map(|t| format!("\"{t}\"")).collect();
                write!(
                    f,
                    "tables {} all declare __ferro_renamed_from__ = \"{old}\": one table becomes \
                     one table; keep the hint on the model \"{old}\" became",
                    and_list(&tables)
                )
            }
            HintError::LabelStillDeclared {
                enum_class,
                type_name,
                new,
                old,
            } => write!(
                f,
                "enum {enum_class} (type \"{type_name}\") declares __ferro_renamed_labels__ \
                 {{\"{new}\": \"{old}\"}}, but {enum_class} still declares the label \"{old}\": a \
                 label cannot be renamed from one the enum keeps; delete the hint or the old \
                 member"
            ),
            HintError::AmbiguousLabel {
                enum_class,
                type_name,
                old,
                claimants,
            } => {
                let labels: Vec<String> = claimants.iter().map(|l| format!("\"{l}\"")).collect();
                write!(
                    f,
                    "enum {enum_class} (type \"{type_name}\") declares labels {} all renamed \
                     from \"{old}\": one label becomes one label; keep the hint on the label \
                     \"{old}\" became",
                    and_list(&labels)
                )
            }
        }
    }
}

impl std::error::Error for HintError {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn alter_type_using_converts_a_scalar_to_json_and_casts_the_rest() {
        use CanonicalType::*;
        let cases = [
            (Some(Integer), Jsonb, "to_jsonb(\"pet\")"),
            (Some(Integer), Json, "to_json(\"pet\")"),
            (Some(Boolean), Jsonb, "to_jsonb(\"pet\")"),
            (Some(Varchar(None)), Jsonb, "\"pet\"::jsonb"),
            (Some(Text), Jsonb, "\"pet\"::jsonb"),
            (Some(Char(5)), Jsonb, "\"pet\"::jsonb"),
            (Some(Json), Jsonb, "\"pet\"::jsonb"),
            (None, Jsonb, "\"pet\"::jsonb"),
            (Some(Integer), BigInt, "\"pet\"::bigint"),
        ];
        for (old, new, want) in cases {
            assert_eq!(
                pg_alter_type_using("pet", old, new),
                want,
                "{old:?} -> {new:?}"
            );
        }
    }

    // A plain check (no `compare`) renders the same on both dialects and
    // over any columns, so the plain-check tests below call these shims; the
    // `compare` tests call the renderers through `super::`.
    fn render_check_expr(expr: &ferro_schema_ir::CheckExpr) -> String {
        super::render_check_expr(expr, Dialect::Postgres, &[]).expect("a plain check renders")
    }

    fn render_table_check_body(check: &ferro_schema_ir::SchemaTableCheck) -> String {
        super::render_table_check_body(check, Dialect::Postgres, &[])
            .expect("a plain check renders")
    }

    fn declared_check_bodies(model: &ferro_schema_ir::SchemaModel) -> Vec<(String, String)> {
        super::declared_check_bodies(model, Dialect::Postgres).expect("plain checks render")
    }

    fn render_check_addition(
        table: &str,
        model: &ferro_schema_ir::SchemaModel,
        name: &str,
        dialect: Dialect,
        mode: ConstraintMode,
    ) -> Option<CheckEmission> {
        super::render_check_addition(table, model, name, dialect, mode)
            .expect("a plain check renders")
    }

    fn render_check_rebuild(
        table: &str,
        model: &ferro_schema_ir::SchemaModel,
        name: &str,
        dialect: Dialect,
        mode: ConstraintMode,
    ) -> Option<CheckRebuildEmission> {
        super::render_check_rebuild(table, model, name, dialect, mode)
            .expect("a plain check renders")
    }

    #[test]
    fn a_generated_expression_is_set_and_dropped_in_place_on_postgres() {
        assert_eq!(
            render_set_generated_expression(
                "transaction",
                "direction",
                "sign(CAST(\"amount_minor\" AS bigint))"
            ),
            "ALTER TABLE \"transaction\" ALTER COLUMN \"direction\" SET EXPRESSION AS \
             (sign(CAST(\"amount_minor\" AS bigint)))"
        );
        assert_eq!(
            render_drop_generated_expression("transaction", "direction"),
            "ALTER TABLE \"transaction\" ALTER COLUMN \"direction\" DROP EXPRESSION"
        );
    }

    #[test]
    fn db_type_tokens_match_canonical_vocabulary() {
        assert_eq!(
            db_type_token_to_canonical("text", Dialect::Postgres),
            Some(CanonicalType::Text)
        );
        assert_eq!(
            db_type_token_to_canonical("varchar(40)", Dialect::Sqlite),
            Some(CanonicalType::Varchar(Some(40)))
        );
    }

    #[test]
    fn naming_helpers_match_i1_conventions() {
        assert_eq!(single_index_name("user", "email"), "idx_user_email");
        assert_eq!(single_unique_index_name("user", "email"), "uq_user_email");
        assert_eq!(db_check_constraint_name("user", "role"), "ck_user_role");
        assert_eq!(
            table_check_constraint_name("transfer", "at_most_one_outflow"),
            "ck_transfer_at_most_one_outflow"
        );
    }

    #[test]
    fn table_check_constraint_name_truncates_above_63() {
        let long_suffix = "a".repeat(70);
        let result = table_check_constraint_name("verylongtable", &long_suffix);
        assert_eq!(result.chars().count(), 63);
        assert!(result.ends_with("_ck"));
        assert_eq!(
            result,
            db_check_constraint_name("verylongtable", &long_suffix),
            "table and column checks share the truncation rule"
        );
    }

    #[test]
    fn json_object_backfill_spells_storage_token() {
        let empty = serde_json::json!({});
        let jsonb = ResolvedStorage::Scalar(CanonicalType::Jsonb);
        let json = ResolvedStorage::Scalar(CanonicalType::Json);
        let text = ResolvedStorage::Scalar(CanonicalType::Text);
        assert_eq!(
            render_json_backfill_default(&empty, &jsonb, Dialect::Postgres).as_deref(),
            Some("'{}'::jsonb")
        );
        assert_eq!(
            render_json_backfill_default(&empty, &json, Dialect::Postgres).as_deref(),
            Some("'{}'::json")
        );
        assert_eq!(
            render_json_backfill_default(&empty, &json, Dialect::Sqlite).as_deref(),
            Some("'{}'")
        );
        assert_eq!(
            render_json_backfill_default(&empty, &text, Dialect::Postgres),
            None
        );
        assert_eq!(
            render_json_backfill_default(&serde_json::json!([]), &jsonb, Dialect::Postgres)
                .as_deref(),
            Some("'[]'::jsonb")
        );
        assert_eq!(
            render_json_backfill_default(&serde_json::json!("draft"), &jsonb, Dialect::Postgres),
            None
        );
    }

    fn transfer_at_most_one_outflow_check() -> ferro_schema_ir::SchemaTableCheck {
        use ferro_schema_ir::CheckExpr;
        ferro_schema_ir::SchemaTableCheck {
            name: "ck_transfer_at_most_one_outflow".to_string(),
            predicate: CheckExpr::Or {
                left: Box::new(CheckExpr::IsNull {
                    column: "outflow_transaction_id".to_string(),
                }),
                right: Box::new(CheckExpr::IsNull {
                    column: "outflow_activity_id".to_string(),
                }),
            },
        }
    }

    fn transfer_model_with_checks(
        table_checks: Vec<ferro_schema_ir::SchemaTableCheck>,
        checks: Vec<ferro_schema_ir::SchemaCheck>,
    ) -> ferro_schema_ir::SchemaModel {
        ferro_schema_ir::SchemaModel {
            renamed_from: None,
            model_name: "transfer".to_string(),
            table_name: "transfer".to_string(),
            columns: Vec::new(),
            foreign_keys: Vec::new(),
            indexes: Vec::new(),
            uniques: Vec::new(),
            checks,
            table_checks,
            row_security: None,
        }
    }

    fn account_role_column_check() -> ferro_schema_ir::SchemaCheck {
        ferro_schema_ir::SchemaCheck {
            name: "ck_transfer_kind".to_string(),
            column: "kind".to_string(),
            values: vec!["'in'".to_string(), "'out'".to_string()],
        }
    }

    #[test]
    fn missing_check_names_reports_declared_names_absent_live() {
        let model = transfer_model_with_checks(
            vec![transfer_at_most_one_outflow_check()],
            vec![account_role_column_check()],
        );
        assert_eq!(
            missing_check_names(
                &declared_check_names(&model),
                &["ck_transfer_kind".to_string()]
            ),
            vec!["ck_transfer_at_most_one_outflow".to_string()],
            "table checks come first, and a live name is never re-added"
        );
        assert!(
            missing_check_names(
                &declared_check_names(&model),
                &[
                    "ck_transfer_at_most_one_outflow".to_string(),
                    "ck_transfer_kind".to_string(),
                ],
            )
            .is_empty(),
            "a reconciled table replans to nothing"
        );
    }

    #[test]
    fn missing_check_names_ignores_user_owned_live_constraints() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        assert_eq!(
            missing_check_names(
                &declared_check_names(&model),
                &["transfer_positive_amount".to_string()]
            ),
            vec!["ck_transfer_at_most_one_outflow".to_string()],
            "a user-owned live CHECK is not a counterpart for a declared ck_* name"
        );
    }

    #[test]
    fn render_check_addition_table_check_is_one_plain_alter_on_postgres() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let emission = render_check_addition(
            "transfer",
            &model,
            "ck_transfer_at_most_one_outflow",
            Dialect::Postgres,
            ConstraintMode::Plain,
        )
        .expect("declared table check must resolve");
        assert_eq!(
            emission.statement.as_deref(),
            Some(
                "ALTER TABLE \"transfer\" ADD CONSTRAINT \"ck_transfer_at_most_one_outflow\" \
                 CHECK ((\"outflow_transaction_id\" IS NULL) OR \
                 (\"outflow_activity_id\" IS NULL))"
            )
        );
        assert!(emission.warning.is_none());
    }

    #[test]
    fn render_check_addition_table_check_warns_and_skips_on_sqlite() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let emission = render_check_addition(
            "transfer",
            &model,
            "ck_transfer_at_most_one_outflow",
            Dialect::Sqlite,
            ConstraintMode::Plain,
        )
        .expect("declared table check must resolve");
        assert!(emission.statement.is_none(), "no SQLite ALTER");
        let warning = emission
            .warning
            .expect("SQLite must never skip silently")
            .text;
        assert!(
            warning.contains("ck_transfer_at_most_one_outflow"),
            "{warning}"
        );
        assert!(warning.ends_with(sqlite_in_place_fix()), "{warning}");
        assert!(!warning.contains("Alembic"), "{warning}");
    }

    #[test]
    fn render_check_addition_column_check_on_an_existing_column_warns_on_sqlite() {
        // The column already exists: SQLite cannot attach a constraint to it
        // without a table rebuild, so the inline fragment has nowhere to go.
        let check = account_role_column_check();
        let model = transfer_model_with_checks(vec![], vec![check]);
        let emission = render_check_addition(
            "transfer",
            &model,
            "ck_transfer_kind",
            Dialect::Sqlite,
            ConstraintMode::Plain,
        )
        .expect("declared column check must resolve");
        assert!(emission.statement.is_none(), "no SQLite ALTER");
        assert!(
            emission.inline.is_none(),
            "no column definition to carry it"
        );
        let warning = emission
            .warning
            .expect("SQLite must never skip silently")
            .text;
        assert!(warning.contains("ck_transfer_kind"), "{warning}");
        assert!(warning.ends_with(sqlite_in_place_fix()), "{warning}");
        assert!(!warning.contains("Alembic"), "{warning}");
    }

    // -----------------------------------------------------------------------
    // Staged constraints (#527; ADR-0043): `NOT VALID` is the one renderer in
    // a mode, the one token appended to the ADD.
    // -----------------------------------------------------------------------

    #[test]
    fn a_not_valid_table_check_is_the_plain_add_plus_the_one_token() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let name = "ck_transfer_at_most_one_outflow";
        let add = |mode| {
            render_check_addition("transfer", &model, name, Dialect::Postgres, mode)
                .and_then(|emission| emission.statement)
                .expect("declared")
        };
        assert_eq!(
            add(ConstraintMode::NotValid),
            format!("{} NOT VALID", add(ConstraintMode::Plain))
        );
    }

    #[test]
    fn a_not_valid_column_check_keeps_its_guard_and_adds_the_token_inside_it() {
        let check = account_role_column_check();
        let model = transfer_model_with_checks(vec![], vec![check.clone()]);
        let add = |mode| {
            render_check_addition(
                "transfer",
                &model,
                "ck_transfer_kind",
                Dialect::Postgres,
                mode,
            )
            .and_then(|emission| emission.statement)
            .expect("declared")
        };
        let plain = add(ConstraintMode::Plain);
        assert_eq!(
            add(ConstraintMode::NotValid),
            plain.replace(
                "CHECK (\"kind\" IN ('in', 'out'));",
                "CHECK (\"kind\" IN ('in', 'out')) NOT VALID;"
            )
        );
        assert_ne!(add(ConstraintMode::NotValid), plain);
        assert_eq!(
            Some(plain),
            render_db_check("transfer", &check, Dialect::Postgres, ConstraintMode::Plain).statement
        );
        // SQLite has no unvalidated constraint: the mode changes nothing.
        let sqlite = |mode| {
            render_check_addition(
                "transfer",
                &model,
                "ck_transfer_kind",
                Dialect::Sqlite,
                mode,
            )
            .and_then(|emission| emission.warning)
        };
        assert_eq!(
            sqlite(ConstraintMode::NotValid),
            sqlite(ConstraintMode::Plain)
        );
    }

    #[test]
    fn a_not_valid_check_rebuild_drops_then_adds_not_valid() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let rebuild = |mode| {
            render_check_rebuild(
                "transfer",
                &model,
                "ck_transfer_at_most_one_outflow",
                Dialect::Postgres,
                mode,
            )
            .expect("declared")
            .statements
        };
        let plain = rebuild(ConstraintMode::Plain);
        let staged = rebuild(ConstraintMode::NotValid);
        assert_eq!(staged[0], plain[0]);
        assert_eq!(staged[1], format!("{} NOT VALID", plain[1]));
    }

    #[test]
    fn dropping_a_constraint_is_one_statement_for_every_kind() {
        assert_eq!(
            render_drop_constraint("post", "fk_post_author_id_author"),
            "ALTER TABLE \"post\" DROP CONSTRAINT \"fk_post_author_id_author\""
        );
        assert_eq!(
            render_check_drop("post", "ck_post_x", Dialect::Postgres).statement,
            Some(render_drop_constraint("post", "ck_post_x"))
        );
    }

    #[test]
    fn a_concurrent_index_drop_differs_from_the_plain_one_by_the_one_token() {
        assert_eq!(
            render_drop_index_sql("uq_author_email", IndexMode::Plain),
            "DROP INDEX IF EXISTS \"uq_author_email\""
        );
        assert_eq!(
            render_drop_index_sql("uq_author_email", IndexMode::Concurrent),
            "DROP INDEX CONCURRENTLY IF EXISTS \"uq_author_email\""
        );
    }

    #[test]
    fn render_check_addition_returns_none_for_an_undeclared_name() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        assert!(
            render_check_addition(
                "transfer",
                &model,
                "ck_transfer_nope",
                Dialect::Postgres,
                ConstraintMode::Plain
            )
            .is_none()
        );
    }

    // -----------------------------------------------------------------------
    // Check-body drift (#344; ADR-0015): same live name, different body is a
    // rebuild. Catalog wrapping / quoting / whitespace is not drift.
    // -----------------------------------------------------------------------

    #[test]
    fn catalog_shaped_transfer_check_normalizes_equal_to_rendered_body() {
        let canonical = render_table_check_body(&transfer_at_most_one_outflow_check());
        // pg_get_constraintdef for the Transfer at-most-one-outflow shape:
        // CHECK prefix, extra wrapping parens, unquoted idents.
        let catalog = "CHECK (((outflow_transaction_id IS NULL) OR (outflow_activity_id IS NULL)))";
        assert_eq!(
            normalize_check_definition(catalog),
            normalize_check_definition(&canonical),
            "catalog noise must not look like a predicate change"
        );
        assert_ne!(
            catalog, canonical,
            "the pin is only meaningful if the raw strings actually differ"
        );
    }

    #[test]
    fn whitespace_and_quoting_only_is_not_drift() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let live = [(
            "ck_transfer_at_most_one_outflow".to_string(),
            "CHECK ( ( \"outflow_transaction_id\" IS NULL ) OR ( \"outflow_activity_id\" IS NULL ) )"
                .to_string(),
        )];
        assert!(
            drifted_check_names(&declared_check_bodies(&model), &live).is_empty(),
            "quoting and whitespace are catalog noise, not a rebuild"
        );
    }

    #[test]
    fn a_real_predicate_change_is_drift() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let live = [(
            "ck_transfer_at_most_one_outflow".to_string(),
            "CHECK ((\"outflow_transaction_id\" IS NULL) AND (\"outflow_activity_id\" IS NULL))"
                .to_string(),
        )];
        assert_eq!(
            drifted_check_names(&declared_check_bodies(&model), &live),
            vec!["ck_transfer_at_most_one_outflow".to_string()]
        );
    }

    #[test]
    fn drifted_check_names_skips_absent_live_and_undeclared_live() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        assert!(
            drifted_check_names(&declared_check_bodies(&model), &[]).is_empty(),
            "a missing name is an add, not a rebuild"
        );
        let leftover = [("ck_transfer_orphan".to_string(), "CHECK (true)".to_string())];
        assert!(
            drifted_check_names(&declared_check_bodies(&model), &leftover).is_empty(),
            "an undeclared live name is leftover handling, not a rebuild"
        );
    }

    // -----------------------------------------------------------------------
    // Validity is its own field (ADR-0043): `pg_get_constraintdef` appends
    // ` NOT VALID` to an unvalidated constraint's definition. That suffix is
    // the catalog's validity annotation, not part of the body, so the body
    // comparison never sees it; the validate op is decided from
    // `pg_constraint.convalidated`, not from this text.
    // -----------------------------------------------------------------------

    #[test]
    fn a_not_valid_suffix_is_not_body_drift() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let live = [(
            "ck_transfer_at_most_one_outflow".to_string(),
            "CHECK (((outflow_transaction_id IS NULL) OR (outflow_activity_id IS NULL))) NOT VALID"
                .to_string(),
        )];
        assert!(
            drifted_check_names(&declared_check_bodies(&model), &live).is_empty(),
            "an unvalidated check with the declared body is a validate, never a rebuild"
        );
        assert_eq!(
            normalize_check_definition("CHECK ((a > 0)) NOT VALID"),
            normalize_check_definition("CHECK ((a > 0))"),
        );
        assert_ne!(
            normalize_check_definition("NOT \"valid\""),
            normalize_check_definition(""),
            "a body negating a column named `valid` is a body, not the annotation"
        );
    }

    #[test]
    fn a_not_valid_check_whose_body_also_drifted_is_still_drift() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let live = [(
            "ck_transfer_at_most_one_outflow".to_string(),
            "CHECK (((outflow_transaction_id IS NULL) AND (outflow_activity_id IS NULL))) NOT VALID"
                .to_string(),
        )];
        assert_eq!(
            drifted_check_names(&declared_check_bodies(&model), &live),
            vec!["ck_transfer_at_most_one_outflow".to_string()]
        );
    }

    #[test]
    fn a_check_suffix_and_a_policy_short_name_read_back_through_their_naming_function() {
        assert_eq!(
            table_check_suffix("writer", "ck_writer_named"),
            Some("named")
        );
        assert_eq!(table_check_suffix("writer", "ck_author_named"), None);
        assert_eq!(row_policy_short_name("writer", "rls_writer_id"), Some("id"));
        assert_eq!(row_policy_short_name("writer", "uq_writer_id"), None);
    }

    #[test]
    fn the_five_rename_renderers_are_one_statement_each() {
        assert_eq!(
            render_rename_table("writer", "author"),
            "ALTER TABLE \"writer\" RENAME TO \"author\""
        );
        assert_eq!(
            render_rename_column("author", "name", "full_name"),
            "ALTER TABLE \"author\" RENAME COLUMN \"name\" TO \"full_name\""
        );
        assert_eq!(
            render_rename_index("idx_writer_name", "idx_author_full_name"),
            "ALTER INDEX \"idx_writer_name\" RENAME TO \"idx_author_full_name\""
        );
        assert_eq!(
            render_rename_constraint(
                "book",
                "fk_book_writer_id_writer",
                "fk_book_writer_id_author"
            ),
            "ALTER TABLE \"book\" RENAME CONSTRAINT \"fk_book_writer_id_writer\" TO \
             \"fk_book_writer_id_author\""
        );
        assert_eq!(
            render_rename_policy("author", "rls_writer_owner", "rls_author_owner"),
            "ALTER POLICY \"rls_writer_owner\" ON \"author\" RENAME TO \"rls_author_owner\""
        );
        // Identifiers are quoted by the one quoting rule.
        assert_eq!(
            render_rename_table("a\"b", "c"),
            "ALTER TABLE \"a\"\"b\" RENAME TO \"c\""
        );
    }

    #[test]
    fn render_validate_constraint_is_one_alter_table_statement() {
        assert_eq!(
            render_validate_constraint("post", "fk_post_author_id_author"),
            "ALTER TABLE \"post\" VALIDATE CONSTRAINT \"fk_post_author_id_author\""
        );
        assert_eq!(
            render_validate_constraint("t", "ck_t_x"),
            "ALTER TABLE \"t\" VALIDATE CONSTRAINT \"ck_t_x\""
        );
    }

    #[test]
    fn postgres_in_any_array_and_text_casts_are_not_drift() {
        let check = account_role_column_check();
        let canonical = render_check_body(&check);
        let catalog = "CHECK ((kind = ANY (ARRAY['in'::text, 'out'::text])))";
        assert_eq!(
            normalize_check_definition(catalog),
            normalize_check_definition(&canonical),
        );
    }

    #[test]
    fn column_check_label_change_is_drift() {
        let check = account_role_column_check();
        let model = transfer_model_with_checks(vec![], vec![check]);
        let live = [(
            "ck_transfer_kind".to_string(),
            "CHECK (\"kind\" IN ('in'))".to_string(),
        )];
        assert_eq!(
            drifted_check_names(&declared_check_bodies(&model), &live),
            vec!["ck_transfer_kind".to_string()]
        );
    }

    #[test]
    fn render_check_rebuild_is_drop_then_bare_add_on_postgres() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let emission = render_check_rebuild(
            "transfer",
            &model,
            "ck_transfer_at_most_one_outflow",
            Dialect::Postgres,
            ConstraintMode::Plain,
        )
        .expect("declared table check must resolve");
        assert_eq!(
            emission.statements,
            vec![
                "ALTER TABLE \"transfer\" DROP CONSTRAINT \"ck_transfer_at_most_one_outflow\""
                    .to_string(),
                "ALTER TABLE \"transfer\" ADD CONSTRAINT \"ck_transfer_at_most_one_outflow\" \
                 CHECK ((\"outflow_transaction_id\" IS NULL) OR \
                 (\"outflow_activity_id\" IS NULL))"
                    .to_string(),
            ]
        );
        assert!(emission.warning.is_none());
        assert!(
            !emission.statements.iter().any(|sql| sql.contains("DO $$")),
            "a rebuild must replace the body; the idempotent DO-block would no-op"
        );
    }

    #[test]
    fn render_check_rebuild_column_check_is_also_a_bare_add() {
        let check = account_role_column_check();
        let model = transfer_model_with_checks(vec![], vec![check]);
        let emission = render_check_rebuild(
            "transfer",
            &model,
            "ck_transfer_kind",
            Dialect::Postgres,
            ConstraintMode::Plain,
        )
        .expect("declared column check must resolve");
        assert_eq!(
            emission.statements,
            vec![
                "ALTER TABLE \"transfer\" DROP CONSTRAINT \"ck_transfer_kind\"".to_string(),
                "ALTER TABLE \"transfer\" ADD CONSTRAINT \"ck_transfer_kind\" \
                 CHECK (\"kind\" IN ('in', 'out'))"
                    .to_string(),
            ]
        );
    }

    #[test]
    fn render_check_rebuild_warns_and_skips_on_sqlite() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        let emission = render_check_rebuild(
            "transfer",
            &model,
            "ck_transfer_at_most_one_outflow",
            Dialect::Sqlite,
            ConstraintMode::Plain,
        )
        .expect("declared table check must resolve");
        assert!(emission.statements.is_empty(), "no SQLite ALTER");
        let warning = emission
            .warning
            .expect("SQLite must never skip silently")
            .text;
        assert!(
            warning.contains("ck_transfer_at_most_one_outflow"),
            "{warning}"
        );
        assert!(warning.ends_with(sqlite_in_place_fix()), "{warning}");
        assert!(!warning.contains("Alembic"), "{warning}");
    }

    #[test]
    fn render_check_rebuild_returns_none_for_an_undeclared_name() {
        let model = transfer_model_with_checks(vec![transfer_at_most_one_outflow_check()], vec![]);
        assert!(
            render_check_rebuild(
                "transfer",
                &model,
                "ck_transfer_nope",
                Dialect::Postgres,
                ConstraintMode::Plain
            )
            .is_none()
        );
    }

    // Leftover ferro-owned CHECKs (#345; ADR-0013): live name not in the
    // declared set. extra_check_names is a set-difference only — the
    // ferro_owned / ck_* filter is the caller's (migrate.rs / Alembic).

    #[test]
    fn extra_check_names_returns_undeclared_live_names_in_live_order() {
        let declared = vec![
            "ck_transfer_at_most_one_outflow".to_string(),
            "ck_transfer_kind".to_string(),
        ];
        let live = vec![
            "ck_transfer_orphan".to_string(),
            "ck_transfer_kind".to_string(),
            "ck_transfer_old".to_string(),
        ];
        assert_eq!(
            extra_check_names(&declared, &live),
            vec!["ck_transfer_orphan", "ck_transfer_old"]
        );
        assert!(extra_check_names(&declared, &declared).is_empty());
    }

    #[test]
    fn extra_check_names_is_a_set_difference_only() {
        let declared = vec!["ck_transfer_kind".to_string()];
        let live = vec![
            "ck_transfer_kind".to_string(),
            "transfer_positive_amount".to_string(),
        ];
        assert_eq!(
            extra_check_names(&declared, &live),
            vec!["transfer_positive_amount"],
            "prefix filtering is the caller's; this function does not drop non-ck_* names"
        );
        assert!(extra_check_names(&declared, &[]).is_empty());
    }

    #[test]
    fn extra_check_names_warning_is_pinned_and_names_every_leftover() {
        assert_eq!(
            extra_check_names_warning(
                "transfer",
                &[
                    "ck_transfer_orphan".to_string(),
                    "ck_transfer_kind".to_string(),
                ],
            ),
            Some(Report {
                kind: ReportKind::LeftoverChecks {
                    names: vec!["ck_transfer_orphan".into(), "ck_transfer_kind".into()],
                },
                subject: Subject::table("transfer"),
                text: "Table 'transfer' has CHECK constraint(s) 'ck_transfer_orphan', \
                       'ck_transfer_kind' that the model no longer declares. Leftover \
                       CHECKs keep rejecting rows the model now allows. They stay in \
                       place unless you pass migrate_destructive=True (Postgres) or \
                       drop them with a reviewed migration (`ferro migrate new`)."
                    .to_string(),
                recurs: false,
            })
        );
        assert_eq!(extra_check_names_warning("transfer", &[]), None);
    }

    #[test]
    fn render_check_drop_is_one_alter_on_postgres() {
        let emission = render_check_drop("transfer", "ck_transfer_orphan", Dialect::Postgres);
        assert_eq!(
            emission.statement.as_deref(),
            Some(r#"ALTER TABLE "transfer" DROP CONSTRAINT "ck_transfer_orphan""#)
        );
        assert!(emission.warning.is_none());
    }

    #[test]
    fn render_check_drop_warns_and_skips_on_sqlite() {
        let emission = render_check_drop("transfer", "ck_transfer_orphan", Dialect::Sqlite);
        assert!(emission.statement.is_none(), "no SQLite ALTER");
        let warning = emission
            .warning
            .expect("SQLite must never skip silently")
            .text;
        assert!(warning.contains("ck_transfer_orphan"), "{warning}");
        assert!(warning.ends_with(sqlite_in_place_fix()), "{warning}");
        assert!(!warning.contains("Alembic"), "{warning}");
    }

    #[test]
    fn render_check_expr_covers_cmp_in_and_like() {
        use ferro_schema_ir::{CheckCmpOp, CheckExpr, CheckOperand};
        assert_eq!(
            render_check_expr(&CheckExpr::Cmp {
                column: "amount".to_string(),
                op: CheckCmpOp::Ge,
                other: CheckOperand::Literal {
                    token: "0".to_string(),
                },
            }),
            "\"amount\" >= 0"
        );
        assert_eq!(
            render_check_expr(&CheckExpr::In {
                column: "status".to_string(),
                values: vec!["'draft'".to_string(), "'active'".to_string()],
            }),
            "\"status\" IN ('draft', 'active')"
        );
        assert_eq!(
            render_check_expr(&CheckExpr::Like {
                column: "code".to_string(),
                pattern: "'A%'".to_string(),
            }),
            "\"code\" LIKE 'A%'"
        );
        assert_eq!(
            render_check_expr(&CheckExpr::Not {
                child: Box::new(CheckExpr::IsNotNull {
                    column: "deleted_at".to_string(),
                }),
            }),
            "NOT (\"deleted_at\" IS NOT NULL)"
        );
    }

    #[test]
    fn a_check_compares_a_bigint_beside_a_float_as_postgres_does() {
        use ferro_schema_ir::{CheckCmpOp, CheckExpr, CheckOperand, ValueBinaryOp, ValueExpr};
        let columns = [
            col_with_db_type("a", "integer", None, Some("bigint")),
            col_with_db_type("x", "number", None, None),
        ];
        let render =
            |expr: &CheckExpr, dialect| super::render_check_expr(expr, dialect, &columns).unwrap();
        let cmp = |other| CheckExpr::Cmp {
            column: "a".to_string(),
            op: CheckCmpOp::Ne,
            other,
        };
        // A plain comparison is outside value parity: it renders as before
        // the value expressions, on both dialects, whatever its columns' types.
        let float_column = cmp(CheckOperand::Column {
            name: "x".to_string(),
        });
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            assert_eq!(render(&float_column, dialect), "\"a\" <> \"x\"");
        }
        for literal in ["9007199254740992.0", "0"] {
            let plain = cmp(CheckOperand::Literal {
                token: literal.to_string(),
            });
            for dialect in [Dialect::Sqlite, Dialect::Postgres] {
                assert_eq!(render(&plain, dialect), format!("\"a\" <> {literal}"));
            }
        }
        // A value expression's float literal is a double on Postgres.
        let compare = CheckExpr::Compare {
            left: ValueExpr::Binary {
                op: ValueBinaryOp::Add,
                left: Box::new(ValueExpr::Column {
                    name: "a".to_string(),
                }),
                right: Box::new(ValueExpr::Literal {
                    token: "0".to_string(),
                }),
            },
            op: CheckCmpOp::Ne,
            right: ValueExpr::Literal {
                token: "9007199254740992.0".to_string(),
            },
        };
        assert!(
            render(&compare, Dialect::Sqlite)
                .ends_with("ELSE (CAST((\"a\" + 0) AS real) <> 9007199254740992.0) END"),
            "{}",
            render(&compare, Dialect::Sqlite)
        );
        assert_eq!(
            render(&compare, Dialect::Postgres),
            "((\"a\" + 0) <> CAST(9007199254740992.0 AS double precision))"
        );
    }

    fn abs_amount_over_1000() -> ferro_schema_ir::CheckExpr {
        use ferro_schema_ir::{CheckCmpOp, CheckExpr, ValueExpr};
        CheckExpr::Compare {
            left: ValueExpr::Func {
                name: "abs".to_string(),
                args: vec![ValueExpr::Column {
                    name: "amount".to_string(),
                }],
            },
            op: CheckCmpOp::Gt,
            right: ValueExpr::Literal {
                token: "1000".to_string(),
            },
        }
    }

    #[test]
    fn a_check_comparing_value_expressions_renders_them_per_dialect() {
        let bigint = [col_with_db_type("amount", "integer", None, Some("bigint"))];
        assert_eq!(
            super::render_check_expr(&abs_amount_over_1000(), Dialect::Postgres, &bigint),
            Ok("(abs(\"amount\") > 1000)".to_string())
        );
        // `abs(-2**63)` raises on both; SQLite's guard names the step.
        let guarded = "CASE WHEN NOT (typeof(abs(\"amount\")) IN ('integer', 'null')) \
            THEN abs(-9223372036854775807 - 1) ELSE (abs(\"amount\") > 1000) END";
        assert_eq!(
            super::render_check_expr(&abs_amount_over_1000(), Dialect::Sqlite, &bigint),
            Ok(guarded.to_string())
        );
        // An `int` field is `integer` on Postgres, widened to 64 bits as a
        // generated column's expression is; SQLite computes at 64 bits.
        let int = [col_with_db_type("amount", "integer", None, None)];
        assert_eq!(
            super::render_check_expr(&abs_amount_over_1000(), Dialect::Postgres, &int),
            Ok("(abs(CAST(\"amount\" AS bigint)) > 1000)".to_string())
        );
        assert_eq!(
            super::render_check_expr(&abs_amount_over_1000(), Dialect::Sqlite, &int),
            Ok(guarded.to_string())
        );
    }

    #[test]
    fn a_sqlite_check_guards_each_comparison_computing_arithmetic() {
        use ferro_schema_ir::{CheckCmpOp, CheckExpr, ValueBinaryOp, ValueExpr};
        let column = |name: &str| {
            Box::new(ValueExpr::Column {
                name: name.to_string(),
            })
        };
        let sum_over_zero = |left: &str, right: &str| CheckExpr::Compare {
            left: ValueExpr::Binary {
                op: ValueBinaryOp::Add,
                left: column(left),
                right: column(right),
            },
            op: CheckCmpOp::Gt,
            right: ValueExpr::Literal {
                token: "0".to_string(),
            },
        };
        let expr = CheckExpr::Not {
            child: Box::new(CheckExpr::And {
                left: Box::new(sum_over_zero("x", "y")),
                right: Box::new(sum_over_zero("m", "n")),
            }),
        };
        let columns = [
            col_with_db_type("x", "number", None, None),
            col_with_db_type("y", "number", None, None),
            col_with_db_type("m", "integer", None, Some("bigint")),
            col_with_db_type("n", "integer", None, Some("bigint")),
        ];
        let body = "NOT ((((\"x\" + \"y\") > 0)) AND (((\"m\" + \"n\") > 0)))";
        assert_eq!(
            super::render_check_expr(&expr, Dialect::Postgres, &columns),
            Ok(body.to_string())
        );
        assert_eq!(
            super::render_check_expr(&expr, Dialect::Sqlite, &columns),
            Ok(
                "NOT ((CASE WHEN NOT ((abs((\"x\" + \"y\")) <= 1.7976931348623157e308 \
                OR abs(\"x\") > 1.7976931348623157e308 OR abs(\"y\") > 1.7976931348623157e308)) \
                THEN abs(-9223372036854775807 - 1) ELSE ((\"x\" + \"y\") > 0) END) \
                AND (CASE WHEN NOT (typeof((\"m\" + \"n\")) IN ('integer', 'null')) \
                THEN abs(-9223372036854775807 - 1) ELSE ((\"m\" + \"n\") > 0) END))"
                    .to_string()
            )
        );
        // A comparison with no step that can fail carries no terms.
        let float_abs = CheckExpr::Compare {
            left: ValueExpr::Func {
                name: "abs".to_string(),
                args: vec![*column("x")],
            },
            op: CheckCmpOp::Gt,
            right: ValueExpr::Literal {
                token: "1000".to_string(),
            },
        };
        assert_eq!(
            super::render_check_expr(&float_abs, Dialect::Sqlite, &columns),
            Ok("(abs(\"x\") > 1000)".to_string())
        );
    }

    #[test]
    fn a_compare_calling_an_unknown_function_does_not_render() {
        let mut expr = abs_amount_over_1000();
        if let ferro_schema_ir::CheckExpr::Compare { left, .. } = &mut expr {
            *left = ferro_schema_ir::ValueExpr::Func {
                name: "random".to_string(),
                args: Vec::new(),
            };
        }
        let rendered = super::render_check_expr(
            &ferro_schema_ir::CheckExpr::Not {
                child: Box::new(expr),
            },
            Dialect::Postgres,
            &[],
        );
        assert!(
            rendered
                .as_ref()
                .is_err_and(|e| e.contains("unknown value function 'random'")),
            "{rendered:?}"
        );
    }

    #[test]
    fn a_restored_check_keeps_the_catalog_body_verbatim() {
        assert_eq!(
            render_check_restore("card", "ck_card_legacy", "CHECK ((id > 0))"),
            "ALTER TABLE \"card\" ADD CONSTRAINT \"ck_card_legacy\" CHECK ((id > 0))"
        );
    }

    #[test]
    fn information_schema_to_db_type_token_maps_live_spellings() {
        assert_eq!(
            information_schema_to_db_type_token("INTEGER", None, Dialect::Sqlite),
            "int"
        );
        assert_eq!(
            information_schema_to_db_type_token("DATETIME", None, Dialect::Sqlite),
            "timestamp"
        );
        // The create pass declares a SQLite float column `double`; it reads
        // back as the token it was created from, not as text.
        assert_eq!(
            information_schema_to_db_type_token("double", None, Dialect::Sqlite),
            "double"
        );
        assert_eq!(
            information_schema_to_db_type_token("character varying", Some(40), Dialect::Postgres),
            "varchar(40)"
        );
        // Intentional flip (#263, ADR-0004): live jsonb no longer collapses
        // to json on Postgres — introspection is honest per storage token.
        assert_eq!(
            information_schema_to_db_type_token("jsonb", None, Dialect::Postgres),
            "jsonb"
        );
        assert_eq!(
            information_schema_to_db_type_token("json", None, Dialect::Postgres),
            "json"
        );
        // SQLite has no jsonb storage of its own — lowering normalizes it.
        assert_eq!(
            information_schema_to_db_type_token("jsonb", None, Dialect::Sqlite),
            "json"
        );
        assert_eq!(
            information_schema_to_db_type_token("boolean", None, Dialect::Sqlite),
            "int"
        );
        assert_eq!(
            information_schema_to_db_type_token("boolean", None, Dialect::Postgres),
            "boolean"
        );
        assert_eq!(
            information_schema_to_db_type_token("BLOB", None, Dialect::Sqlite),
            "blob"
        );
        // SQLite reports a declared length verbatim and does not enforce it:
        // the length is not schema there, so every width reads as `varchar`
        // (#614). `CHAR(32)` is the uuid storage.
        for (live, token) in [
            ("VARCHAR(9)", "varchar"),
            ("varchar", "varchar"),
            ("CHAR(32)", "uuid"),
        ] {
            assert_eq!(
                information_schema_to_db_type_token(live, None, Dialect::Sqlite),
                token,
                "{live}"
            );
        }
    }

    #[test]
    fn binary_logical_type_resolves_to_blob() {
        assert_eq!(
            canonical_from_parts("binary", None, "", Dialect::Sqlite),
            Ok(CanonicalType::Blob)
        );
        assert_eq!(
            canonical_from_parts("binary", None, "", Dialect::Postgres),
            Ok(CanonicalType::Blob)
        );
    }

    fn drift_col(name: &str, db_type: &str) -> SchemaColumn {
        SchemaColumn {
            renamed_from: None,
            name: name.to_string(),
            logical_type: "unknown".to_string(),
            db_type: Some(db_type.to_string()),
            db_type_explicit: None,
            nullable: true,
            primary_key: false,
            autoincrement: false,
            unique: false,
            index: false,
            default: None,
            format: None,
            enum_values: None,
            enum_type_name: None,
            postgres_native_enum: false,
            enum_renamed_labels: Default::default(),
            enum_retired_labels: Default::default(),
            default_factory: None,
            retired: false,
            generated: None,
        }
    }

    /// Build a SchemaColumn for drift tests with explicit logical_type, format and db_type.
    fn col_with_db_type(
        name: &str,
        logical_type: &str,
        format: Option<&str>,
        db_type: Option<&str>,
    ) -> SchemaColumn {
        SchemaColumn {
            renamed_from: None,
            name: name.to_string(),
            logical_type: logical_type.to_string(),
            db_type: db_type.map(str::to_string),
            db_type_explicit: None,
            nullable: true,
            primary_key: false,
            autoincrement: false,
            unique: false,
            index: false,
            default: None,
            format: format.map(str::to_string),
            enum_values: None,
            enum_type_name: None,
            postgres_native_enum: false,
            enum_renamed_labels: Default::default(),
            enum_retired_labels: Default::default(),
            default_factory: None,
            retired: false,
            generated: None,
        }
    }

    #[test]
    fn uuid_model_does_not_drift_against_char32_live_on_sqlite() {
        // Live introspected `uuid_text` → db_type "uuid" → Char(32).
        let live = col_with_db_type("id", "string", Some("uuid"), Some("uuid"));
        // Model derived IR: logical_type "uuid" (Python SchemaIR compiler).
        let model = col_with_db_type("id", "uuid", None, None);
        assert!(!schema_columns_storage_drift(
            &live,
            &model,
            Dialect::Sqlite
        ));
    }

    /// Drift compares rendered storage, not tokens. A `datetime` field resolves
    /// to `TimestampTz` (token `timestamptz`) and a live SQLite `DATETIME`
    /// column decodes to token `timestamp`, but both store as `DATETIME`, so
    /// on SQLite nothing changed. On Postgres `timestamp` vs `timestamptz` are
    /// different storage and stay a change; `int` vs `bigint` is a change on
    /// both dialects.
    #[test]
    fn same_storage_columns_are_not_drift_and_different_storage_is() {
        let live_datetime = col_with_db_type(
            "seen",
            "unknown",
            None,
            Some(&information_schema_to_db_type_token(
                "DATETIME",
                None,
                Dialect::Sqlite,
            )),
        );
        let model = col_with_db_type("seen", "datetime", None, None);
        assert!(!schema_columns_storage_drift(
            &live_datetime,
            &model,
            Dialect::Sqlite
        ));

        let live_timestamp = col_with_db_type(
            "seen",
            "unknown",
            None,
            Some(&information_schema_to_db_type_token(
                "timestamp without time zone",
                None,
                Dialect::Postgres,
            )),
        );
        assert!(schema_columns_storage_drift(
            &live_timestamp,
            &model,
            Dialect::Postgres
        ));

        let int_col = col_with_db_type("n", "unknown", None, Some("int"));
        let bigint_col = col_with_db_type("n", "unknown", None, Some("bigint"));
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            assert!(
                schema_columns_storage_drift(&int_col, &bigint_col, dialect),
                "int -> bigint is a storage change ({dialect:?})"
            );
        }
    }

    /// An enum is created as `varchar(<longest label>)` on SQLite, which does
    /// not enforce the length: a live column of any width is the model's
    /// column (#517, #614).
    #[test]
    fn sqlite_enum_model_does_not_drift_against_its_own_varchar_live() {
        let mut model = col_with_db_type("status", "string", None, None);
        model.enum_values = Some(vec![
            serde_json::json!("draft"),
            serde_json::json!("published"),
        ]);
        for live in ["varchar(9)", "varchar(4)", "VARCHAR"] {
            let live = col_with_db_type(
                "status",
                "unknown",
                None,
                Some(&information_schema_to_db_type_token(
                    live,
                    None,
                    Dialect::Sqlite,
                )),
            );
            assert!(!schema_columns_storage_drift(
                &live,
                &model,
                Dialect::Sqlite
            ));
        }
    }

    /// On SQLite a declared length is not schema (ADR-0034): two types that
    /// differ only in the length of `varchar(n)` or `char(n)` are one
    /// column. A different type name is still a change, and Postgres, which
    /// enforces the length, still sees it.
    #[test]
    fn a_declared_length_is_not_a_storage_change_on_sqlite() {
        let changes = |old: &str, new: &str, dialect| {
            schema_columns_storage_drift(&drift_col("c", old), &drift_col("c", new), dialect)
        };
        for (old, new, change) in [
            ("varchar(8)", "varchar", false),
            ("varchar(8)", "varchar(11)", false),
            ("char(10)", "char(12)", false),
            ("varchar", "text", true),
            ("int", "bigint", true),
        ] {
            assert_eq!(changes(old, new, Dialect::Sqlite), change, "{old} / {new}");
            assert_eq!(changes(new, old, Dialect::Sqlite), change, "{new} / {old}");
        }
        assert!(changes("varchar(8)", "varchar(11)", Dialect::Postgres));
    }

    /// Since FF-B B2, `datetime.time` fields store as `time` on both dialects
    /// (resolving the #141 asymmetry the other way): a live varchar column
    /// from the old lowering now reads as drift — and the conversion is
    /// REFUSED at emission (`RefusedConversion::VarcharToTime`), never a
    /// silent ALTER. A live `time` column does not drift.
    #[test]
    fn time_model_drifts_against_legacy_varchar_live_and_matches_time_live() {
        let live_varchar = col_with_db_type("start_time", "string", None, Some("varchar"));
        let model = col_with_db_type("start_time", "time", None, None);
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            assert!(
                schema_columns_storage_drift(&live_varchar, &model, dialect),
                "legacy varchar-stored time must surface as drift ({dialect:?})"
            );
        }
        let live_time = col_with_db_type("start_time", "unknown", None, Some("time"));
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            assert!(
                !schema_columns_storage_drift(&live_time, &model, dialect),
                "a live time column matches a time model ({dialect:?})"
            );
        }
    }

    #[test]
    fn datetime_and_timestamp_are_storage_equivalent_on_sqlite() {
        // On SQLite, "timestamp" token → DateTime and "timestamptz" token → DateTime;
        // canonical_to_db_type_token maps DateTime → "timestamp" in both cases, so
        // the token comparison merges them. (On Postgres these give distinct canonicals.)
        let a = col_with_db_type("ts", "string", None, Some("timestamp"));
        let b = col_with_db_type("ts", "string", None, Some("timestamptz"));
        assert!(!schema_columns_storage_drift(&a, &b, Dialect::Sqlite));
        // Cross-check: same tokens DO differ on Postgres (Timestamp vs TimestampTz).
        assert!(schema_columns_storage_drift(&a, &b, Dialect::Postgres));
    }

    #[test]
    fn db_type_token_to_canonical_resolves_blob() {
        assert_eq!(
            db_type_token_to_canonical("blob", Dialect::Sqlite),
            Some(CanonicalType::Blob)
        );
        assert_eq!(
            db_type_token_to_canonical("blob", Dialect::Postgres),
            Some(CanonicalType::Blob)
        );
    }

    /// The token a live SQLite BLOB normalizes to resolves to `Blob` (#165).
    #[test]
    fn live_sqlite_blob_resolves_to_blob() {
        let token = information_schema_to_db_type_token("BLOB", None, Dialect::Sqlite);
        assert_eq!(
            db_type_token_to_canonical(&token, Dialect::Sqlite),
            Some(CanonicalType::Blob)
        );
    }

    /// A live BLOB column must NOT drift against a `binary` (bytes) model column,
    /// while a genuine text↔blob difference still drifts. (#165)
    #[test]
    fn blob_model_does_not_drift_against_live_blob_on_sqlite() {
        // Live column: introspected via the real normalizer, logical_type "unknown".
        let live_token = information_schema_to_db_type_token("BLOB", None, Dialect::Sqlite);
        let live = col_with_db_type("data", "unknown", None, Some(&live_token));
        // Model column: Python SchemaIR compiler emits logical_type "binary", db_type None.
        let model = col_with_db_type("data", "binary", None, None);
        assert!(
            !schema_columns_storage_drift(&live, &model, Dialect::Sqlite),
            "a live BLOB column must not read as drifted against a bytes model"
        );

        // Genuine diff preserved: a live TEXT column vs the same bytes model DOES drift.
        let live_text = col_with_db_type("data", "unknown", None, Some("text"));
        assert!(
            schema_columns_storage_drift(&live_text, &model, Dialect::Sqlite),
            "a real text→blob difference must still be detected"
        );
    }

    #[test]
    fn schema_columns_storage_drift_compares_canonical_storage() {
        let old = drift_col("meta", "json");
        let new = drift_col("meta", "json");
        assert!(!schema_columns_storage_drift(&old, &new, Dialect::Postgres));

        let old = drift_col("meta", "jsonb");
        let new = drift_col("meta", "json");
        assert!(schema_columns_storage_drift(&old, &new, Dialect::Postgres));

        let old = drift_col("total", "numeric");
        let new = drift_col("total", "double");
        assert!(schema_columns_storage_drift(&old, &new, Dialect::Postgres));

        let old = drift_col("count", "varchar");
        let new = drift_col("count", "int");
        assert!(schema_columns_storage_drift(&old, &new, Dialect::Sqlite));
        assert!(schema_columns_storage_drift(&old, &new, Dialect::Postgres));

        let old = drift_col("created_at", "timestamp");
        let new = drift_col("created_at", "timestamptz");
        assert!(schema_columns_storage_drift(&old, &new, Dialect::Postgres));
    }

    #[test]
    fn canonical_to_db_type_token_roundtrips_core_tokens() {
        assert_eq!(
            canonical_to_db_type_token(CanonicalType::Integer, Dialect::Postgres),
            "int"
        );
        assert_eq!(
            canonical_to_db_type_token(CanonicalType::Char(32), Dialect::Sqlite),
            "uuid"
        );
        assert_eq!(
            canonical_to_db_type_token(CanonicalType::Char(10), Dialect::Sqlite),
            "char(10)"
        );
        assert_eq!(
            canonical_to_db_type_token(CanonicalType::TimestampTz, Dialect::Postgres),
            "timestamptz"
        );
        assert_eq!(
            canonical_to_db_type_token(CanonicalType::DateTime, Dialect::Postgres),
            "timestamp"
        );
        assert_eq!(
            canonical_to_db_type_token(CanonicalType::Char(32), Dialect::Postgres),
            "char(32)"
        );
    }

    #[test]
    fn canonical_from_parts_matches_schema_column_path() {
        // db_type wins
        assert_eq!(
            canonical_from_parts("string", None, "bigint", Dialect::Postgres),
            Ok(CanonicalType::BigInt)
        );
        // domain logical_type tokens
        assert_eq!(
            canonical_from_parts("datetime", None, "", Dialect::Postgres),
            Ok(CanonicalType::TimestampTz)
        );
        assert_eq!(
            canonical_from_parts("integer", None, "", Dialect::Sqlite),
            Ok(CanonicalType::Integer)
        );
        // unknown is an error (CREATE path maps this to Varchar at its call site)
        assert!(canonical_from_parts("mystery", None, "", Dialect::Postgres).is_err());
    }

    #[test]
    fn logical_canonical_from_schema_column_ignores_explicit_db_type() {
        let col = SchemaColumn {
            renamed_from: None,
            name: "external_id".to_string(),
            logical_type: "uuid".to_string(),
            db_type: Some("text".to_string()),
            db_type_explicit: Some(true),
            nullable: false,
            primary_key: false,
            autoincrement: false,
            unique: false,
            index: false,
            default: None,
            format: Some("uuid".to_string()),
            enum_values: None,
            enum_type_name: None,
            postgres_native_enum: false,
            enum_renamed_labels: Default::default(),
            enum_retired_labels: Default::default(),
            default_factory: None,
            retired: false,
            generated: None,
        };
        assert_eq!(
            logical_canonical_from_schema_column(&col, Dialect::Postgres),
            Ok(CanonicalType::Uuid)
        );
        assert_eq!(
            canonical_from_schema_column(&col, Dialect::Postgres),
            Ok(CanonicalType::Text)
        );
    }

    #[test]
    fn logical_canonical_from_schema_column_errors_on_unknown() {
        let col = SchemaColumn {
            renamed_from: None,
            name: "mystery".to_string(),
            logical_type: "bogus".to_string(),
            db_type: None,
            db_type_explicit: None,
            nullable: true,
            primary_key: false,
            autoincrement: false,
            unique: false,
            index: false,
            default: None,
            format: None,
            enum_values: None,
            enum_type_name: None,
            postgres_native_enum: false,
            enum_renamed_labels: Default::default(),
            enum_retired_labels: Default::default(),
            default_factory: None,
            retired: false,
            generated: None,
        };
        assert!(logical_canonical_from_schema_column(&col, Dialect::Postgres).is_err());
    }

    #[test]
    fn timestamp_tz_conversion_warning_names_column_db_type_and_alembic() {
        let w = timestamp_tz_conversion_warning(
            "event",
            "occurred_at",
            "timestamp",
            "timestamptz",
            "timestamp",
        );
        let col = w.find("event.occurred_at").expect("names the column");
        let dbt = w.find("db_type").expect("names db_type");
        let alembic = w.find("Alembic").expect("names Alembic");
        assert!(
            col < dbt && dbt < alembic,
            "tokens must appear in order: {w}"
        );
    }

    #[test]
    fn is_timestamp_tz_conversion_matches_only_the_reinterpreting_pair() {
        use CanonicalType::*;
        // The reinterpreting pair, both directions (DateTime is the naive alias).
        assert!(is_timestamp_tz_conversion(Timestamp, TimestampTz));
        assert!(is_timestamp_tz_conversion(TimestampTz, Timestamp));
        assert!(is_timestamp_tz_conversion(DateTime, TimestampTz));
        assert!(is_timestamp_tz_conversion(TimestampTz, DateTime));
        // Not a tz reinterpretation.
        assert!(!is_timestamp_tz_conversion(Integer, BigInt));
        assert!(!is_timestamp_tz_conversion(Varchar(None), Integer));
        assert!(!is_timestamp_tz_conversion(Timestamp, Timestamp));
        assert!(!is_timestamp_tz_conversion(TimestampTz, TimestampTz));
        assert!(!is_timestamp_tz_conversion(Date, TimestampTz));
        assert!(!is_timestamp_tz_conversion(Timestamp, Date));
    }

    fn sample_check() -> ferro_schema_ir::SchemaCheck {
        ferro_schema_ir::SchemaCheck {
            name: "ck_account_role".to_string(),
            column: "role".to_string(),
            values: vec!["'admin'".to_string(), "'user'".to_string()],
        }
    }

    #[test]
    fn render_db_check_postgres_is_idempotent_and_wraps_the_bare_alter() {
        let e = render_db_check(
            "account",
            &sample_check(),
            Dialect::Postgres,
            ConstraintMode::Plain,
        );
        // The idempotent guard: only ADD CONSTRAINT when pg_constraint lacks it,
        // so a re-run against an already-migrated schema is a no-op (G6, #176).
        assert_eq!(
            e.statement.as_deref(),
            Some(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint \
                 WHERE conname = 'ck_account_role' AND conrelid = '\"account\"'::regclass) THEN \
                 ALTER TABLE \"account\" ADD CONSTRAINT \"ck_account_role\" \
                 CHECK (\"role\" IN ('admin', 'user')); END IF; END $$"
            )
        );
        assert!(e.warning.is_none());
        // The CHECK body is embedded byte-identically (cross-emitter parity).
        assert!(
            e.statement
                .as_deref()
                .unwrap()
                .contains(&render_check_body(&sample_check()))
        );
    }

    #[test]
    fn render_db_check_postgres_has_no_inline_fragment() {
        let e = render_db_check(
            "account",
            &sample_check(),
            Dialect::Postgres,
            ConstraintMode::Plain,
        );
        assert!(e.inline.is_none(), "Postgres keeps the post-create ALTER");
    }

    #[test]
    fn render_db_check_sqlite_renders_the_named_inline_column_constraint() {
        let e = render_db_check(
            "account",
            &sample_check(),
            Dialect::Sqlite,
            ConstraintMode::Plain,
        );
        assert!(e.statement.is_none(), "SQLite has no ADD CONSTRAINT");
        assert!(e.warning.is_none(), "the constraint is emitted, not elided");
        assert_eq!(
            e.inline.as_deref(),
            Some("CONSTRAINT \"ck_account_role\" CHECK (\"role\" IN ('admin', 'user'))")
        );
        // The CHECK body is the one shared renderer (I-1).
        assert!(
            e.inline
                .as_deref()
                .unwrap()
                .contains(&render_check_body(&sample_check()))
        );
    }

    #[test]
    fn render_sqlite_add_column_references_renders_the_column_reference_clause() {
        let fk = ferro_schema_ir::SchemaForeignKey {
            renamed_from: None,
            column: "author_id".to_string(),
            to_table: "author".to_string(),
            to_column: "id".to_string(),
            on_delete: Some("CASCADE".to_string()),
            name: Some("fk_book_author_id_author".to_string()),
        };
        assert_eq!(
            render_sqlite_add_column_references(&fk),
            "REFERENCES \"author\"(\"id\") ON DELETE CASCADE"
        );
        // A missing on_delete defaults to CASCADE, as on the create path.
        let defaulted = ferro_schema_ir::SchemaForeignKey {
            on_delete: None,
            ..fk.clone()
        };
        assert_eq!(
            render_sqlite_add_column_references(&defaulted),
            "REFERENCES \"author\"(\"id\") ON DELETE CASCADE"
        );
        let set_null = ferro_schema_ir::SchemaForeignKey {
            on_delete: Some("SET NULL".to_string()),
            ..fk
        };
        assert_eq!(
            render_sqlite_add_column_references(&set_null),
            "REFERENCES \"author\"(\"id\") ON DELETE SET NULL"
        );
    }

    #[test]
    fn fk_name_matches_i1_convention() {
        assert_eq!(
            fk_name("account", "org_id", "organization"),
            "fk_account_org_id_organization"
        );
    }

    #[test]
    fn fk_name_guards_identifiers_over_63_chars() {
        let table = "a".repeat(30);
        let col = "b".repeat(30);
        let to = "c".repeat(30);
        let raw = format!("fk_{table}_{col}_{to}");
        let name = fk_name(&table, &col, &to);
        assert_eq!(name.chars().count(), 63);
        assert_eq!(
            name,
            format!("{}_fk", raw.chars().take(60).collect::<String>())
        );
    }

    #[test]
    fn every_name_builder_cuts_a_multi_byte_name_to_63_bytes() {
        // Postgres cuts an identifier at 63 BYTES: this column's index name is
        // 60 characters and 67 bytes, so a character-counted guard left it for
        // the server to cut, and every pass planned the index again.
        let col = "größenänderungsüberprüfungsübertragungsfähigkeit";
        let named = [
            (single_index_name("messung", col), "_idx", "idx"),
            (single_unique_index_name("messung", col), "_uq", "uq"),
            (composite_index_name("messung", &[col, "x"]), "_idx", "idx"),
            (
                composite_unique_index_name("messung", &[col, "x"]),
                "_uq",
                "uq",
            ),
            (fk_name("messung", col, "account"), "_fk", "fk"),
            (db_check_constraint_name("messung", col), "_ck", "ck"),
            (table_check_constraint_name("messung", col), "_ck", "ck"),
        ];
        for (name, suffix, prefix) in named {
            assert!(name.len() <= 63, "{} bytes: {name}", name.len());
            let stem = name.strip_suffix(suffix).expect("ends with its suffix");
            // The stem is whole characters of the uncut name, as long as fits.
            assert!(
                format!("{prefix}_messung_{col}").starts_with(stem),
                "{name}"
            );
            assert!(name.len() > 63 - "ü".len(), "{name} cut too short");
        }
        // A long multi-byte table never splits a character either.
        let name = fk_name(&"é".repeat(70), "col", "other");
        assert!(name.len() <= 63 && name.ends_with("_fk"));
    }

    #[test]
    fn single_index_name_guards_identifiers_over_63_chars() {
        // Short names unchanged (pinned above in naming_helpers_match_i1_conventions).
        assert_eq!(single_index_name("user", "email"), "idx_user_email");
        let table = "t".repeat(40);
        let col = "c".repeat(30);
        let raw = format!("idx_{table}_{col}");
        let name = single_index_name(&table, &col);
        assert_eq!(name.chars().count(), 63);
        assert_eq!(
            name,
            format!("{}_idx", raw.chars().take(59).collect::<String>())
        );
    }

    fn enum_col(
        name: &str,
        type_name: Option<&str>,
        values: Vec<serde_json::Value>,
    ) -> SchemaColumn {
        SchemaColumn {
            enum_values: Some(values),
            enum_type_name: type_name.map(str::to_string),
            ..col_with_db_type(name, "string", None, None)
        }
    }

    #[test]
    fn resolve_column_storage_explicit_db_type_wins_over_enum() {
        let mut col = enum_col("role", Some("role"), vec![serde_json::json!("admin")]);
        col.db_type = Some("text".to_string());
        col.db_type_explicit = Some(true);
        assert_eq!(
            resolve_column_storage(&col, Dialect::Postgres),
            Ok(ResolvedStorage::Scalar(CanonicalType::Text))
        );
        // A NON-explicit db_type (e.g. a token back-filled by an adapter from
        // the old varchar lowering) must NOT mask enum resolution.
        col.db_type = Some("varchar".to_string());
        col.db_type_explicit = None;
        assert!(matches!(
            resolve_column_storage(&col, Dialect::Postgres),
            Ok(ResolvedStorage::PgEnum { .. })
        ));
    }

    #[test]
    fn resolve_column_storage_enum_is_native_pg_type() {
        let col = enum_col(
            "status",
            Some("status"),
            vec![serde_json::json!("draft"), serde_json::json!("active")],
        );
        assert_eq!(
            resolve_column_storage(&col, Dialect::Postgres),
            Ok(ResolvedStorage::PgEnum {
                type_name: "status".to_string(),
                labels: vec!["draft".to_string(), "active".to_string()],
            })
        );
    }

    #[test]
    fn resolve_column_storage_enum_type_name_falls_back_to_column_name() {
        let col = enum_col("status", None, vec![serde_json::json!("draft")]);
        match resolve_column_storage(&col, Dialect::Postgres) {
            Ok(ResolvedStorage::PgEnum { type_name, .. }) => assert_eq!(type_name, "status"),
            other => panic!("expected PgEnum, got {other:?}"),
        }
    }

    #[test]
    fn resolve_column_storage_int_enum_labels_are_stringified() {
        // Pinned by the already-shipped bridge behavior
        // (test_standard_enum_generates_with_name: labels {"1","2","3"}).
        let col = enum_col(
            "priority",
            Some("priority"),
            vec![
                serde_json::json!(1),
                serde_json::json!(2),
                serde_json::json!(3),
            ],
        );
        match resolve_column_storage(&col, Dialect::Postgres) {
            Ok(ResolvedStorage::PgEnum { labels, .. }) => {
                assert_eq!(labels, vec!["1", "2", "3"]);
            }
            other => panic!("expected PgEnum, got {other:?}"),
        }
    }

    #[test]
    fn resolve_column_storage_enum_on_sqlite_is_varchar_max_label_len() {
        // Byte-matches what SQLAlchemy renders for sa.Enum on SQLite:
        // VARCHAR(<longest label length>).
        let col = enum_col(
            "status",
            Some("status"),
            vec![serde_json::json!("draft"), serde_json::json!("archived")],
        );
        assert_eq!(
            resolve_column_storage(&col, Dialect::Sqlite),
            Ok(ResolvedStorage::Scalar(CanonicalType::Varchar(Some(8))))
        );
    }

    #[test]
    fn resolve_column_storage_scalars_follow_canonical_from_parts() {
        let dt = col_with_db_type("created_at", "datetime", Some("date-time"), None);
        assert_eq!(
            resolve_column_storage(&dt, Dialect::Postgres),
            Ok(ResolvedStorage::Scalar(CanonicalType::TimestampTz))
        );
        let unknown = col_with_db_type("x", "mystery", None, None);
        assert!(resolve_column_storage(&unknown, Dialect::Postgres).is_err());
    }

    #[test]
    fn time_logical_type_resolves_to_time_on_both_dialects() {
        // FF-B B2 (D3): `datetime.time` fields store as `time`, resolving the
        // #141 asymmetry (previously Varchar so the consume side agreed with
        // the old varchar-emitting create path).
        assert_eq!(
            canonical_from_parts("time", None, "", Dialect::Sqlite),
            Ok(CanonicalType::Time)
        );
        assert_eq!(
            canonical_from_parts("time", None, "", Dialect::Postgres),
            Ok(CanonicalType::Time)
        );
    }

    #[test]
    fn render_pg_enum_create_type_is_idempotent_and_pinned() {
        let sql =
            render_pg_enum_create_type("status", &["draft".to_string(), "active".to_string()]);
        assert_eq!(
            sql,
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_type t \
             JOIN pg_namespace n ON n.oid = t.typnamespace \
             WHERE t.typname = 'status' AND n.nspname = current_schema()) THEN \
             CREATE TYPE \"status\" AS ENUM ('draft', 'active'); \
             END IF; END $$"
        );
    }

    #[test]
    fn missing_enum_labels_returns_additions_in_declared_order() {
        let declared = vec!["plaid".to_string(), "mx".to_string(), "teller".to_string()];
        let live = vec!["plaid".to_string()];
        assert_eq!(missing_enum_labels(&declared, &live), vec!["mx", "teller"]);
    }

    #[test]
    fn missing_enum_labels_empty_when_live_covers_declared() {
        let declared = vec!["plaid".to_string()];
        let live = vec!["plaid".to_string(), "legacy".to_string()];
        assert!(missing_enum_labels(&declared, &live).is_empty());
    }

    #[test]
    fn extra_enum_labels_returns_undeclared_live_labels_in_live_order() {
        let declared = vec!["plaid".to_string()];
        let live = vec!["legacy".to_string(), "plaid".to_string(), "old".to_string()];
        assert_eq!(extra_enum_labels(&declared, &live), vec!["legacy", "old"]);
        assert!(extra_enum_labels(&live, &live).is_empty());
    }

    #[test]
    fn extra_enum_labels_warning_is_pinned_and_names_the_exit() {
        assert_eq!(
            extra_enum_labels_warning("provider", &["legacy".to_string()]),
            Some(Report {
                kind: ReportKind::ExtraEnumLabels {
                    labels: vec!["legacy".into()],
                },
                subject: Subject::enum_type("provider"),
                text: "Enum type 'provider' has label(s) 'legacy' that the model no longer \
                       declares. Label addition is append-only: ferro never removes enum \
                       labels (existing rows may still hold them). Remove or rename labels \
                       with a reviewed Alembic migration."
                    .to_string(),
                recurs: false,
            })
        );
        assert_eq!(extra_enum_labels_warning("provider", &[]), None);
    }

    #[test]
    fn render_pg_enum_add_value_is_pinned_and_escapes() {
        assert_eq!(
            render_pg_enum_add_value("provider", "mx"),
            "ALTER TYPE \"provider\" ADD VALUE IF NOT EXISTS 'mx'"
        );
        assert_eq!(
            render_pg_enum_add_value("od'd", "it's"),
            "ALTER TYPE \"od'd\" ADD VALUE IF NOT EXISTS 'it''s'"
        );
        assert_eq!(
            render_pg_enum_add_value_at(
                "od'd",
                "it's",
                Some(&EnumLabelPosition::Before("l'e".into()))
            ),
            "ALTER TYPE \"od'd\" ADD VALUE IF NOT EXISTS 'it''s' BEFORE 'l''e'"
        );
        assert_eq!(
            render_pg_enum_add_value_at(
                "status",
                "gone",
                Some(&EnumLabelPosition::After("live".into()))
            ),
            "ALTER TYPE \"status\" ADD VALUE IF NOT EXISTS 'gone' AFTER 'live'"
        );
        assert_eq!(
            render_pg_enum_add_value_at("provider", "mx", None),
            render_pg_enum_add_value("provider", "mx")
        );
    }

    #[test]
    fn restored_labels_land_where_the_declaration_puts_them() {
        let labels = |l: &[&str]| l.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        let before = |l: &str| Some(EnumLabelPosition::Before(l.into()));
        let after = |l: &str| Some(EnumLabelPosition::After(l.into()));
        // A middle label goes back after the label before it.
        assert_eq!(
            positioned_missing_enum_labels(
                &labels(&["draft", "gone", "live"]),
                &labels(&["draft", "live"])
            ),
            vec![("gone".to_string(), after("draft"))]
        );
        // A first label has nothing before it: before the first label present.
        assert_eq!(
            positioned_missing_enum_labels(&labels(&["a", "b", "c"]), &labels(&["c"])),
            vec![
                ("a".to_string(), before("c")),
                ("b".to_string(), after("a"))
            ]
        );
        // Trailing labels each follow the one restored before them.
        assert_eq!(
            positioned_missing_enum_labels(&labels(&["a", "b", "c"]), &labels(&["a"])),
            vec![("b".to_string(), after("a")), ("c".to_string(), after("b"))]
        );
        // Nothing present to anchor to: appended.
        assert_eq!(
            positioned_missing_enum_labels(&labels(&["a"]), &[]),
            vec![("a".to_string(), None)]
        );
        assert!(positioned_missing_enum_labels(&labels(&["a"]), &labels(&["a"])).is_empty());
    }

    #[test]
    fn a_label_rename_the_rows_still_hold_is_probed_and_warned_naming_the_command() {
        assert_eq!(
            render_label_held_probe("order", "status", "canceled"),
            "SELECT 1 FROM \"order\" WHERE \"status\" = 'canceled' LIMIT 1"
        );
        assert_eq!(
            render_label_held_probe("o\"rder", "st", "it's"),
            "SELECT 1 FROM \"o\"\"rder\" WHERE \"st\" = 'it''s' LIMIT 1"
        );
        // A check lists a label as its SQL literal, never as a bare substring.
        let check = "CHECK (\"status\" IN ('paid', 'canceled'))";
        assert!(check_lists_label(check, "canceled"));
        assert!(!check_lists_label(check, "cancel"));
        assert!(!check_lists_label(check, "cancelled"));
        assert!(check_lists_label("CHECK (\"st\" IN ('it''s'))", "it's"));
        assert_eq!(
            stranded_label_rename_warning("order", "status", "canceled", "cancelled"),
            Report {
                kind: ReportKind::StrandedLabelRename,
                subject: Subject::column("order", "status"),
                text: "Column 'order.status' still holds the enum label 'canceled', which the \
                       model now declares as 'cancelled' (__ferro_renamed_labels__). SQLite \
                       keeps enum labels as text in the rows, and auto-migrate changes the \
                       schema, never the rows: they keep 'canceled', which the model no longer \
                       reads or writes. Generate the migration that relabels them with `ferro \
                       migrate new`."
                    .to_string(),
                recurs: true,
            }
        );
    }

    #[test]
    fn enum_label_and_type_renames_are_pinned_and_escape() {
        assert_eq!(
            render_pg_enum_rename_value("orderstatus", "canceled", "cancelled"),
            "ALTER TYPE \"orderstatus\" RENAME VALUE 'canceled' TO 'cancelled'"
        );
        assert_eq!(
            render_pg_enum_rename_value("Od\"d", "it's", "its"),
            "ALTER TYPE \"Od\"\"d\" RENAME VALUE 'it''s' TO 'its'"
        );
        assert_eq!(
            render_pg_enum_rename_type("orderstatus", "orderstate"),
            "ALTER TYPE \"orderstatus\" RENAME TO \"orderstate\""
        );
        assert_eq!(
            render_label_update("order", "status", "canceled", "cancelled"),
            "UPDATE \"order\" SET \"status\" = 'cancelled' WHERE \"status\" = 'canceled'"
        );
        assert_eq!(
            render_label_update("o\"rder", "st", "it's", "its"),
            "UPDATE \"o\"\"rder\" SET \"st\" = 'its' WHERE \"st\" = 'it''s'"
        );
        assert_eq!(pg_serial_sequence_name("writer", "id"), "writer_id_seq");
        // Postgres's makeObjectName: 58 bytes for the two names, the longer
        // one cut first (pinned against a live CREATE TABLE in
        // tests/test_migrate_drift.py).
        let long_table = "t".repeat(70);
        assert_eq!(
            pg_serial_sequence_name(&long_table, "id"),
            format!("{}_id_seq", "t".repeat(56))
        );
        assert_eq!(
            pg_serial_sequence_name(&"a".repeat(40), &"b".repeat(40)),
            format!("{}_{}_seq", "a".repeat(29), "b".repeat(29))
        );
        assert_eq!(
            pg_serial_sequence_name(&"é".repeat(40), "id"),
            format!("{}_id_seq", "é".repeat(28))
        );
        assert_eq!(
            render_pg_serial_sequence_rename("o'rder", "id"),
            "DO $$ DECLARE seq regclass := pg_get_serial_sequence('\"o''rder\"', 'id')::regclass; \
             holder regclass; kind text; \
             BEGIN IF seq IS NOT NULL AND (SELECT relname FROM pg_class WHERE oid = seq) <> \
             'o''rder_id_seq' THEN \
             SELECT c.oid, CASE c.relkind WHEN 'S' THEN 'sequence' WHEN 'r' THEN 'table' \
             WHEN 'p' THEN 'table' WHEN 'i' THEN 'index' WHEN 'I' THEN 'index' \
             WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized view' ELSE 'relation' END \
             INTO holder, kind FROM pg_class c WHERE c.relname = 'o''rder_id_seq' \
             AND c.relnamespace = (SELECT relnamespace FROM pg_class WHERE oid = seq); \
             IF holder IS NOT NULL THEN RAISE EXCEPTION USING ERRCODE = 'duplicate_table', \
             MESSAGE = format('Cannot rename sequence %s, owned by %s, to %I, the name a table \
             created as %s gives it: %s %s already holds that name. Rename or drop that %s, \
             then run the change again.', seq, '\"o''rder\".\"id\"', 'o''rder_id_seq', \
             '\"o''rder\"', kind, holder, kind); \
             END IF; \
             EXECUTE format('ALTER SEQUENCE %s RENAME TO %I', seq, 'o''rder_id_seq'); \
             END IF; END $$"
        );
        assert_eq!(
            render_relabel_copy(
                "status",
                &[
                    ("canceled".to_string(), "cancelled".to_string()),
                    ("o'k".to_string(), "ok".to_string()),
                ]
            ),
            "CASE \"status\" WHEN 'canceled' THEN 'cancelled' WHEN 'o''k' THEN 'ok' \
             ELSE \"status\" END"
        );
        assert_eq!(quote_label("it's"), "'it''s'");
    }

    #[test]
    fn enum_type_provenance_gives_every_touched_type_one_verdict() {
        use EnumTypeCreation::{Inline, Statement};
        use EnumTypeProvenance::{Introduced, Reused};
        let col = |t: &str, c: &str| (t.to_string(), c.to_string());
        let mut declaring = BTreeMap::new();
        // Created table + add_column on an existing table: every column is new.
        declaring.insert(
            "categorycolor".to_string(),
            vec![col("category", "color"), col("card", "color")],
        );
        // Only a created table.
        declaring.insert("cardsize".to_string(), vec![col("card", "size")]);
        // Created table + a pre-existing column on a surviving table.
        declaring.insert(
            "ledgerrole".to_string(),
            vec![col("ledger", "role"), col("member", "role")],
        );
        // add_column only, no create_table at all: nothing creates the type
        // inline, so the revision must (#439).
        declaring.insert("memberkind".to_string(), vec![col("member", "kind")]);
        // Two add_columns of one type, on two surviving tables: one statement.
        declaring.insert(
            "auditlevel".to_string(),
            vec![col("member", "level"), col("account", "level")],
        );
        // Two columns of one type on one table: one added, one pre-existing.
        declaring.insert(
            "accountkind".to_string(),
            vec![col("account", "kind"), col("account", "legacy_kind")],
        );
        // No added column at all: the revision does not touch it.
        declaring.insert("untouched".to_string(), vec![col("ledger", "status")]);
        let added = vec![
            col("category", "color"),
            col("card", "color"),
            col("card", "size"),
            col("ledger", "role"),
            col("member", "kind"),
            col("member", "level"),
            col("account", "level"),
            col("account", "kind"),
        ];
        // The revision creates `category` and `card`; every other table survives.
        let inline_created = vec![
            col("category", "color"),
            col("card", "color"),
            col("card", "size"),
        ];
        let verdicts = enum_type_provenance(&declaring, &added, &inline_created);
        assert_eq!(
            verdicts
                .iter()
                .map(|(n, p)| (n.as_str(), *p))
                .collect::<Vec<_>>(),
            vec![
                ("accountkind", Reused),
                (
                    "auditlevel",
                    Introduced {
                        creation: Statement
                    }
                ),
                ("cardsize", Introduced { creation: Inline }),
                ("categorycolor", Introduced { creation: Inline }),
                ("ledgerrole", Reused),
                (
                    "memberkind",
                    Introduced {
                        creation: Statement
                    }
                ),
            ]
        );
        assert!(enum_type_provenance(&declaring, &[], &[]).is_empty());
        assert!(enum_type_provenance(&BTreeMap::new(), &added, &inline_created).is_empty());
    }

    #[test]
    fn enum_type_introduced_by_create_table_and_add_column_is_created_inline() {
        // `card` is created with `color`; `category` survives and gains `color`
        // by add_column. SQLAlchemy creates the type with `card`, so the
        // revision must not also execute a `CREATE TYPE` (DuplicateObject).
        let col = |t: &str, c: &str| (t.to_string(), c.to_string());
        let mut declaring = BTreeMap::new();
        declaring.insert(
            "categorycolor".to_string(),
            vec![col("category", "color"), col("card", "color")],
        );
        let added = vec![col("category", "color"), col("card", "color")];
        let verdicts = enum_type_provenance(&declaring, &added, &[col("card", "color")]);
        assert_eq!(
            verdicts["categorycolor"],
            EnumTypeProvenance::Introduced {
                creation: EnumTypeCreation::Inline
            }
        );
    }

    #[test]
    fn render_pg_enum_drop_type_is_pinned_and_quotes() {
        assert_eq!(
            render_pg_enum_drop_type("categorycolor"),
            "DROP TYPE \"categorycolor\""
        );
        assert_eq!(
            render_pg_enum_drop_type("Odd\"Name"),
            "DROP TYPE \"Odd\"\"Name\""
        );
    }

    #[test]
    fn render_pg_enum_create_type_escapes_quotes() {
        let sql = render_pg_enum_create_type("od'd", &["it's".to_string()]);
        assert!(sql.contains("t.typname = 'od''d'"), "{sql}");
        assert!(sql.contains("AS ENUM ('it''s')"), "{sql}");
    }

    #[test]
    fn enum_model_drifts_against_live_varchar_but_not_native_enum() {
        let live_varchar = col_with_db_type("role", "unknown", None, Some("varchar"));
        let model = enum_col("role", Some("role"), vec![serde_json::json!("admin")]);
        assert!(
            schema_columns_storage_drift(&live_varchar, &model, Dialect::Postgres),
            "varchar-stored enum must surface as drift (refused at emission)"
        );
        let mut live_native = col_with_db_type("role", "unknown", None, Some("varchar"));
        live_native.postgres_native_enum = true;
        assert!(
            !schema_columns_storage_drift(&live_native, &model, Dialect::Postgres),
            "a live native-enum column matches an enum model — second boot is a no-op"
        );
    }

    #[test]
    fn refused_scalar_conversion_detects_tz_and_time_pairs() {
        use CanonicalType::*;
        assert_eq!(
            refused_scalar_conversion(Timestamp, TimestampTz),
            Some(RefusedConversion::TimestampTz)
        );
        assert_eq!(
            refused_scalar_conversion(TimestampTz, DateTime),
            Some(RefusedConversion::TimestampTz)
        );
        // Old lowering stored `datetime.time` fields as varchar; the model now
        // targets `time`. Refused: the cast can fail or reinterpret stored text.
        assert_eq!(
            refused_scalar_conversion(Varchar(None), Time),
            Some(RefusedConversion::VarcharToTime)
        );
        assert_eq!(
            refused_scalar_conversion(Text, Time),
            Some(RefusedConversion::VarcharToTime)
        );
        // Ordinary widenings and unrelated pairs are not refusals.
        assert_eq!(refused_scalar_conversion(Integer, BigInt), None);
        assert_eq!(refused_scalar_conversion(Time, Varchar(None)), None);
        assert_eq!(refused_scalar_conversion(Varchar(None), Text), None);
    }

    #[test]
    fn refused_conversion_warning_tz_matches_the_shadow_pinned_text() {
        // The TimestampTz arm must return the exact legacy warning bytes — the
        // shadow comparator asserts warning equality between planner paths.
        let via_kind = refused_conversion_warning(
            RefusedConversion::TimestampTz,
            "event",
            "occurred_at",
            "timestamp",
            "timestamptz",
            "timestamp",
        );
        let direct = timestamp_tz_conversion_warning(
            "event",
            "occurred_at",
            "timestamp",
            "timestamptz",
            "timestamp",
        );
        assert_eq!(via_kind.text, direct);
        assert_eq!(via_kind.kind, ReportKind::RefusedConversion);
        assert_eq!(via_kind.subject, Subject::column("event", "occurred_at"));
        assert!(via_kind.blocks() && !via_kind.recurs);
    }

    #[test]
    fn refused_conversion_warning_time_names_column_db_type_and_alembic() {
        let w = refused_conversion_warning(
            RefusedConversion::VarcharToTime,
            "shift",
            "opens_at",
            "varchar",
            "time",
            "varchar",
        )
        .text;
        let col = w.find("shift.opens_at").expect("names the column");
        let dbt = w.find("db_type").expect("names db_type");
        let alembic = w.find("Alembic").expect("names Alembic");
        assert!(
            col < dbt && dbt < alembic,
            "tokens must appear in order: {w}"
        );
    }

    // -----------------------------------------------------------------------
    // Row security (#409). These pins ARE the cross-emitter contract: the
    // runtime create pass and (from #414) the Alembic operation both render
    // through these functions, so a change here is a change to both emitters.
    // -----------------------------------------------------------------------

    fn rls_model(columns: Vec<SchemaColumn>) -> ferro_schema_ir::SchemaModel {
        ferro_schema_ir::SchemaModel {
            renamed_from: None,
            model_name: "LedgerRow".to_string(),
            table_name: "ledgerrow".to_string(),
            columns,
            foreign_keys: vec![],
            indexes: vec![],
            uniques: vec![],
            checks: vec![],
            table_checks: vec![],
            row_security: None,
        }
    }

    fn setting_policy(
        name: &str,
        column: &str,
        setting: &str,
        command: ferro_schema_ir::RowPolicyCommand,
        restrictive: bool,
    ) -> ferro_schema_ir::SchemaRowPolicy {
        ferro_schema_ir::SchemaRowPolicy {
            name: name.to_string(),
            command,
            restrictive,
            expr: ferro_schema_ir::RowPolicyExpr::Setting {
                column: column.to_string(),
                setting: setting.to_string(),
            },
        }
    }

    #[test]
    fn row_policy_name_matches_the_ferro_owned_prefix() {
        assert_eq!(
            row_policy_name("ledgerrow", "ledger_id"),
            "rls_ledgerrow_ledger_id"
        );
        assert!(is_ferro_row_policy_name("rls_ledgerrow_ledger_id"));
        assert!(!is_ferro_row_policy_name("tenant_isolation"));
    }

    #[test]
    fn row_policy_command_tokens_match_the_ir_wire_vocabulary() {
        // The Python declaration surface accepts these tokens and the IR
        // serializes them; if `row_policy_command_token` and serde ever
        // disagreed, a declared command would not round-trip.
        for command in ROW_POLICY_COMMANDS {
            let serialized = serde_json::to_value(command).unwrap();
            assert_eq!(
                serialized,
                serde_json::json!(row_policy_command_token(command))
            );
        }
        assert_eq!(
            ROW_POLICY_COMMANDS
                .iter()
                .map(|c| row_policy_command_token(*c))
                .collect::<Vec<_>>(),
            vec!["all", "select", "insert", "update", "delete"]
        );
    }

    #[test]
    fn row_policy_clause_table_matches_postgres_rules() {
        // FOR INSERT is write-only (WITH CHECK alone); FOR SELECT / FOR DELETE
        // read rows (USING alone); ALL and UPDATE take both. This IS the table
        // the Python declaration reads over FFI — there is no second copy.
        let table: Vec<(&str, bool, bool)> = ROW_POLICY_COMMANDS
            .iter()
            .map(|c| {
                (
                    row_policy_command_token(*c),
                    row_policy_command_takes_using(*c),
                    row_policy_command_takes_with_check(*c),
                )
            })
            .collect();
        assert_eq!(
            table,
            vec![
                ("all", true, true),
                ("select", true, false),
                ("insert", false, true),
                ("update", true, true),
                ("delete", true, false),
            ]
        );
    }

    #[test]
    fn row_policy_name_truncates_above_63() {
        let name = row_policy_name("verylongtable", &"a".repeat(70));
        assert_eq!(name.len(), 63);
        assert!(name.ends_with("_rls"));
    }

    #[test]
    fn row_policy_name_truncates_by_bytes_not_characters() {
        // Postgres truncates identifiers at 63 BYTES. A character-counted guard
        // would hand it a 63-char / 126-byte name it truncates itself — and two
        // such names could collapse to one identifier server-side, silently.
        let name = row_policy_name("t", &"é".repeat(80));
        assert!(name.len() <= 63, "{} bytes: {name}", name.len());
        assert!(name.ends_with("_rls"));
        // Never split a multi-byte character.
        assert!(std::str::from_utf8(name.as_bytes()).is_ok());
        assert!(name.chars().count() < 63);
    }

    #[test]
    fn row_policy_names_collide_once_truncated() {
        // The property the IR compiler's dedup depends on: two distinct
        // declarations CAN produce one live name, so deduping the declared
        // suffix is not enough.
        let a = row_policy_name("ledgerrow", &format!("{}_alpha", "x".repeat(60)));
        let b = row_policy_name("ledgerrow", &format!("{}_beta", "x".repeat(60)));
        assert_eq!(a, b, "truncation must be able to collide");
        assert_eq!(a.len(), 63);
    }

    #[test]
    fn shorthand_cast_allowlist_is_uuid_text_and_the_integer_families() {
        let uuid = col_with_db_type("ledger_id", "uuid", None, None);
        assert_eq!(
            row_policy_shorthand_cast(&uuid).unwrap(),
            Some("uuid".into())
        );

        let text = col_with_db_type("tenant", "string", None, None);
        assert_eq!(row_policy_shorthand_cast(&text).unwrap(), None);

        let varchar = col_with_db_type("tenant", "string", None, Some("varchar(40)"));
        assert_eq!(row_policy_shorthand_cast(&varchar).unwrap(), None);

        let int = col_with_db_type("tenant_id", "integer", None, None);
        assert_eq!(
            row_policy_shorthand_cast(&int).unwrap(),
            Some("integer".into())
        );
        let big = col_with_db_type("tenant_id", "integer", None, Some("bigint"));
        assert_eq!(
            row_policy_shorthand_cast(&big).unwrap(),
            Some("bigint".into())
        );
        let small = col_with_db_type("tenant_id", "integer", None, Some("smallint"));
        assert_eq!(
            row_policy_shorthand_cast(&small).unwrap(),
            Some("smallint".into())
        );
    }

    #[test]
    fn shorthand_cast_rejects_every_other_storage() {
        let ts = col_with_db_type("created_at", "datetime", None, None);
        let err = row_policy_shorthand_cast(&ts).unwrap_err();
        assert!(err.contains("created_at"), "{err}");
        assert!(err.contains("timestamptz"), "{err}");
        assert!(err.contains("does not support"), "{err}");

        let flag = col_with_db_type("active", "boolean", None, None);
        assert!(row_policy_shorthand_cast(&flag).is_err());

        let native_enum = enum_col(
            "role",
            Some("role_enum"),
            vec![serde_json::json!("admin"), serde_json::json!("user")],
        );
        let err = row_policy_shorthand_cast(&native_enum).unwrap_err();
        assert!(err.contains("role_enum"), "{err}");
    }

    #[test]
    fn shorthand_expr_wraps_current_setting_in_nullif() {
        // The exact shape the PRD pins: a set-then-RESET GUC reads back as '',
        // and NULLIF is what keeps `''::uuid` from erroring on every query.
        assert_eq!(
            render_row_policy_setting_expr("ledger_id", "pinch.ledger_id", Some("uuid")),
            "\"ledger_id\" = NULLIF(current_setting('pinch.ledger_id', true), '')::uuid"
        );
        assert_eq!(
            render_row_policy_setting_expr("tenant", "pinch.tenant", None),
            "\"tenant\" = NULLIF(current_setting('pinch.tenant', true), '')"
        );
    }

    #[test]
    fn create_policy_renders_for_all_with_both_clauses() {
        let model = rls_model(vec![col_with_db_type("ledger_id", "uuid", None, None)]);
        let policy = setting_policy(
            "rls_ledgerrow_ledger_id",
            "ledger_id",
            "pinch.ledger_id",
            ferro_schema_ir::RowPolicyCommand::All,
            false,
        );
        assert_eq!(
            render_create_row_policy(&model, &policy).unwrap(),
            "CREATE POLICY \"rls_ledgerrow_ledger_id\" ON \"ledgerrow\" FOR ALL \
             USING (\"ledger_id\" = NULLIF(current_setting('pinch.ledger_id', true), '')::uuid) \
             WITH CHECK (\"ledger_id\" = NULLIF(current_setting('pinch.ledger_id', true), '')::uuid)"
        );
    }

    #[test]
    fn create_policy_restrictive_renders_as_restrictive() {
        let model = rls_model(vec![col_with_db_type("ledger_id", "uuid", None, None)]);
        let policy = setting_policy(
            "rls_ledgerrow_ledger_id",
            "ledger_id",
            "pinch.ledger_id",
            ferro_schema_ir::RowPolicyCommand::All,
            true,
        );
        assert!(
            render_create_row_policy(&model, &policy)
                .unwrap()
                .starts_with(
                    "CREATE POLICY \"rls_ledgerrow_ledger_id\" ON \"ledgerrow\" AS RESTRICTIVE FOR ALL "
                )
        );
    }

    #[test]
    fn create_policy_drops_the_clause_its_command_cannot_take() {
        // Postgres rejects WITH CHECK on SELECT/DELETE and USING on INSERT;
        // the shorthand renders one expression and this decision filters it.
        let model = rls_model(vec![col_with_db_type("tenant", "string", None, None)]);
        let expr = "\"tenant\" = NULLIF(current_setting('pinch.tenant', true), '')";

        for (command, expected) in [
            (
                ferro_schema_ir::RowPolicyCommand::Select,
                format!(
                    "CREATE POLICY \"rls_ledgerrow_tenant\" ON \"ledgerrow\" FOR SELECT USING ({expr})"
                ),
            ),
            (
                ferro_schema_ir::RowPolicyCommand::Delete,
                format!(
                    "CREATE POLICY \"rls_ledgerrow_tenant\" ON \"ledgerrow\" FOR DELETE USING ({expr})"
                ),
            ),
            (
                ferro_schema_ir::RowPolicyCommand::Insert,
                format!(
                    "CREATE POLICY \"rls_ledgerrow_tenant\" ON \"ledgerrow\" FOR INSERT WITH CHECK ({expr})"
                ),
            ),
        ] {
            let policy = setting_policy(
                "rls_ledgerrow_tenant",
                "tenant",
                "pinch.tenant",
                command,
                false,
            );
            assert_eq!(render_create_row_policy(&model, &policy).unwrap(), expected);
        }
    }

    #[test]
    fn create_policy_renders_raw_expressions_verbatim() {
        let model = rls_model(vec![col_with_db_type("id", "uuid", None, None)]);
        let policy = ferro_schema_ir::SchemaRowPolicy {
            name: "rls_ledgerrow_invitee_read".to_string(),
            command: ferro_schema_ir::RowPolicyCommand::Select,
            restrictive: false,
            expr: ferro_schema_ir::RowPolicyExpr::Raw {
                using: Some("id IN (SELECT row_id FROM membership)".to_string()),
                with_check: None,
            },
        };
        assert_eq!(
            render_create_row_policy(&model, &policy).unwrap(),
            "CREATE POLICY \"rls_ledgerrow_invitee_read\" ON \"ledgerrow\" FOR SELECT \
             USING (id IN (SELECT row_id FROM membership))"
        );
    }

    #[test]
    fn row_security_statements_order_enable_force_then_policies() {
        let mut model = rls_model(vec![col_with_db_type("ledger_id", "uuid", None, None)]);
        model.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: true,
            policies: vec![setting_policy(
                "rls_ledgerrow_ledger_id",
                "ledger_id",
                "pinch.ledger_id",
                ferro_schema_ir::RowPolicyCommand::All,
                false,
            )],
        });
        let emission = row_security_statements(&model, Dialect::Postgres).unwrap();
        assert_eq!(
            emission.statements[0],
            "ALTER TABLE \"ledgerrow\" ENABLE ROW LEVEL SECURITY"
        );
        assert_eq!(
            emission.statements[1],
            "ALTER TABLE \"ledgerrow\" FORCE ROW LEVEL SECURITY"
        );
        assert!(emission.statements[2].starts_with("CREATE POLICY"));
        assert_eq!(emission.statements.len(), 3);
        assert!(emission.warning.is_none());
    }

    #[test]
    fn row_security_statements_omit_force_when_not_declared() {
        let mut model = rls_model(vec![col_with_db_type("ledger_id", "uuid", None, None)]);
        model.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: false,
            policies: vec![],
        });
        let emission = row_security_statements(&model, Dialect::Postgres).unwrap();
        assert_eq!(
            emission.statements,
            vec!["ALTER TABLE \"ledgerrow\" ENABLE ROW LEVEL SECURITY".to_string()]
        );
    }

    #[test]
    fn row_security_statements_are_one_warning_and_no_ddl_on_sqlite() {
        let mut model = rls_model(vec![col_with_db_type("ledger_id", "uuid", None, None)]);
        model.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: true,
            policies: vec![
                setting_policy(
                    "rls_ledgerrow_ledger_id",
                    "ledger_id",
                    "pinch.ledger_id",
                    ferro_schema_ir::RowPolicyCommand::All,
                    false,
                ),
                setting_policy(
                    "rls_ledgerrow_second",
                    "ledger_id",
                    "pinch.other",
                    ferro_schema_ir::RowPolicyCommand::Select,
                    false,
                ),
            ],
        });
        let emission = row_security_statements(&model, Dialect::Sqlite).unwrap();
        assert!(emission.statements.is_empty());
        let warning = emission
            .warning
            .expect("SQLite warns, never silently skips")
            .text;
        assert!(warning.contains("ledgerrow"), "{warning}");
        assert!(warning.contains("PostgreSQL-only"), "{warning}");
    }

    #[test]
    fn existing_table_warning_is_silent_without_a_declaration() {
        let model = rls_model(vec![col_with_db_type("ledger_id", "uuid", None, None)]);
        assert!(row_security_existing_table_warning(&model, Dialect::Postgres).is_none());
        assert!(row_security_existing_table_warning(&model, Dialect::Sqlite).is_none());
    }

    #[test]
    fn row_security_statements_are_empty_without_a_declaration() {
        let model = rls_model(vec![col_with_db_type("ledger_id", "uuid", None, None)]);
        let emission = row_security_statements(&model, Dialect::Postgres).unwrap();
        assert!(emission.statements.is_empty());
        assert!(emission.warning.is_none());
    }

    #[test]
    fn row_security_statements_fail_loudly_on_an_unknown_column() {
        let mut model = rls_model(vec![col_with_db_type("ledger_id", "uuid", None, None)]);
        model.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: true,
            policies: vec![setting_policy(
                "rls_ledgerrow_missing",
                "missing",
                "pinch.ledger_id",
                ferro_schema_ir::RowPolicyCommand::All,
                false,
            )],
        });
        let err = row_security_statements(&model, Dialect::Postgres).unwrap_err();
        assert!(err.contains("missing"), "{err}");
    }

    // -----------------------------------------------------------------------
    // Row-security reconciliation (#413)
    // -----------------------------------------------------------------------

    /// Every string in this block is REAL `pg_get_expr(polqual, polrelid)`
    /// output, captured from PostgreSQL 18 after creating the policy ferro
    /// renders. They are the fixtures that keep an unchanged declaration from
    /// planning a phantom rebuild: if a future normalizer change stops
    /// equating them, this test fails instead of the database taking an
    /// exclusive lock on every connect.
    mod catalog_fixtures {
        /// `RowPolicy(column="ledger_id", setting="pinch.ledger_id")` on a
        /// `uuid` column.
        pub const UUID_SHORTHAND_LIVE: &str = "(ledger_id = (NULLIF(current_setting('pinch.ledger_id'::text, true), ''::text))::uuid)";
        pub const UUID_SHORTHAND_DECLARED: &str =
            "\"ledger_id\" = NULLIF(current_setting('pinch.ledger_id', true), '')::uuid";

        /// The same shorthand on a `text` column — no cast at all, and the
        /// catalog paints `::text` onto the empty-string literal.
        pub const TEXT_SHORTHAND_LIVE: &str =
            "(owner = NULLIF(current_setting('pinch.member'::text, true), ''::text))";
        pub const TEXT_SHORTHAND_DECLARED: &str =
            "\"owner\" = NULLIF(current_setting('pinch.member', true), '')";

        /// On a `varchar(40)` column Postgres renders the implicit widening
        /// as `(title)::text` — parens and a cast ferro never wrote.
        pub const VARCHAR_SHORTHAND_LIVE: &str =
            "((title)::text = NULLIF(current_setting('pinch.title'::text, true), ''::text))";
        pub const VARCHAR_SHORTHAND_DECLARED: &str =
            "\"title\" = NULLIF(current_setting('pinch.title', true), '')";

        /// `integer` column.
        pub const INTEGER_SHORTHAND_LIVE: &str =
            "(n = (NULLIF(current_setting('pinch.n'::text, true), ''::text))::integer)";
        pub const INTEGER_SHORTHAND_DECLARED: &str =
            "\"n\" = NULLIF(current_setting('pinch.n', true), '')::integer";

        /// A raw membership sub-select: the deparser qualifies every column
        /// with its relation and re-wraps the WHERE clause.
        pub const RAW_SUBQUERY_LIVE: &str = "(id IN ( SELECT membership.doc_id\n   FROM membership\n  WHERE (membership.member = NULLIF(current_setting('pinch.member'::text, true), ''::text))))";
        pub const RAW_SUBQUERY_DECLARED: &str = "\"id\" IN (SELECT doc_id FROM membership WHERE member = NULLIF(current_setting('pinch.member', true), ''))";

        /// The documented function-based recipe: the deparser names the
        /// scalar sub-select's output column.
        pub const RAW_FUNCTION_LIVE: &str = "(owner = ( SELECT probe_uid() AS probe_uid))";
        pub const RAW_FUNCTION_DECLARED: &str = "\"owner\" = (SELECT probe_uid())";

        /// A boolean composition: each operand gets its own parens.
        pub const RAW_BOOLEAN_LIVE: &str = "((owner IS NOT NULL) AND (n > 0))";
        pub const RAW_BOOLEAN_DECLARED: &str = "\"owner\" IS NOT NULL AND \"n\" > 0";

        /// The JSON-claims recipe.
        pub const RAW_JSON_LIVE: &str = "((ledger_id)::text = ((NULLIF(current_setting('pinch.claims'::text, true), ''::text))::json ->> 'ledger'::text))";
        pub const RAW_JSON_DECLARED: &str = "\"ledger_id\"::text = (NULLIF(current_setting('pinch.claims', true), '')::json ->> 'ledger')";

        /// An `IN` list is stored as an array quantifier.
        pub const RAW_IN_LIST_LIVE: &str = "(n = ANY (ARRAY[1, 2]))";
        pub const RAW_IN_LIST_DECLARED: &str = "\"n\" IN (1, 2)";

        /// `CAST(x AS t)` is stored as `(x)::t`, and `!=` as `<>`.
        pub const RAW_CAST_LIVE: &str = "((ledger_id)::text <> owner)";
        pub const RAW_CAST_DECLARED: &str = "CAST(\"ledger_id\" AS text) != \"owner\"";
    }

    fn assert_same_expr(declared: &str, live: &str) {
        assert_eq!(
            normalize_row_policy_expr(declared),
            normalize_row_policy_expr(live),
            "declared {declared:?} and live {live:?} are the same predicate"
        );
    }

    #[test]
    fn shorthand_bodies_survive_the_catalog_round_trip() {
        use catalog_fixtures::*;
        assert_same_expr(UUID_SHORTHAND_DECLARED, UUID_SHORTHAND_LIVE);
        assert_same_expr(TEXT_SHORTHAND_DECLARED, TEXT_SHORTHAND_LIVE);
        assert_same_expr(VARCHAR_SHORTHAND_DECLARED, VARCHAR_SHORTHAND_LIVE);
        assert_same_expr(INTEGER_SHORTHAND_DECLARED, INTEGER_SHORTHAND_LIVE);
    }

    #[test]
    fn raw_bodies_the_docs_recommend_survive_the_catalog_round_trip() {
        use catalog_fixtures::*;
        assert_same_expr(RAW_SUBQUERY_DECLARED, RAW_SUBQUERY_LIVE);
        assert_same_expr(RAW_FUNCTION_DECLARED, RAW_FUNCTION_LIVE);
        assert_same_expr(RAW_BOOLEAN_DECLARED, RAW_BOOLEAN_LIVE);
        assert_same_expr(RAW_JSON_DECLARED, RAW_JSON_LIVE);
        assert_same_expr(RAW_IN_LIST_DECLARED, RAW_IN_LIST_LIVE);
        assert_same_expr(RAW_CAST_DECLARED, RAW_CAST_LIVE);
    }

    #[test]
    fn a_real_change_is_still_a_difference() {
        // A different setting key, a different column, a flipped operator and
        // a flipped boolean connective all read as different predicates.
        assert_ne!(
            normalize_row_policy_expr(catalog_fixtures::UUID_SHORTHAND_LIVE),
            normalize_row_policy_expr(
                "\"ledger_id\" = NULLIF(current_setting('other.key', true), '')::uuid"
            )
        );
        assert_ne!(
            normalize_row_policy_expr(catalog_fixtures::UUID_SHORTHAND_LIVE),
            normalize_row_policy_expr(
                "\"tenant_id\" = NULLIF(current_setting('pinch.ledger_id', true), '')::uuid"
            )
        );
        assert_ne!(
            normalize_row_policy_expr("\"owner\" IS NOT NULL AND \"n\" > 0"),
            normalize_row_policy_expr("\"owner\" IS NOT NULL OR \"n\" > 0")
        );
    }

    #[test]
    fn parentheses_that_change_grouping_are_kept() {
        // Dropping these parens would silently equate two different
        // predicates, so the normalizer keeps them.
        assert_ne!(
            normalize_row_policy_expr("(a OR b) AND c"),
            normalize_row_policy_expr("a OR (b AND c)")
        );
        // …and the ones that cannot change grouping go, on both sides.
        assert_eq!(
            normalize_row_policy_expr("((a > 1) AND (b < 2))"),
            normalize_row_policy_expr("a > 1 AND b < 2")
        );
    }

    #[test]
    fn the_normalizers_stated_limits_are_pinned() {
        // Stated in `normalize_row_policy_expr`: a structural rewrite is a
        // difference (BETWEEN is stored as two comparisons), which is exactly
        // why a raw body is reported and never rebuilt.
        assert_ne!(
            normalize_row_policy_expr("\"n\" BETWEEN 1 AND 5"),
            normalize_row_policy_expr("((n >= 1) AND (n <= 5))")
        );
        // …and select-list aliases and column qualifiers are dropped, so a
        // change confined to one of those does not read as drift.
        assert_eq!(
            normalize_row_policy_expr("(SELECT uid() AS a)"),
            normalize_row_policy_expr("(SELECT uid() AS b)")
        );
    }

    fn reconcile_model() -> ferro_schema_ir::SchemaModel {
        rls_model(vec![
            col_with_db_type("ledger_id", "uuid", None, None),
            col_with_db_type("n", "integer", None, None),
        ])
    }

    fn ledger_model_with(policy: ferro_schema_ir::SchemaRowPolicy) -> ferro_schema_ir::SchemaModel {
        let mut model = reconcile_model();
        model.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: true,
            policies: vec![policy],
        });
        model
    }

    fn shorthand_policy() -> ferro_schema_ir::SchemaRowPolicy {
        setting_policy(
            "rls_ledgerrow_ledger_id",
            "ledger_id",
            "pinch.ledger_id",
            ferro_schema_ir::RowPolicyCommand::All,
            false,
        )
    }

    /// What `pg_policy.polroles` holds for every policy ferro writes: `{0}`,
    /// which this crate reports as `public`.
    fn public_roles() -> Vec<String> {
        vec!["public".to_string()]
    }

    fn live_shorthand_policy() -> LiveRowPolicy {
        LiveRowPolicy {
            name: "rls_ledgerrow_ledger_id".to_string(),
            command: "all".to_string(),
            restrictive: false,
            using: Some(catalog_fixtures::UUID_SHORTHAND_LIVE.to_string()),
            with_check: Some(catalog_fixtures::UUID_SHORTHAND_LIVE.to_string()),
            roles: public_roles(),
            ferro_owned: true,
        }
    }

    #[test]
    fn an_unchanged_declaration_plans_nothing() {
        let model = ledger_model_with(shorthand_policy());
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![live_shorthand_policy()],
        };
        let plan = plan_row_security_reconcile(&model, &live, Dialect::Postgres, false).unwrap();
        assert_eq!(plan, RowSecurityReconcilePlan::default());
    }

    #[test]
    fn a_missing_policy_and_the_flags_are_planned_in_execution_order() {
        let model = ledger_model_with(shorthand_policy());
        let plan = plan_row_security_reconcile(
            &model,
            &LiveRowSecurity::default(),
            Dialect::Postgres,
            false,
        )
        .unwrap();
        assert_eq!(
            plan.missing_flags,
            vec![RowSecurityFlag::Enable, RowSecurityFlag::Force]
        );
        assert_eq!(plan.missing, vec!["rls_ledgerrow_ledger_id".to_string()]);
        assert!(plan.drifted.is_empty() && plan.excess_flags.is_empty());
        assert!(plan.reports.is_empty());
    }

    #[test]
    fn a_drifted_shorthand_body_is_dropped_and_recreated() {
        let model = ledger_model_with(shorthand_policy());
        let mut live_policy = live_shorthand_policy();
        live_policy.using = Some(
            "(ledger_id = (NULLIF(current_setting('old.key'::text, true), ''::text))::uuid)"
                .to_string(),
        );
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![live_policy],
        };
        let plan = plan_row_security_reconcile(&model, &live, Dialect::Postgres, false).unwrap();
        assert_eq!(plan.drifted, vec!["rls_ledgerrow_ledger_id".to_string()]);
        assert!(plan.missing.is_empty() && plan.missing_flags.is_empty());
    }

    #[test]
    fn command_and_restrictive_drift_rebuild_for_both_forms() {
        let model = ledger_model_with(shorthand_policy());
        let mut live_policy = live_shorthand_policy();
        live_policy.command = "select".to_string();
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![live_policy.clone()],
        };
        assert_eq!(
            row_policy_drift(&model, &shorthand_policy(), &live_policy).unwrap(),
            RowPolicyDrift::Rebuild
        );
        assert_eq!(
            plan_row_security_reconcile(&model, &live, Dialect::Postgres, false)
                .unwrap()
                .drifted,
            vec!["rls_ledgerrow_ledger_id".to_string()]
        );

        let mut restrictive_live = live_shorthand_policy();
        restrictive_live.restrictive = true;
        assert_eq!(
            row_policy_drift(&model, &shorthand_policy(), &restrictive_live).unwrap(),
            RowPolicyDrift::Rebuild
        );
    }

    #[test]
    fn a_raw_body_difference_is_reported_and_never_rebuilt() {
        let raw = ferro_schema_ir::SchemaRowPolicy {
            name: "rls_ledgerrow_invitee".to_string(),
            command: ferro_schema_ir::RowPolicyCommand::Select,
            restrictive: false,
            expr: ferro_schema_ir::RowPolicyExpr::Raw {
                using: Some("\"n\" BETWEEN 1 AND 5".to_string()),
                with_check: None,
            },
        };
        let model = ledger_model_with(raw.clone());
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![LiveRowPolicy {
                name: "rls_ledgerrow_invitee".to_string(),
                command: "select".to_string(),
                restrictive: false,
                using: Some("((n >= 1) AND (n <= 5))".to_string()),
                with_check: None,
                roles: public_roles(),
                ferro_owned: true,
            }],
        };
        let plan = plan_row_security_reconcile(&model, &live, Dialect::Postgres, false).unwrap();
        assert!(
            plan.drifted.is_empty() && plan.missing.is_empty(),
            "{plan:?}"
        );
        assert_eq!(plan.unverifiable, vec!["rls_ledgerrow_invitee".to_string()]);
        assert_eq!(plan.reports.len(), 1);
        assert!(plan.reports[0].text.contains("rls_ledgerrow_invitee"));
        assert!(plan.reports[0].text.contains("does NOT rebuild"));
    }

    #[test]
    fn flags_are_turned_on_but_never_off() {
        // Declared force, live only enabled: FORCE is added.
        let model = ledger_model_with(shorthand_policy());
        let live = LiveRowSecurity {
            enabled: true,
            forced: false,
            policies: vec![live_shorthand_policy()],
        };
        assert_eq!(
            missing_row_security_flags(&model, &live),
            vec![RowSecurityFlag::Force]
        );

        // Declaration removed entirely: nothing is emitted, and the warning
        // fires so the gap is never silent.
        let mut undeclared = reconcile_model();
        undeclared.row_security = None;
        let live_on = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![live_shorthand_policy()],
        };
        let plan =
            plan_row_security_reconcile(&undeclared, &live_on, Dialect::Postgres, false).unwrap();
        assert!(plan.missing_flags.is_empty() && plan.excess_flags.is_empty());
        assert!(
            plan.reports
                .iter()
                .any(|warning| warning.text.contains("no longer declares __ferro_rls__"))
        );
        assert!(missing_row_security_flags(&undeclared, &live_on).is_empty());

        // force=False against a live FORCE: still no DDL, still a warning.
        let mut unforced = reconcile_model();
        unforced.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: false,
            policies: vec![shorthand_policy()],
        });
        assert!(missing_row_security_flags(&unforced, &live_on).is_empty());
        assert!(
            dropped_row_security_warning(&unforced, &live_on)
                .unwrap()
                .text
                .contains("force=False")
        );
    }

    #[test]
    fn orphans_warn_on_updates_and_drop_only_when_destructive() {
        let mut model = reconcile_model();
        model.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: true,
            policies: vec![],
        });
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![LiveRowPolicy {
                name: "rls_ledgerrow_gone".to_string(),
                command: "all".to_string(),
                restrictive: false,
                using: Some("(true)".to_string()),
                with_check: None,
                roles: public_roles(),
                ferro_owned: true,
            }],
        };
        let updates = plan_row_security_reconcile(&model, &live, Dialect::Postgres, false).unwrap();
        assert_eq!(updates.extra, vec!["rls_ledgerrow_gone".to_string()]);
        assert!(updates.excess_flags.is_empty());
        assert!(updates.reports.iter().any(|warning| {
            warning.text.contains("no longer\n         declares")
                || warning.text.contains("no longer declares")
        }));

        let destructive =
            plan_row_security_reconcile(&model, &live, Dialect::Postgres, true).unwrap();
        assert_eq!(destructive.extra, vec!["rls_ledgerrow_gone".to_string()]);
        assert!(destructive.excess_flags.is_empty());
    }

    #[test]
    fn destructive_teardown_drops_the_policies_then_the_flags() {
        let mut undeclared = reconcile_model();
        undeclared.row_security = None;
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![live_shorthand_policy()],
        };
        let plan =
            plan_row_security_reconcile(&undeclared, &live, Dialect::Postgres, true).unwrap();
        assert_eq!(plan.extra, vec!["rls_ledgerrow_ledger_id".to_string()]);
        assert_eq!(
            plan.excess_flags,
            vec![RowSecurityFlag::NoForce, RowSecurityFlag::Disable]
        );
        // The run that removes protection says what it removed, and does not
        // also tell the author to run migrate_destructive.
        assert_eq!(plan.reports.len(), 1);
        assert!(plan.reports[0].text.contains("tore down row security"));
        assert!(plan.reports[0].text.contains("disabled ROW LEVEL SECURITY"));
        assert!(!plan.reports[0].text.contains("Restore the declaration"));
    }

    #[test]
    fn destructive_clears_only_force_when_the_declaration_asks_for_force_false() {
        let mut unforced = reconcile_model();
        unforced.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: false,
            policies: vec![shorthand_policy()],
        });
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![live_shorthand_policy()],
        };
        let plan = plan_row_security_reconcile(&unforced, &live, Dialect::Postgres, true).unwrap();
        assert!(plan.extra.is_empty());
        assert_eq!(plan.excess_flags, vec![RowSecurityFlag::NoForce]);
    }

    #[test]
    fn a_foreign_policy_is_warned_about_and_never_touched() {
        let model = ledger_model_with(shorthand_policy());
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![
                live_shorthand_policy(),
                LiveRowPolicy {
                    name: "handwritten_admin".to_string(),
                    command: "all".to_string(),
                    restrictive: false,
                    using: Some("(true)".to_string()),
                    with_check: None,
                    roles: public_roles(),
                    ferro_owned: false,
                },
            ],
        };
        let plan = plan_row_security_reconcile(&model, &live, Dialect::Postgres, true).unwrap();
        assert_eq!(plan.foreign, vec!["handwritten_admin".to_string()]);
        assert!(plan.extra.is_empty());
        assert_eq!(
            (plan.missing_flags.as_slice(), plan.excess_flags.as_slice()),
            (&[][..], &[][..])
        );
        assert!(
            plan.missing.is_empty() && plan.drifted.is_empty(),
            "{plan:?}"
        );
        assert!(
            plan.reports
                .iter()
                .any(|warning| warning.text.contains("handwritten_admin"))
        );
    }

    #[test]
    fn sqlite_reconciliation_emits_nothing_at_all() {
        let model = ledger_model_with(shorthand_policy());
        let plan =
            plan_row_security_reconcile(&model, &LiveRowSecurity::default(), Dialect::Sqlite, true)
                .unwrap();
        assert_eq!(plan, RowSecurityReconcilePlan::default());
    }

    #[test]
    fn catalog_command_codes_decode_to_the_declaration_vocabulary() {
        assert_eq!(row_policy_command_from_catalog_code("*"), Some("all"));
        assert_eq!(row_policy_command_from_catalog_code("r"), Some("select"));
        assert_eq!(row_policy_command_from_catalog_code("a"), Some("insert"));
        assert_eq!(row_policy_command_from_catalog_code("w"), Some("update"));
        assert_eq!(row_policy_command_from_catalog_code("d"), Some("delete"));
        assert_eq!(row_policy_command_from_catalog_code("x"), None);
        // Every code maps onto a command the renderer knows.
        for command in ROW_POLICY_COMMANDS {
            let token = row_policy_command_token(command);
            assert!(
                ["*", "r", "a", "w", "d"]
                    .iter()
                    .any(|code| row_policy_command_from_catalog_code(code) == Some(token)),
                "{token} has no catalog code"
            );
        }
    }

    #[test]
    fn a_policy_rebuild_is_a_drop_and_a_create() {
        let model = ledger_model_with(shorthand_policy());
        let statements = row_policy_rebuild_statements(&model, "rls_ledgerrow_ledger_id")
            .unwrap()
            .expect("declared");
        assert_eq!(
            statements[0],
            "DROP POLICY \"rls_ledgerrow_ledger_id\" ON \"ledgerrow\""
        );
        assert!(statements[1].starts_with("CREATE POLICY"));
        assert!(
            row_policy_rebuild_statements(&model, "rls_ledgerrow_nope")
                .unwrap()
                .is_none()
        );
    }

    #[test]
    fn the_migrator_warning_names_the_forced_tables() {
        assert!(row_security_migrator_warning(&[]).is_none());
        let warning = row_security_migrator_warning(&["ledgerrow".to_string()])
            .unwrap()
            .text;
        assert!(warning.contains("'ledgerrow'"));
        assert!(warning.contains("BYPASSRLS"));
    }

    // -----------------------------------------------------------------------
    // #413 gate round: roles, teardown scope, unmodeled operators, casts,
    // unlexable SQL.
    // -----------------------------------------------------------------------

    /// Real catalog output for the remaining shorthand casts, captured the same
    /// way as the fixtures above. Unit tokens prove the renderer; only a real
    /// round trip proves the comparison.
    mod integer_family_fixtures {
        pub const SMALLINT_LIVE: &str =
            "(small = (NULLIF(current_setting('pinch.small'::text, true), ''::text))::smallint)";
        pub const SMALLINT_DECLARED: &str =
            "\"small\" = NULLIF(current_setting('pinch.small', true), '')::smallint";
        pub const BIGINT_LIVE: &str =
            "(big = (NULLIF(current_setting('pinch.big'::text, true), ''::text))::bigint)";
        pub const BIGINT_DECLARED: &str =
            "\"big\" = NULLIF(current_setting('pinch.big', true), '')::bigint";
    }

    #[test]
    fn every_shorthand_cast_survives_the_catalog_round_trip() {
        use integer_family_fixtures::*;
        assert_same_expr(SMALLINT_DECLARED, SMALLINT_LIVE);
        assert_same_expr(BIGINT_DECLARED, BIGINT_LIVE);
    }

    #[test]
    fn parentheses_around_unmodeled_operators_are_kept() {
        // `(perm & (1 | 4)) > 0` is real catalog output. Ferro models neither
        // `&` nor `|`, so guessing how they group would equate two different
        // predicates — the parens stay.
        assert_ne!(
            normalize_row_policy_expr("((perm & (1 | 4)) > 0)"),
            normalize_row_policy_expr("((perm & 1 | 4) > 0)")
        );
        assert_ne!(
            normalize_row_policy_expr("perm & (1 | 4)"),
            normalize_row_policy_expr("perm & 1 | 4")
        );
        // …and an unmodeled operator does not stop the rest from canonicalizing.
        assert_eq!(
            normalize_row_policy_expr("((perm & (1 | 4)) > 0)"),
            normalize_row_policy_expr("(\"perm\" & (1 | 4)) > 0")
        );
    }

    #[test]
    fn only_the_casts_postgres_paints_are_dropped() {
        // A literal and a column reference are the two operands the server
        // paints `::text` onto, and both forms of the column reference (bare,
        // and the `(col)::text` the deparser writes) reduce the same way.
        assert_eq!(
            normalize_row_policy_expr("(title)::text = ''::text"),
            normalize_row_policy_expr("\"title\" = ''")
        );
        // A cast on anything else is the author's and stays significant.
        assert_ne!(
            normalize_row_policy_expr("NULLIF(a, b)::text = 'x'"),
            normalize_row_policy_expr("NULLIF(a, b) = 'x'")
        );
        assert_ne!(
            normalize_row_policy_expr("(a || b)::text = 'x'"),
            normalize_row_policy_expr("(a || b) = 'x'")
        );
    }

    #[test]
    fn sql_this_module_cannot_lex_is_never_canonicalized() {
        // A `)` hidden inside dollar quoting, an E-string escape, or a comment
        // would reshape the paren tree and could make two different predicates
        // compare equal. Such an expression is compared verbatim instead, which
        // reads as a difference — a report, never DDL.
        let dollar_quoted = "id = ANY($$)$$::text[])";
        assert_eq!(normalize_row_policy_expr(dollar_quoted), dollar_quoted);
        let e_string = "owner = E'a\\')'";
        assert_eq!(normalize_row_policy_expr(e_string), e_string);
        let commented = "owner = 'a' -- )";
        assert_eq!(normalize_row_policy_expr(commented), commented);
        let block_comment = "owner /* ) */ = 'a'";
        assert_eq!(normalize_row_policy_expr(block_comment), block_comment);
        // The shorthand carries none of these, so it is never affected.
        assert_same_expr(
            catalog_fixtures::UUID_SHORTHAND_DECLARED,
            catalog_fixtures::UUID_SHORTHAND_LIVE,
        );
    }

    #[test]
    fn a_policy_narrowed_to_a_role_is_drift() {
        // `ALTER POLICY … TO admin_role` on a RESTRICTIVE tenant fence stops it
        // restricting the app role — the table fails OPEN, and no expression
        // comparison would ever see it.
        let model = ledger_model_with(shorthand_policy());
        let mut narrowed = live_shorthand_policy();
        narrowed.roles = vec!["admin_role".to_string()];
        assert_eq!(
            row_policy_drift(&model, &shorthand_policy(), &narrowed).unwrap(),
            RowPolicyDrift::Rebuild
        );
        let plan = plan_row_security_reconcile(
            &model,
            &LiveRowSecurity {
                enabled: true,
                forced: true,
                policies: vec![narrowed],
            },
            Dialect::Postgres,
            false,
        )
        .unwrap();
        assert_eq!(plan.drifted, vec!["rls_ledgerrow_ledger_id".to_string()]);
        // The rebuild re-creates it with no TO clause, i.e. back to PUBLIC.
        assert!(
            !render_create_row_policy(&model, &shorthand_policy())
                .unwrap()
                .contains(" TO ")
        );

        // PUBLIC — and an absent role list — are both the default.
        assert!(is_default_row_policy_roles(&[]));
        assert!(is_default_row_policy_roles(&["public".to_string()]));
        assert!(!is_default_row_policy_roles(&["admin_role".to_string()]));
        assert!(!is_default_row_policy_roles(&[
            "public".to_string(),
            "admin_role".to_string()
        ]));
    }

    #[test]
    fn row_security_ferro_never_installed_is_never_torn_down() {
        // A DBA enabled RLS by hand and wrote their own policies. The model
        // maps the table but declares nothing. migrate_destructive must not
        // disable their fence, and no connect may accuse them of dropping a
        // declaration they never made.
        let mut undeclared = reconcile_model();
        undeclared.row_security = None;
        let hand_managed = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![LiveRowPolicy {
                name: "tenant_isolation".to_string(),
                command: "all".to_string(),
                restrictive: true,
                using: Some("(true)".to_string()),
                with_check: None,
                roles: public_roles(),
                ferro_owned: false,
            }],
        };
        assert!(!ferro_manages_row_security(&hand_managed));
        assert!(dropped_row_security_warning(&undeclared, &hand_managed).is_none());
        assert!(
            excess_row_security_flags(
                &undeclared,
                &hand_managed,
                ferro_manages_row_security(&hand_managed)
            )
            .is_empty()
        );

        for destructive in [false, true] {
            let plan = plan_row_security_reconcile(
                &undeclared,
                &hand_managed,
                Dialect::Postgres,
                destructive,
            )
            .unwrap();
            assert!(
                plan.excess_flags.is_empty() && plan.extra.is_empty(),
                "{destructive}"
            );
            // The only thing said is the standing report that the table carries
            // policies ferro does not own.
            assert_eq!(plan.reports.len(), 1, "{destructive}");
            assert!(
                plan.reports[0].text.contains("does not own"),
                "{destructive}"
            );
        }
    }

    #[test]
    fn row_security_ferro_installed_still_tears_down_completely() {
        // The other direction: an `rls_*` policy IS ferro's signature on the
        // table, so the ladder still runs end to end.
        let mut undeclared = reconcile_model();
        undeclared.row_security = None;
        let ferro_managed = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![live_shorthand_policy()],
        };
        assert!(ferro_manages_row_security(&ferro_managed));
        let plan =
            plan_row_security_reconcile(&undeclared, &ferro_managed, Dialect::Postgres, true)
                .unwrap();
        assert_eq!(plan.extra, vec!["rls_ledgerrow_ledger_id".to_string()]);
        assert_eq!(
            plan.excess_flags,
            vec![RowSecurityFlag::NoForce, RowSecurityFlag::Disable]
        );
        // A declared snapshot that declared row security is its own proof
        // that ferro installed it (ADR-0033): the teardown runs with no
        // ferro-named policy left to witness it.
        let bare = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: Vec::new(),
        };
        assert!(excess_row_security_flags(&undeclared, &bare, false).is_empty());
        assert_eq!(
            excess_row_security_flags(&undeclared, &bare, true),
            vec![RowSecurityFlag::NoForce, RowSecurityFlag::Disable]
        );
    }

    #[test]
    fn plan_row_security_reconcile_destructive_adds_only_the_teardown() {
        // The invariant plan_row_security_reconcile's own doc comment
        // states and the Alembic comparator relies on: with every drift
        // category present at once (a missing policy, a drifted one, an
        // orphan, and a force flag not yet applied), the destructive call's
        // statements begin with EXACTLY the non-destructive call's
        // statements, and the tail is destructive-only.
        let mut model = reconcile_model();
        model.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: true,
            policies: vec![
                shorthand_policy(), // drifted below: live command differs
                setting_policy(
                    "rls_ledgerrow_invitee",
                    "n",
                    "pinch.invitee_id",
                    ferro_schema_ir::RowPolicyCommand::All,
                    false,
                ), // missing: no live counterpart at all
            ],
        });
        let live = LiveRowSecurity {
            enabled: true,
            forced: false, // declared force=true, live not forced -> a flag statement
            policies: vec![
                LiveRowPolicy {
                    name: "rls_ledgerrow_ledger_id".to_string(),
                    command: "select".to_string(), // declared "all": drift
                    restrictive: false,
                    using: Some(catalog_fixtures::UUID_SHORTHAND_LIVE.to_string()),
                    with_check: None,
                    roles: public_roles(),
                    ferro_owned: true,
                },
                LiveRowPolicy {
                    name: "rls_ledgerrow_orphan".to_string(),
                    command: "select".to_string(),
                    restrictive: false,
                    using: Some("(true)".to_string()),
                    with_check: None,
                    roles: public_roles(),
                    ferro_owned: true,
                },
            ],
        };

        let non_destructive =
            plan_row_security_reconcile(&model, &live, Dialect::Postgres, false).unwrap();
        let destructive =
            plan_row_security_reconcile(&model, &live, Dialect::Postgres, true).unwrap();

        // Every category actually fired, or this pin would not be exercising
        // what it claims to.
        assert_eq!(
            non_destructive.missing,
            vec!["rls_ledgerrow_invitee".to_string()]
        );
        assert_eq!(
            non_destructive.drifted,
            vec!["rls_ledgerrow_ledger_id".to_string()]
        );
        assert_eq!(destructive.extra, vec!["rls_ledgerrow_orphan".to_string()]);

        // Destructive adds the orphan drops and the teardown, and changes
        // nothing else the decision says.
        assert!(non_destructive.extra == destructive.extra);
        assert_eq!(
            RowSecurityReconcilePlan {
                excess_flags: Vec::new(),
                reports: Vec::new(),
                ..destructive.clone()
            },
            RowSecurityReconcilePlan {
                reports: Vec::new(),
                ..non_destructive.clone()
            }
        );
        assert_eq!(non_destructive.missing_flags, vec![RowSecurityFlag::Force]);
        assert!(non_destructive.excess_flags.is_empty());
    }

    #[test]
    fn a_metadata_rebuild_says_which_raw_body_it_replaced() {
        // The declaration is the truth and the rebuild proceeds — but it
        // carries the declared body, overwriting a live body ferro had just
        // said it could not verify. That must not happen quietly.
        let raw = ferro_schema_ir::SchemaRowPolicy {
            name: "rls_ledgerrow_invitee".to_string(),
            command: ferro_schema_ir::RowPolicyCommand::All,
            restrictive: false,
            expr: ferro_schema_ir::RowPolicyExpr::Raw {
                using: Some("\"n\" BETWEEN 1 AND 5".to_string()),
                with_check: Some("\"n\" BETWEEN 1 AND 5".to_string()),
            },
        };
        let model = ledger_model_with(raw);
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![LiveRowPolicy {
                name: "rls_ledgerrow_invitee".to_string(),
                // Command drift: exact, so this rebuilds.
                command: "select".to_string(),
                restrictive: false,
                using: Some("((n >= 1) AND (n <= 5))".to_string()),
                with_check: None,
                roles: public_roles(),
                ferro_owned: true,
            }],
        };
        let plan = plan_row_security_reconcile(&model, &live, Dialect::Postgres, false).unwrap();
        assert_eq!(plan.drifted, vec!["rls_ledgerrow_invitee".to_string()]);
        assert_eq!(plan.reports.len(), 1);
        assert!(plan.reports[0].text.contains("REPLACED its live raw body"));
        assert!(plan.reports[0].text.contains("BETWEEN 1 AND 5"));
        assert!(plan.reports[0].text.contains("(n >= 1)"));
    }

    #[test]
    fn a_metadata_rebuild_of_a_matching_raw_body_says_nothing_extra() {
        let raw = ferro_schema_ir::SchemaRowPolicy {
            name: "rls_ledgerrow_invitee".to_string(),
            command: ferro_schema_ir::RowPolicyCommand::All,
            restrictive: false,
            expr: ferro_schema_ir::RowPolicyExpr::Raw {
                using: Some("\"n\" > 0".to_string()),
                with_check: Some("\"n\" > 0".to_string()),
            },
        };
        let model = ledger_model_with(raw);
        let live = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![LiveRowPolicy {
                name: "rls_ledgerrow_invitee".to_string(),
                command: "all".to_string(),
                restrictive: true,
                using: Some("(n > 0)".to_string()),
                with_check: Some("(n > 0)".to_string()),
                roles: public_roles(),
                ferro_owned: true,
            }],
        };
        let plan = plan_row_security_reconcile(&model, &live, Dialect::Postgres, false).unwrap();
        assert_eq!(plan.drifted, vec!["rls_ledgerrow_invitee".to_string()]);
        assert!(plan.reports.is_empty(), "{:?}", plan.reports);
    }

    // -----------------------------------------------------------------------
    // Associative chains (#437): Postgres parses a left-nested OR/AND chain
    // into one n-ary BoolExpr and pg_get_constraintdef prints it flat, so a
    // >=3-term check ferro created must normalize equal to its own catalog.
    // Fixtures are real pg_get_constraintdef output (PG 16).
    // -----------------------------------------------------------------------

    fn is_not_null(column: &str) -> ferro_schema_ir::CheckExpr {
        ferro_schema_ir::CheckExpr::IsNotNull {
            column: column.to_string(),
        }
    }

    /// `column > 0`, the comparison operand the mixed-shape pins are built from.
    fn gt0(column: &str) -> ferro_schema_ir::CheckExpr {
        ferro_schema_ir::CheckExpr::Cmp {
            column: column.to_string(),
            op: ferro_schema_ir::CheckCmpOp::Gt,
            other: ferro_schema_ir::CheckOperand::Literal {
                token: "0".to_string(),
            },
        }
    }

    /// `a | b | c | d` in a Check lambda: left-nested, as Python folds it.
    fn left_chain(
        columns: &[&str],
        join: fn(
            Box<ferro_schema_ir::CheckExpr>,
            Box<ferro_schema_ir::CheckExpr>,
        ) -> ferro_schema_ir::CheckExpr,
    ) -> ferro_schema_ir::CheckExpr {
        let mut iter = columns.iter();
        let mut acc = is_not_null(iter.next().expect("at least one column"));
        for column in iter {
            acc = join(Box::new(acc), Box::new(is_not_null(column)));
        }
        acc
    }

    fn or(
        l: Box<ferro_schema_ir::CheckExpr>,
        r: Box<ferro_schema_ir::CheckExpr>,
    ) -> ferro_schema_ir::CheckExpr {
        ferro_schema_ir::CheckExpr::Or { left: l, right: r }
    }

    fn and(
        l: Box<ferro_schema_ir::CheckExpr>,
        r: Box<ferro_schema_ir::CheckExpr>,
    ) -> ferro_schema_ir::CheckExpr {
        ferro_schema_ir::CheckExpr::And { left: l, right: r }
    }

    fn n_ary_pin(rendered: &str, catalog: &str) {
        assert_ne!(
            rendered, catalog,
            "the pin is only meaningful if the raw strings differ"
        );
        assert_eq!(
            normalize_check_definition(catalog),
            normalize_check_definition(rendered),
            "an associative chain's grouping is not a predicate change\n rendered: {rendered}\n catalog:  {catalog}"
        );
    }

    #[test]
    fn three_term_or_chain_normalizes_equal_to_catalog() {
        let rendered = render_check_expr(&left_chain(&["a", "b", "c"], or));
        assert_eq!(
            rendered,
            "((\"a\" IS NOT NULL) OR (\"b\" IS NOT NULL)) OR (\"c\" IS NOT NULL)"
        );
        n_ary_pin(
            &rendered,
            "CHECK (((a IS NOT NULL) OR (b IS NOT NULL) OR (c IS NOT NULL)))",
        );
    }

    #[test]
    fn four_term_or_chain_normalizes_equal_to_catalog() {
        let rendered = render_check_expr(&left_chain(&["a", "b", "c", "d"], or));
        n_ary_pin(
            &rendered,
            "CHECK (((a IS NOT NULL) OR (b IS NOT NULL) OR (c IS NOT NULL) OR (d IS NOT NULL)))",
        );
    }

    #[test]
    fn five_and_eight_term_chains_normalize_equal_to_catalog() {
        // The pass is recursive over the whole tree, so chain length is
        // unbounded. Real pg_get_constraintdef output for both lengths.
        let rendered = render_check_expr(&left_chain(&["a", "b", "c", "d", "e"], or));
        n_ary_pin(
            &rendered,
            "CHECK (((a IS NOT NULL) OR (b IS NOT NULL) OR (c IS NOT NULL) OR (d IS NOT NULL) OR (e IS NOT NULL)))",
        );
        let rendered =
            render_check_expr(&left_chain(&["a", "b", "c", "d", "e", "f", "g", "h"], and));
        n_ary_pin(
            &rendered,
            "CHECK (((a IS NOT NULL) AND (b IS NOT NULL) AND (c IS NOT NULL) AND (d IS NOT NULL) \
             AND (e IS NOT NULL) AND (f IS NOT NULL) AND (g IS NOT NULL) AND (h IS NOT NULL)))",
        );
    }

    #[test]
    fn three_term_and_chain_normalizes_equal_to_catalog() {
        let rendered = render_check_expr(&left_chain(&["a", "b", "c"], and));
        n_ary_pin(
            &rendered,
            "CHECK (((a IS NOT NULL) AND (b IS NOT NULL) AND (c IS NOT NULL)))",
        );
    }

    #[test]
    fn four_term_and_chain_normalizes_equal_to_catalog() {
        let rendered = render_check_expr(&left_chain(&["a", "b", "c", "d"], and));
        n_ary_pin(
            &rendered,
            "CHECK (((a IS NOT NULL) AND (b IS NOT NULL) AND (c IS NOT NULL) AND (d IS NOT NULL)))",
        );
    }

    #[test]
    fn right_nested_or_chain_is_the_same_predicate_as_flat() {
        // `a | (b | c)`: Postgres keeps the right side nested in the catalog
        // (only the left spine folds). Associativity says it is the same check.
        let rendered = render_check_expr(&or(
            Box::new(is_not_null("a")),
            Box::new(or(Box::new(is_not_null("b")), Box::new(is_not_null("c")))),
        ));
        n_ary_pin(
            &rendered,
            "CHECK (((a IS NOT NULL) OR ((b IS NOT NULL) OR (c IS NOT NULL))))",
        );
        n_ary_pin(
            &rendered,
            "CHECK (((a IS NOT NULL) OR (b IS NOT NULL) OR (c IS NOT NULL)))",
        );
    }

    #[test]
    fn mixed_chains_keep_their_precedence_grouping() {
        // ((a > 0) OR (b > 0) OR (d > 0)) AND (c > 0): the OR spine folds, the AND does not absorb it.
        let rendered = render_check_expr(&and(
            Box::new(or(
                Box::new(or(Box::new(gt0("a")), Box::new(gt0("b")))),
                Box::new(gt0("d")),
            )),
            Box::new(gt0("c")),
        ));
        n_ary_pin(
            &rendered,
            "CHECK ((((a > 0) OR (b > 0) OR (d > 0)) AND (c > 0)))",
        );
        // And the two mixed shapes must NOT collapse into each other.
        let or_of_and = render_check_expr(&or(
            Box::new(and(Box::new(gt0("a")), Box::new(gt0("b")))),
            Box::new(gt0("c")),
        ));
        let and_of_or = render_check_expr(&and(
            Box::new(or(Box::new(gt0("a")), Box::new(gt0("b")))),
            Box::new(gt0("c")),
        ));
        assert_ne!(
            normalize_check_definition(&or_of_and),
            normalize_check_definition(&and_of_or)
        );
        assert_eq!(
            normalize_check_definition("CHECK ((((a > 0) AND (b > 0)) OR (c > 0)))"),
            normalize_check_definition(&or_of_and)
        );
        assert_eq!(
            normalize_check_definition("CHECK ((((a > 0) OR (b > 0)) AND (c > 0)))"),
            normalize_check_definition(&and_of_or)
        );
    }

    #[test]
    fn not_over_a_chain_normalizes_equal_to_catalog() {
        use ferro_schema_ir::CheckExpr;
        let rendered = render_check_expr(&CheckExpr::Not {
            child: Box::new(or(
                Box::new(or(Box::new(gt0("a")), Box::new(gt0("b")))),
                Box::new(gt0("c")),
            )),
        });
        n_ary_pin(&rendered, "CHECK ((NOT ((a > 0) OR (b > 0) OR (c > 0))))");
    }

    #[test]
    fn a_dropped_term_in_a_chain_is_still_drift() {
        let three = render_check_expr(&left_chain(&["a", "b", "c"], or));
        assert_ne!(
            normalize_check_definition("CHECK (((a IS NOT NULL) OR (b IS NOT NULL)))"),
            normalize_check_definition(&three),
        );
        // Same terms, other operator: drift.
        assert_ne!(
            normalize_check_definition(
                "CHECK (((a IS NOT NULL) AND (b IS NOT NULL) AND (c IS NOT NULL)))"
            ),
            normalize_check_definition(&three),
        );
    }

    #[test]
    fn not_and_in_operands_inside_a_chain_normalize_equal_to_catalog() {
        use ferro_schema_ir::CheckExpr;
        // (NOT (a > 0)) | (b > 0) | (c > 0)
        let rendered = render_check_expr(&or(
            Box::new(or(
                Box::new(CheckExpr::Not {
                    child: Box::new(gt0("a")),
                }),
                Box::new(gt0("b")),
            )),
            Box::new(gt0("c")),
        ));
        n_ary_pin(&rendered, "CHECK (((NOT (a > 0)) OR (b > 0) OR (c > 0)))");
        // (k IN ('x', 'y')) | (a > 0) | (b > 0)
        let rendered = render_check_expr(&or(
            Box::new(or(
                Box::new(CheckExpr::In {
                    column: "k".to_string(),
                    values: vec!["'x'".to_string(), "'y'".to_string()],
                }),
                Box::new(gt0("a")),
            )),
            Box::new(gt0("b")),
        ));
        n_ary_pin(
            &rendered,
            "CHECK (((k = ANY (ARRAY['x'::text, 'y'::text])) OR (a > 0) OR (b > 0)))",
        );
    }

    #[test]
    fn nested_mixed_chains_normalize_equal_to_catalog_and_keep_precedence() {
        use ferro_schema_ir::CheckExpr;
        let k_null = || CheckExpr::IsNull {
            column: "k".to_string(),
        };
        // ((a > 0) & (b > 0)) | ((c > 0) & (d > 0)) | (k IS NULL)
        let rendered = render_check_expr(&or(
            Box::new(or(
                Box::new(and(Box::new(gt0("a")), Box::new(gt0("b")))),
                Box::new(and(Box::new(gt0("c")), Box::new(gt0("d")))),
            )),
            Box::new(k_null()),
        ));
        n_ary_pin(
            &rendered,
            "CHECK ((((a > 0) AND (b > 0)) OR ((c > 0) AND (d > 0)) OR (k IS NULL)))",
        );
        // ((a > 0) | (b > 0)) & ((c > 0) | (d > 0)) & (k IS NULL)
        let rendered = render_check_expr(&and(
            Box::new(and(
                Box::new(or(Box::new(gt0("a")), Box::new(gt0("b")))),
                Box::new(or(Box::new(gt0("c")), Box::new(gt0("d")))),
            )),
            Box::new(k_null()),
        ));
        n_ary_pin(
            &rendered,
            "CHECK ((((a > 0) OR (b > 0)) AND ((c > 0) OR (d > 0)) AND (k IS NULL)))",
        );
        // NOT ((a > 0) | (b > 0) | (c > 0)) & (d > 0): the NOT keeps its group.
        let rendered = render_check_expr(&and(
            Box::new(CheckExpr::Not {
                child: Box::new(or(
                    Box::new(or(Box::new(gt0("a")), Box::new(gt0("b")))),
                    Box::new(gt0("c")),
                )),
            }),
            Box::new(gt0("d")),
        ));
        n_ary_pin(
            &rendered,
            "CHECK (((NOT ((a > 0) OR (b > 0) OR (c > 0))) AND (d > 0)))",
        );
        assert_eq!(
            normalize_check_definition(&rendered),
            "(NOT((a >0) OR(b >0) OR(c >0))) AND(d >0)",
            "the NOT operand must stay grouped"
        );
    }

    #[test]
    fn two_term_shapes_are_unchanged_by_the_chain_pass() {
        let two = render_check_expr(&left_chain(&["a", "b"], or));
        assert_eq!(
            normalize_check_definition(&two),
            "(a IS NOT NULL) OR(b IS NOT NULL)"
        );
        assert_eq!(
            normalize_check_definition("CHECK ((NOT (NOT (a > 0))))"),
            "NOT(NOT(a >0))"
        );
    }

    // -----------------------------------------------------------------------
    // Text comparisons (follow-up to #528): Postgres resolves a comparison of
    // a `varchar` column with a string literal through the `text` operator,
    // so `pg_get_constraintdef` prints the column as `(name)::text` and the
    // literal as `''::text`. A cast on a lone operand is display, not
    // predicate, so it folds away with its display parentheses. Every
    // catalog string below is real `pg_get_constraintdef` output (Postgres
    // 16; `name`/`code`/`status` are `varchar`, `t` is `text`).
    // -----------------------------------------------------------------------

    fn text_cast_pin(rendered: &str, catalog: &str) {
        assert_ne!(
            rendered, catalog,
            "the pin is only meaningful if the raw strings differ"
        );
        assert_eq!(
            normalize_check_definition(catalog),
            normalize_check_definition(rendered),
            "a text cast is not a predicate change\n rendered: {rendered}\n catalog:  {catalog}"
        );
    }

    fn cmp_literal(
        column: &str,
        op: ferro_schema_ir::CheckCmpOp,
        literal: &str,
    ) -> ferro_schema_ir::CheckExpr {
        ferro_schema_ir::CheckExpr::Cmp {
            column: column.to_string(),
            op,
            other: ferro_schema_ir::CheckOperand::Literal {
                token: literal.to_string(),
            },
        }
    }

    #[test]
    fn a_varchar_compared_to_a_string_literal_normalizes_equal_to_catalog() {
        let rendered =
            render_check_expr(&cmp_literal("name", ferro_schema_ir::CheckCmpOp::Ne, "''"));
        assert_eq!(rendered, "\"name\" <> ''");
        text_cast_pin(&rendered, "CHECK (((name)::text <> ''::text))");
        text_cast_pin(&rendered, "((name)::text <> ''::text)");
        text_cast_pin(&rendered, "(name)::text <> ''::text");
    }

    #[test]
    fn a_text_column_compared_to_a_string_literal_normalizes_equal_to_catalog() {
        let rendered = render_check_expr(&cmp_literal("t", ferro_schema_ir::CheckCmpOp::Ne, "''"));
        text_cast_pin(&rendered, "CHECK ((t <> ''::text))");
    }

    #[test]
    fn a_varchar_compared_to_a_text_column_normalizes_equal_to_catalog() {
        let rendered = render_check_expr(&ferro_schema_ir::CheckExpr::Cmp {
            column: "name".to_string(),
            op: ferro_schema_ir::CheckCmpOp::Eq,
            other: ferro_schema_ir::CheckOperand::Column {
                name: "t".to_string(),
            },
        });
        text_cast_pin(&rendered, "CHECK (((name)::text = t))");
    }

    #[test]
    fn a_like_with_a_literal_normalizes_equal_to_catalog() {
        // Postgres also prints LIKE as its operator spelling `~~`.
        let rendered = render_check_expr(&ferro_schema_ir::CheckExpr::Like {
            column: "code".to_string(),
            pattern: "'A%'".to_string(),
        });
        text_cast_pin(&rendered, "CHECK (((code)::text ~~ 'A%'::text))");
        let text_rendered = render_check_expr(&ferro_schema_ir::CheckExpr::Not {
            child: Box::new(ferro_schema_ir::CheckExpr::Like {
                column: "t".to_string(),
                pattern: "'z%'".to_string(),
            }),
        });
        text_cast_pin(&text_rendered, "CHECK ((NOT (t ~~ 'z%'::text)))");
    }

    #[test]
    fn an_in_list_of_text_literals_normalizes_equal_to_catalog() {
        let text_rendered = render_check_expr(&ferro_schema_ir::CheckExpr::In {
            column: "t".to_string(),
            values: vec!["'x'".to_string(), "'y'".to_string()],
        });
        text_cast_pin(
            &text_rendered,
            "CHECK ((t = ANY (ARRAY['x'::text, 'y'::text])))",
        );
        let varchar_rendered = render_check_expr(&ferro_schema_ir::CheckExpr::In {
            column: "status".to_string(),
            values: vec!["'draft'".to_string(), "'active'".to_string()],
        });
        text_cast_pin(
            &varchar_rendered,
            "CHECK (((status)::text = ANY ((ARRAY['draft'::character varying, 'active'::character varying])::text[])))",
        );
    }

    #[test]
    fn a_text_comparison_inside_a_connective_normalizes_equal_to_catalog() {
        let rendered = render_check_expr(&and(
            Box::new(cmp_literal("name", ferro_schema_ir::CheckCmpOp::Ne, "''")),
            Box::new(cmp_literal("t", ferro_schema_ir::CheckCmpOp::Eq, "'q'")),
        ));
        text_cast_pin(
            &rendered,
            "CHECK ((((name)::text <> ''::text) AND (t = 'q'::text)))",
        );
    }

    #[test]
    fn a_literal_coerced_to_its_column_type_normalizes_equal_to_catalog() {
        // `price` is numeric, `c` is char(3).
        let rendered =
            render_check_expr(&cmp_literal("price", ferro_schema_ir::CheckCmpOp::Gt, "10"));
        text_cast_pin(&rendered, "CHECK ((price > (10)::numeric))");
        let bpchar = render_check_expr(&cmp_literal("c", ferro_schema_ir::CheckCmpOp::Ne, "''"));
        text_cast_pin(&bpchar, "CHECK ((c <> ''::bpchar))");
    }

    #[test]
    fn a_cast_ferro_did_not_write_is_drift() {
        // Declared `price > 10`; hand-edited to `price::integer > 10`. Real
        // catalog text: a non-text cast on a column is predicate, not display.
        let model = transfer_model_with_checks(
            vec![ferro_schema_ir::SchemaTableCheck {
                name: "ck_transfer_priced".to_string(),
                predicate: cmp_literal("price", ferro_schema_ir::CheckCmpOp::Gt, "10"),
            }],
            vec![],
        );
        let live = [(
            "ck_transfer_priced".to_string(),
            "CHECK (((price)::integer > 10))".to_string(),
        )];
        assert_eq!(
            drifted_check_names(&declared_check_bodies(&model), &live),
            vec!["ck_transfer_priced".to_string()]
        );
        // A cast on a compound operand keeps its cast and its grouping; the
        // literal coercion inside it still folds.
        assert_eq!(
            normalize_check_definition("CHECK ((((price + (1)::numeric))::integer > 0))"),
            "((price +1)):: integer >0"
        );
        assert_ne!(
            normalize_check_definition("CHECK ((((price + (1)::numeric))::integer > 0))"),
            normalize_check_definition("(\"price\" + 1) > 0"),
        );
    }

    #[test]
    fn a_changed_text_literal_is_still_drift() {
        let rendered =
            render_check_expr(&cmp_literal("name", ferro_schema_ir::CheckCmpOp::Ne, "''"));
        assert_ne!(
            normalize_check_definition("CHECK (((name)::text <> 'x'::text))"),
            normalize_check_definition(&rendered),
            "folding the cast must not fold the literal"
        );
        assert_ne!(
            normalize_check_definition("CHECK (((name)::text = ''::text))"),
            normalize_check_definition(&rendered),
            "folding the cast must not fold the operator"
        );
    }

    // -----------------------------------------------------------------------
    // Plan reports (ADR-0050): one pin per builder — its kind, its subject,
    // whether it recurs, and the sentence it has always printed, byte for
    // byte. A reader acts on the kind; a person reads the text.
    // -----------------------------------------------------------------------

    fn report(kind: ReportKind, subject: Subject, recurs: bool, text: &str) -> Report {
        Report {
            kind,
            subject,
            text: text.to_string(),
            recurs,
        }
    }

    fn names(names: &[&str]) -> Vec<String> {
        names.iter().map(|name| name.to_string()).collect()
    }

    #[test]
    fn a_foreign_fk_drift_report_names_the_column_and_the_constraint() {
        assert_eq!(
            foreign_fk_drift_warning(
                "account",
                "connection_id",
                "account_connection_id_fkey",
                ("connection", "NO ACTION"),
                ("connection", "CASCADE"),
            ),
            report(
                ReportKind::ForeignFkDrift {
                    column: "connection_id".into(),
                    name: "account_connection_id_fkey".into(),
                },
                Subject::column("account", "connection_id"),
                false,
                "Foreign key on 'account.connection_id' drifts from the model (live: REFERENCES \
                 connection ON DELETE NO ACTION; declared: REFERENCES connection ON DELETE \
                 CASCADE), but the live constraint 'account_connection_id_fkey' is not \
                 ferro-owned, so it is left untouched. Migrate it manually or with Alembic.",
            )
        );
    }

    #[test]
    fn the_row_security_reports_recur_and_name_their_kind() {
        let live_on = LiveRowSecurity {
            enabled: true,
            forced: true,
            policies: vec![live_shorthand_policy()],
        };
        let mut undeclared = reconcile_model();
        undeclared.row_security = None;
        assert_eq!(
            dropped_row_security_warning(&undeclared, &live_on),
            Some(report(
                ReportKind::DroppedRowSecurity,
                Subject::table("ledgerrow"),
                true,
                "Table 'ledgerrow' has row-level security enabled in the database, but the \
                 model no longer declares __ferro_rls__. Ferro never disables row security on \
                 migrate_updates — the table keeps filtering rows, and any ferro-owned policy \
                 keeps applying. Restore the declaration, or tear it down with \
                 migrate_destructive=True.",
            ))
        );
        assert_eq!(
            foreign_row_policy_warning("ledgerrow", &names(&["admin_all"])),
            Some(report(
                ReportKind::ForeignPolicies {
                    names: names(&["admin_all"]),
                },
                Subject::table("ledgerrow"),
                true,
                "Table 'ledgerrow' carries row policy/policies 'admin_all' that ferro does not \
                 own (their names do not start with 'rls_'). They still filter rows and compose \
                 with the declared policies. Ferro never alters or drops them.",
            ))
        );
        assert_eq!(
            extra_row_policy_names_warning("ledgerrow", &names(&["rls_ledgerrow_gone"])),
            Some(report(
                ReportKind::ExtraPolicies {
                    names: names(&["rls_ledgerrow_gone"]),
                },
                Subject::table("ledgerrow"),
                true,
                "Table 'ledgerrow' has row policy/policies 'rls_ledgerrow_gone' that the model \
                 no longer declares. They are still filtering rows. Ferro leaves them in place \
                 unless you pass migrate_destructive=True — dropping a policy removes \
                 protection, so it is never automatic.",
            ))
        );
        assert_eq!(
            unverifiable_row_policy_warning(
                "ledgerrow",
                "rls_ledgerrow_raw",
                "USING (a)",
                "USING (b)"
            ),
            report(
                ReportKind::UnverifiablePolicy {
                    name: "rls_ledgerrow_raw".into(),
                },
                Subject::table("ledgerrow"),
                true,
                "Row policy 'rls_ledgerrow_raw' on table 'ledgerrow' is declared with a raw \
                 using=/with_check= expression whose live definition no longer matches the \
                 declaration as ferro reads it.\n  declared: USING (a)\n  live:     USING \
                 (b)\nPostgres stores its own rewriting of raw SQL, so ferro cannot tell an \
                 edited expression from a re-spelled one and does NOT rebuild it. If you \
                 changed the declaration, apply it with a reviewed migration (or drop the \
                 policy and reconnect, and ferro will create it from the declaration).",
            )
        );
        assert_eq!(
            row_policy_body_replaced_warning(
                "ledgerrow",
                "rls_ledgerrow_raw",
                "USING (a)",
                "USING (b)"
            ),
            report(
                ReportKind::PolicyBodyReplaced {
                    name: "rls_ledgerrow_raw".into(),
                },
                Subject::table("ledgerrow"),
                true,
                "Row policy 'rls_ledgerrow_raw' on table 'ledgerrow' was rebuilt because its \
                 metadata (command, permissive/restrictive, clauses or roles) no longer matched \
                 the declaration, and the rebuild REPLACED its live raw body with the declared \
                 one.\n  declared: USING (a)\n  live was:  USING (b)\nFerro cannot tell an \
                 edited raw expression from Postgres's own re-spelling of it, so if the live \
                 body held a change that is not in your model, it is gone. Re-apply it in the \
                 declaration.",
            )
        );
        assert_eq!(
            row_security_teardown_warning(
                "ledgerrow",
                &names(&["rls_ledgerrow_gone"]),
                &[RowSecurityFlag::Disable],
            ),
            Some(report(
                ReportKind::RowSecurityTeardown {
                    names: names(&["rls_ledgerrow_gone"]),
                },
                Subject::table("ledgerrow"),
                true,
                "migrate_destructive tore down row security on table 'ledgerrow': dropped row \
                 policy/policies 'rls_ledgerrow_gone'; disabled ROW LEVEL SECURITY. Rows on \
                 this table are no longer filtered by the artifacts ferro owned.",
            ))
        );
        assert_eq!(
            row_security_migrator_warning(&names(&["ledgerrow"])),
            Some(report(
                ReportKind::RowSecurityUnderMigrator,
                Subject::Modelset,
                true,
                "The connected role is neither a superuser nor BYPASSRLS, and this migration \
                 touches table(s) 'ledgerrow' with FORCE ROW LEVEL SECURITY. Row policies apply \
                 to the migrating role too, so a backfill or data step can silently see and \
                 update zero rows. Migrate as a role with BYPASSRLS if this pass moves data.",
            ))
        );
        // The reconcile decision carries the same reports, every one recurring.
        let plan =
            plan_row_security_reconcile(&undeclared, &live_on, Dialect::Postgres, false).unwrap();
        assert!(plan.reports.iter().all(|report| report.recurs));
        assert_eq!(
            plan.reports.first().map(|report| &report.kind),
            Some(&ReportKind::DroppedRowSecurity)
        );
    }

    #[test]
    fn the_row_security_skip_reports_on_a_new_table_and_recurs_on_an_existing_one() {
        let mut model = rls_model(vec![col_with_db_type("ledger_id", "uuid", None, None)]);
        model.row_security = Some(ferro_schema_ir::SchemaRowSecurity {
            force: false,
            policies: Vec::new(),
        });
        let skipped = "Table 'ledgerrow' declares __ferro_rls__, but row-level security is a \
                       PostgreSQL-only feature: the table is created without its policies and \
                       rows are NOT filtered on SQLite. Run against PostgreSQL for enforcement.";
        let created = row_security_statements(&model, Dialect::Sqlite)
            .unwrap()
            .warning;
        assert_eq!(
            created,
            Some(report(
                ReportKind::RowSecuritySkipped,
                Subject::table("ledgerrow"),
                false,
                skipped,
            ))
        );
        assert!(
            !created.as_ref().is_some_and(Report::blocks),
            "the table is created"
        );
        assert_eq!(
            row_security_existing_table_warning(&model, Dialect::Sqlite),
            Some(report(
                ReportKind::RowSecuritySkipped,
                Subject::table("ledgerrow"),
                true,
                skipped,
            ))
        );
        assert_eq!(
            row_security_existing_table_warning(&model, Dialect::Postgres),
            Some(report(
                ReportKind::RowSecuritySkipped,
                Subject::table("ledgerrow"),
                true,
                "Table 'ledgerrow' declares __ferro_rls__, but the table already exists and \
                 the create pass never alters an existing table. Its row-security \
                 flags and policies were NOT applied — rows are NOT filtered. Connect with \
                 migrate_updates=True to reconcile them, or apply them with a reviewed \
                 migration.",
            ))
        );
    }

    #[test]
    fn a_sqlite_in_place_report_blocks_and_names_the_change() {
        const FIX: &str = "To make this change, rebuild the table by hand (create it under a \
             new name as the models declare it, copy the rows, drop the old table, rename the \
             new one); or, if the models can be put back to what the database holds, adopt \
             migrations there (`ferro migrate new`, then `ferro migrate baseline`) and generate \
             this change as the next migration.";
        let model = transfer_model_with_checks(
            vec![transfer_at_most_one_outflow_check()],
            vec![account_role_column_check()],
        );
        let add = render_check_addition(
            "transfer",
            &model,
            "ck_transfer_at_most_one_outflow",
            Dialect::Sqlite,
            ConstraintMode::Plain,
        )
        .unwrap()
        .warning
        .unwrap();
        assert_eq!(
            add,
            report(
                ReportKind::SqliteInPlace {
                    what: InPlaceChange::AddCheck,
                },
                Subject::table("transfer"),
                false,
                &format!(
                    "Table check 'ck_transfer_at_most_one_outflow' is declared on 'transfer' \
                     but missing from the live table, and SQLite cannot add a table constraint \
                     to an existing table (it requires a full table rebuild). The invariant is \
                     not database-enforced. {FIX}"
                ),
            )
        );
        assert!(add.blocks());
        let rebuild = render_check_rebuild(
            "transfer",
            &model,
            "ck_transfer_kind",
            Dialect::Sqlite,
            ConstraintMode::Plain,
        )
        .unwrap()
        .warning
        .unwrap();
        assert_eq!(
            rebuild.kind,
            ReportKind::SqliteInPlace {
                what: InPlaceChange::RebuildCheck,
            }
        );
        assert_eq!(
            rebuild.text,
            format!(
                "CHECK constraint 'ck_transfer_kind' on table 'transfer' has a declared body \
                 that differs from the live constraint, and SQLite cannot alter constraints in \
                 place (it requires a full table rebuild). The live body remains. {FIX}"
            )
        );
        let drop = render_check_drop("transfer", "ck_transfer_orphan", Dialect::Sqlite)
            .warning
            .unwrap();
        assert_eq!(
            drop,
            report(
                ReportKind::SqliteInPlace {
                    what: InPlaceChange::DropCheck,
                },
                Subject::table("transfer"),
                false,
                &format!(
                    "CHECK constraint 'ck_transfer_orphan' on table 'transfer' is no longer \
                     declared, and SQLite cannot drop a table constraint in place (it requires \
                     a full table rebuild). The live constraint remains. {FIX}"
                ),
            )
        );
    }

    #[test]
    fn a_primary_key_kept_report_blocks_and_a_planner_report_never_does() {
        let kept = primary_key_kept_warning("doc", &names(&["slug"]), &names(&["id"]));
        assert_eq!(
            kept,
            report(
                ReportKind::PrimaryKeyKept,
                Subject::table("doc"),
                false,
                "Table 'doc' declares primary key (slug) but its primary key is (id). A primary \
                 key cannot be changed in place, so the live key remains; generate a reviewed \
                 migration with `ferro migrate new`.",
            )
        );
        assert!(kept.blocks());
        let leftover = extra_check_names_warning("transfer", &names(&["ck_transfer_orphan"]));
        assert!(!leftover.is_some_and(|report| report.blocks()));
    }

    #[test]
    fn an_enum_type_move_report_is_the_recipe_and_blocks() {
        let moved = enum_type_move_report("author", "mood", None);
        assert_eq!(
            moved,
            report(
                ReportKind::EnumTypeMove,
                Subject::column("author", "mood"),
                false,
                "\"author\".\"mood\" moves to or from a native enum type, which no statement \
                 converts in place: add a column of the new type, copy the values across in a \
                 data step (ferro migrate new --data-step …), then drop the old column",
            )
        );
        // A move to an enum type can also keep its values in a text column.
        assert_eq!(
            enum_type_move_report("author", "mood", Some("text")).text,
            format!(
                "{}; or keep the values in a text column by declaring the field with \
                 db_type=\"text\"",
                moved.text
            )
        );
        assert_eq!(
            string_storage_token(CanonicalType::Varchar(None)).as_deref(),
            Some("text")
        );
        assert_eq!(
            string_storage_token(CanonicalType::Varchar(Some(40))).as_deref(),
            Some("varchar(40)")
        );
        assert_eq!(string_storage_token(CanonicalType::Integer), None);
        assert!(moved.blocks());
        assert_eq!(
            serde_json::to_value(&moved).unwrap()["kind"],
            serde_json::json!("EnumTypeMove")
        );
    }

    #[test]
    fn a_report_serializes_its_kind_as_a_name_or_a_tagged_object() {
        let leftover = extra_check_names_warning("t", &names(&["ck_t_old"])).unwrap();
        let wire = serde_json::to_value(&leftover).unwrap();
        assert_eq!(
            wire["kind"],
            serde_json::json!({"LeftoverChecks": {"names": ["ck_t_old"]}})
        );
        assert_eq!(
            wire["subject"],
            serde_json::json!({"scope": "table", "table": "t"})
        );
        assert_eq!(wire["recurs"], serde_json::json!(false));
        assert_eq!(wire["blocks"], serde_json::json!(false));
        assert_eq!(wire["text"], serde_json::json!(leftover.text));
        let kept = serde_json::to_value(primary_key_kept_warning("t", &[], &[])).unwrap();
        assert_eq!(kept["kind"], serde_json::json!("PrimaryKeyKept"));
        // `blocks` on the wire is the one `Report::blocks`, never re-derived.
        assert_eq!(kept["blocks"], serde_json::json!(true));
        let refused = hint_refusal_warning(&HintError::OldStillDeclared {
            table: "t".into(),
            field: Some("b".into()),
            old: "a".into(),
            join_table: false,
        });
        let wire = serde_json::to_value(&refused).unwrap();
        assert_eq!(
            wire["kind"],
            serde_json::json!({"HintRefused": {"OldStillDeclared": {
                "table": "t", "field": "b", "old": "a"
            }}})
        );
        assert_eq!(
            wire["subject"],
            serde_json::json!({"scope": "column", "table": "t", "column": "b"})
        );
    }

    #[test]
    fn the_pass_operational_reports_recur_and_keep_their_sentences() {
        let waiting = run_lock_wait_warning("migrate()");
        assert_eq!(waiting.kind, ReportKind::RunLockWait);
        assert_eq!(waiting.subject, Subject::Modelset);
        assert!(waiting.recurs && !waiting.blocks());
        assert_eq!(
            waiting.text,
            "migrate() is waiting: another ferro migration run or auto-migrate pass holds the \
             run lock on this database. It goes on once that one finishes."
        );
        let retry = ddl_lock_retry_warning(
            Subject::enum_type("status"),
            "waiting for a lock (attempt 1 of 10, retry in 1s)",
        );
        assert_eq!(retry.kind, ReportKind::DdlLockRetry);
        assert_eq!(retry.subject, Subject::enum_type("status"));
        assert!(retry.recurs && !retry.blocks());
        assert_eq!(
            retry.text,
            "migrating 'status': waiting for a lock (attempt 1 of 10, retry in 1s)"
        );
    }
}
