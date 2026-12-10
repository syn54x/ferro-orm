//! Versioned intermediate representation (IR) types for Ferro schema, query, and codec contracts.
//!
//! Python builds IR envelopes and passes them across the FFI boundary as JSON. Rust deserializes
//! into these types for query planning, shadow comparisons, and (eventually) full IR-first DDL.
//! Fixture round-trip tests in this crate pin wire stability for `tests/fixtures/ir_vectors/`.

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

mod present_option {
    use serde::{Deserialize, Deserializer};

    pub fn deserialize<'de, D, T>(deserializer: D) -> Result<Option<Option<T>>, D::Error>
    where
        D: Deserializer<'de>,
        T: Deserialize<'de>,
    {
        Option::<T>::deserialize(deserializer).map(Some)
    }
}

/// Tagged envelope wrapping any Ferro IR payload.
///
/// Every IR document on the wire carries a kind and version so consumers can reject unknown
/// formats before interpreting `payload`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct IrEnvelope<T> {
    /// Discriminator for the payload shape (e.g. `"schema"`, `"query"`, `"codec"`).
    pub ir_kind: String,
    /// Monotonic schema version for `ir_kind`; bump when the payload contract changes.
    pub ir_version: u32,
    /// The deserialized IR body.
    pub payload: T,
}

/// Schema IR: registered models and their table-level artifacts.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SchemaIrPayload {
    /// When true, column `db_type` tokens are backend-neutral until lowered by an emitter.
    pub dialect_agnostic: bool,
    /// One entry per registered model, in registration order.
    pub models: Vec<SchemaModel>,
}

/// One model's logical schema as emitted from Python.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SchemaModel {
    /// PascalCase model class name (e.g. `"User"`).
    pub model_name: String,
    /// Physical table name (typically `model_name.to_lowercase()`).
    pub table_name: String,
    /// Column definitions in declaration order.
    pub columns: Vec<SchemaColumn>,
    /// Outgoing foreign keys from this table.
    pub foreign_keys: Vec<SchemaForeignKey>,
    /// Non-unique indexes (single- and multi-column).
    pub indexes: Vec<SchemaIndex>,
    /// Unique constraints (single- and multi-column).
    pub uniques: Vec<SchemaUnique>,
    /// Check constraints (`db_check=True` and similar).
    pub checks: Vec<SchemaCheck>,
    /// Table-level CHECK constraints (`Check(suffix, predicate)`).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub table_checks: Vec<SchemaTableCheck>,
    /// Row security declaration (`__ferro_rls__`), absent when undeclared.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub row_security: Option<SchemaRowSecurity>,
    /// Rename hint (`__ferro_renamed_from__`, schema `ir_version` 2): the
    /// table this model's table was called before (ADR-0032). Absent when
    /// undeclared. Not a schema change by itself: the generator renders a
    /// rename only while the previous snapshot holds this name and lacks
    /// `table_name`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub renamed_from: Option<String>,
}

/// A model's row security declaration: the table flags plus its row policies.
///
/// Absent (not empty) when the model declares no `__ferro_rls__`, so every
/// existing model's envelope — and therefore its fingerprint — is unchanged.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct SchemaRowSecurity {
    /// `ALTER TABLE ... FORCE ROW LEVEL SECURITY` — binds the table owner too.
    pub force: bool,
    /// Declared policies in declaration order.
    pub policies: Vec<SchemaRowPolicy>,
}

/// One row policy: its canonical live name, scope, and expression source.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct SchemaRowPolicy {
    /// Canonical live policy name (`rls_<table>_<name>`).
    pub name: String,
    /// The command the policy applies to.
    pub command: RowPolicyCommand,
    /// `true` renders `AS RESTRICTIVE` (AND-composition); `false` is permissive.
    pub restrictive: bool,
    /// Where the USING / WITH CHECK expressions come from.
    pub expr: RowPolicyExpr,
}

/// The command a row policy is scoped to (`FOR <command>`).
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum RowPolicyCommand {
    All,
    Select,
    Insert,
    Update,
    Delete,
}

/// A row policy's expression source.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "kind")]
pub enum RowPolicyExpr {
    /// Column/setting shorthand: ferro renders the `NULLIF(current_setting(...))`
    /// comparison, casting to the column's own storage type.
    #[serde(rename = "setting")]
    Setting {
        /// The model column compared against the setting.
        column: String,
        /// The custom Postgres setting (GUC) key carrying the scope value.
        setting: String,
    },
    /// Raw SQL escape hatch: the author's own expressions, rendered verbatim.
    #[serde(rename = "raw")]
    Raw {
        /// `USING (...)` expression, when declared.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        using: Option<String>,
        /// `WITH CHECK (...)` expression, when declared.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        with_check: Option<String>,
    },
}

/// One column in schema IR.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SchemaColumn {
    /// SQL column name.
    pub name: String,
    /// Pydantic JSON Schema type family (e.g. `"string"`, `"integer"`).
    pub logical_type: String,
    /// Canonical storage token. Present only for columns with an explicit `db_type=`;
    /// `None` means "derive storage from `logical_type`/`format`".
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub db_type: Option<String>,
    /// `true` when the user set an explicit `db_type=` on the field.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub db_type_explicit: Option<bool>,
    /// Whether the column allows SQL `NULL`.
    pub nullable: bool,
    /// Primary-key column flag.
    pub primary_key: bool,
    /// Autoincrement / serial semantics for integer PKs.
    pub autoincrement: bool,
    /// Single-column `unique=True`.
    pub unique: bool,
    /// Single-column `index=True`.
    pub index: bool,
    /// Server-side default as JSON (scalar literals only on the wire).
    pub default: Option<Value>,
    /// Pydantic `format` when present (`uuid`, `date-time`, …).
    pub format: Option<String>,
    /// Allowed enum literals when the field is a string enum.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub enum_values: Option<Vec<Value>>,
    /// Postgres native enum type name when applicable.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub enum_type_name: Option<String>,
    /// Live introspection only: column is a Postgres native enum UDT.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub postgres_native_enum: bool,
    /// Rename hint (`Field(renamed_from=…)`, a foreign-key column's
    /// included; schema `ir_version` 2): the column this one was called
    /// before (ADR-0032). Absent when undeclared.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub renamed_from: Option<String>,
    /// Label rename hints (`__ferro_renamed_labels__` on the column's enum
    /// class; ADR-0032). The IR carries an enum's declaration on each column
    /// of it, as it does `enum_values`, so every column of the type carries the
    /// same hints. Absent when undeclared.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub enum_renamed_labels: Option<SchemaRenamedLabels>,
    /// Retired labels (`__ferro_retired_labels__` on the column's enum class;
    /// ADR-0053): labels the model no longer writes but the member, the
    /// database type and any check keep. Carried on every column of the
    /// enum, as `enum_values` is; renders no DDL. Absent when undeclared.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub enum_retired_labels: Option<Vec<String>>,
    /// The field's Python `default_factory`, as `module.qualname`
    /// (`uuid.uuid4`): never a server default, but what a generated
    /// backfill gives the rows a new required column finds (ticket #534).
    /// Absent when the field declares none, so an envelope without one is
    /// byte-identical to before.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub default_factory: Option<String>,
    /// Retired column (`Field(retired=True)`, a foreign-key column's
    /// included; ADR-0053): the model no longer reads or
    /// writes it, so it is nullable and no statement the model issues names
    /// it, but it stays in the snapshot and every emitter creates and keeps it
    /// as declared. Not a schema change by itself: the planner sees an
    /// ordinary column. Absent when false, so every existing envelope is
    /// byte-identical.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub retired: bool,
    /// Generated column (`Field(generated=…)`; schema `ir_version` 4,
    /// ADR-0058): the value expression the database computes the column
    /// from on every write. Absent when the column is not generated, so
    /// every other envelope is byte-identical.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub generated: Option<ValueExpr>,
}

/// A value expression over one row's columns (ADR-0059): a generated
/// column's body. Literals carry a pre-rendered SQL token, as checks do.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "kind")]
pub enum ValueExpr {
    /// A column of the same row.
    #[serde(rename = "column")]
    Column { name: String },
    /// A pre-rendered SQL literal token (`1`, `'x'`, `true`).
    #[serde(rename = "literal")]
    Literal { token: String },
    /// An arithmetic operator over two operands.
    #[serde(rename = "binary")]
    Binary {
        op: ValueBinaryOp,
        left: Box<ValueExpr>,
        right: Box<ValueExpr>,
    },
    /// Unary minus.
    #[serde(rename = "negate")]
    Negate { operand: Box<ValueExpr> },
    /// A call of a function in the value function table.
    #[serde(rename = "func")]
    Func { name: String, args: Vec<ValueExpr> },
}

/// Operator of [`ValueExpr::Binary`].
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ValueBinaryOp {
    Add,
    Sub,
    Mul,
    Div,
}

/// An enum class's `__ferro_renamed_labels__` declaration.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct SchemaRenamedLabels {
    /// The enum class declaring them (`OrderStatus`), named in refusals.
    pub enum_class: String,
    /// New label → the label it was before.
    pub labels: BTreeMap<String, String>,
}

/// Foreign-key edge from `column` to `to_table.to_column`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SchemaForeignKey {
    /// The foreign-key column on this table.
    pub column: String,
    /// Referenced table.
    pub to_table: String,
    /// Referenced column (usually the target PK).
    pub to_column: String,
    /// `ON DELETE` action name when set (`CASCADE`, `SET NULL`, …).
    pub on_delete: Option<String>,
    /// Explicit constraint name when provided.
    pub name: Option<String>,
    /// The relation field this foreign key was declared under before, read
    /// from old snapshots (schema `ir_version` 2) and no longer written: a
    /// foreign-key column's rename is its own [`SchemaColumn::renamed_from`],
    /// the hint the planner acts on (ADR-0032 as amended). Absent when
    /// undeclared.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub renamed_from: Option<String>,
}

/// B-tree index definition.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SchemaIndex {
    /// Canonical index name (`idx_<table>_<col>` or composite variant).
    pub name: String,
    /// Indexed columns in order.
    pub columns: Vec<String>,
    /// `true` for `UNIQUE` indexes.
    pub unique: bool,
}

/// Unique constraint (may be backed by a unique index).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SchemaUnique {
    /// Canonical unique name (`uq_<table>_<col>` or composite variant).
    pub name: String,
    /// Constrained columns in order.
    pub columns: Vec<String>,
}

/// `CHECK` constraint on one column (enum `<col> IN (...)` shape).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SchemaCheck {
    /// Canonical check name (`ck_<table>_<col>` for single-column checks).
    pub name: String,
    /// The constrained column (structured — no longer parsed out of a string).
    pub column: String,
    /// Pre-rendered SQL literal tokens for the allowed values, e.g. `["'admin'", "'user'"]`.
    pub values: Vec<String>,
}

/// Table-level CHECK constraint: canonical name plus a structured predicate.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SchemaTableCheck {
    /// Canonical check name (`ck_<table>_<suffix>`).
    pub name: String,
    /// Structured predicate rendered by the shared lowering layer (I-1).
    pub predicate: CheckExpr,
}

/// Structured check predicate — the full vocabulary table checks compile into.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind")]
pub enum CheckExpr {
    /// Boolean AND of two sub-predicates.
    #[serde(rename = "and")]
    And {
        left: Box<CheckExpr>,
        right: Box<CheckExpr>,
    },
    /// Boolean OR of two sub-predicates.
    #[serde(rename = "or")]
    Or {
        left: Box<CheckExpr>,
        right: Box<CheckExpr>,
    },
    /// Boolean NOT of a sub-predicate.
    #[serde(rename = "not")]
    Not { child: Box<CheckExpr> },
    /// Column IS NULL.
    #[serde(rename = "is_null")]
    IsNull { column: String },
    /// Column IS NOT NULL.
    #[serde(rename = "is_not_null")]
    IsNotNull { column: String },
    /// Column comparison against another column or a pre-rendered literal.
    #[serde(rename = "cmp")]
    Cmp {
        column: String,
        op: CheckCmpOp,
        other: CheckOperand,
    },
    /// A comparison of two value expressions (ADR-0059), emitted only when
    /// an operand is not a plain column or literal: a plain comparison stays
    /// [`CheckExpr::Cmp`], so its IR bytes never change.
    #[serde(rename = "compare")]
    Compare {
        left: ValueExpr,
        op: CheckCmpOp,
        right: ValueExpr,
    },
    /// Column membership in a pre-rendered literal list.
    #[serde(rename = "in")]
    In { column: String, values: Vec<String> },
    /// Column LIKE a pre-rendered pattern literal.
    #[serde(rename = "like")]
    Like { column: String, pattern: String },
}

/// Comparison operator for [`CheckExpr::Cmp`].
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum CheckCmpOp {
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
}

/// RHS of [`CheckExpr::Cmp`]: another column or a pre-rendered SQL literal token.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind")]
pub enum CheckOperand {
    /// Another column reference.
    #[serde(rename = "column")]
    Column { name: String },
    /// Pre-rendered SQL literal token (quoted string, number, …).
    #[serde(rename = "literal")]
    Literal { token: String },
}

/// Query IR: filter, sort, pagination, joins, materialization plan, and
/// optional M2M join context.
///
/// `ir_version: 16` (unconditional, no earlier version emitted anywhere —
/// #269, #278, #285, #292, #310, #314, #376, #377, #378, #379, #392, #393, #395, #1099, #1147). `set` is required
/// and always present (`[]` outside updates); `joins` is required and always
/// present (`[]` when the query traverses no relation); every leaf and
/// `order_by` entry carries a `path` (required, `[]` = root model);
/// `materialization` is required — the plan travels with the query as data
/// (ADR-0007), never inferred from a column list. v5 gave `record` fields
/// expression sources (#292, ADR-0009); v6 gave predicate trees the
/// recursive `not` node kind (uniform negation, #310, ADR-0008); v7 adds the
/// recursive `exists` node kind (existence tests, #314, ADR-0007); v8 adds
/// the canonical SET assignment section with literal value expressions;
/// v9 adds the column-ref SET value-expression kind; v10 adds binary
/// `+` / `-` and the `now` clock; v11 adds Postgres ``merge``; v12 requires
/// explicit ``nulls`` on every ``order_by`` term (#392); v13 adds an optional
/// ``after`` position bound on fetch payloads (#393); v14 adds an optional
/// ``before`` position bound (#395); v15 adds the optional ``present`` flag on
/// a ``record`` field, a nested reader's joined row (#1099); v16 lets a
/// ``present`` field read a column on any path, the root included (#1147).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct QueryIrPayload {
    /// Model class name the query targets.
    pub model_name: String,
    /// Root-level predicate nodes (implicitly AND-combined by the planner).
    #[serde(rename = "where")]
    pub where_clause: Vec<QueryNode>,
    /// Ordered root-column assignments (`[]` for non-update query verbs).
    #[serde(rename = "set")]
    pub set_assignments: Vec<QuerySetAssignment>,
    /// `ORDER BY` clauses in application order.
    pub order_by: Vec<QueryOrderBy>,
    /// `LIMIT` key presence and value. Fetch/count payloads carry the key
    /// (`null` when unset); mutating payloads omit it entirely.
    #[serde(
        default,
        deserialize_with = "present_option::deserialize",
        skip_serializing_if = "Option::is_none"
    )]
    pub limit: Option<Option<u64>>,
    /// `OFFSET` key presence and value, with the same verb policy as `limit`.
    #[serde(
        default,
        deserialize_with = "present_option::deserialize",
        skip_serializing_if = "Option::is_none"
    )]
    pub offset: Option<Option<u64>>,
    /// Exclusive position bound (`after`). Omitted when unset — fetch payloads
    /// carry it only when paging from a position; count and mutating payloads
    /// omit it (v13, #393).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub after: Option<Vec<QueryValue>>,
    /// Exclusive previous-page bound (`before`). Omitted when unset, same
    /// policy as `after` (v14, #395). Combined with `after` is a loud error.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub before: Option<Vec<QueryValue>>,
    /// Many-to-many join metadata JSON, deserialized into [`M2mContext`] downstream.
    pub m2m: Option<Value>,
    /// Relation joins collected from traversal (`[]` until #270 renders them).
    pub joins: Vec<QueryJoin>,
    /// What the query's result columns become (required in v3, ADR-0007).
    pub materialization: Materialization,
}

/// One ordered root-column assignment in the canonical QueryIR SET section.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct QuerySetAssignment {
    /// Unqualified target column name.
    pub column: String,
    /// Clause-agnostic value expression assigned to the target.
    pub value: QueryValueExpr,
}

/// A value-producing expression. v8 landed the literal arm; v9 adds a
/// root column copy; v10 adds binary ``+`` / ``-`` and ``now``; v11 adds
/// Postgres ``merge``. ``.concat()`` is not shipped yet.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind")]
pub enum QueryValueExpr {
    /// A typed bound literal.
    #[serde(rename = "literal")]
    Literal { value: QueryValue },
    /// An unqualified root-column copy (`SET bonus = score`).
    #[serde(rename = "column")]
    Column { column: String },
    /// Binary addition (`SET n = n + $1`, `SET n = a + b`).
    #[serde(rename = "add")]
    Add {
        left: Box<QueryValueExpr>,
        right: Box<QueryValueExpr>,
    },
    /// Binary subtraction (`SET n = n - $1`).
    #[serde(rename = "sub")]
    Sub {
        left: Box<QueryValueExpr>,
        right: Box<QueryValueExpr>,
    },
    /// The database clock (`SET updated_at = CURRENT_TIMESTAMP`).
    #[serde(rename = "now")]
    Now,
    /// Postgres shallow object merge (`SET turns = COALESCE(turns, '{}') || $1::jsonb`).
    #[serde(rename = "merge")]
    Merge {
        left: Box<QueryValueExpr>,
        right: Box<QueryValueExpr>,
    },
}

/// A query's materialization plan (ADR-0007): what its result columns become.
///
/// Every v4 query carries exactly one plan. `root_instances` is complete
/// root-model rows hydrated into model instances — the default and the only
/// plan the non-projecting walkers accept. `record` is partial selects: a
/// typed column subset decoded into projected records (#279). `instances` is
/// loaded instance graphs (joined-row hydration, #284): the root rows plus
/// every included relation path's complete hop rows, hydrated into a
/// loaded graph.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind")]
pub enum Materialization {
    /// Complete root-model instances — one full row per result (the default).
    #[serde(rename = "root_instances")]
    RootInstances,
    /// Projected records: a typed column subset decoded into `Row` records.
    #[serde(rename = "record")]
    Record {
        /// Projected fields in selection order.
        fields: Vec<RecordField>,
    },
    /// Loaded instance graphs (joined-row hydration, #284/#286).
    #[serde(rename = "instances")]
    Instances {
        /// Included relation paths, each an ordered hop-fact list from the
        /// root model (the same hop shape as the `joins` section). Nothing
        /// else travels here: every hop of a loaded graph is a complete
        /// row, permanently (the complete-instance invariant, ADR-0008), so
        /// there is no per-path configuration.
        paths: Vec<Vec<QueryJoinHop>>,
    },
}

/// One projected field in a [`Materialization::Record`] plan.
///
/// `name` is declared separately from the source, so output aliases are free
/// (`name` is the alias). A field reads from exactly one source (v5, #292,
/// ADR-0009): a `column` + relation `path` (plain and traversed projection),
/// or an `expr` (aggregations) — never both, never neither, enforced at
/// deserialization via [`RecordFieldWire`]. GROUP BY never travels on the
/// wire: the renderer derives group keys from the plan — every non-`expr`
/// field is a key (ADR-0009).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(try_from = "RecordFieldWire")]
pub struct RecordField {
    /// Output field name on the projected record.
    pub name: String,
    /// Source column the value reads from. `Some` iff `expr` is `None`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub column: Option<String>,
    /// Relation path from the root model to `column`'s table (`[]` = root
    /// model; non-empty paths are traversed projection, #293). Belongs to the
    /// `column` arm: an `expr` field carries its traversal on the expression
    /// itself, so its outer `path` is always `[]`.
    pub path: Vec<String>,
    /// Expression source instead of a column (aggregations, #294/#295).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expr: Option<RecordExpr>,
    /// The field holds whether `column`, on the row `path` reaches, is not
    /// null, read as `column IS NOT NULL`, and never `column`'s value (v15,
    /// #1099). On a joined row's key it says whether that row exists; on the
    /// root path (v16, #1147) whether the row's own foreign key is set. Only
    /// on a `column` field.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub present: bool,
}

/// The expression source of an aggregate record field (v5, #292, ADR-0009).
///
/// Self-contained on the wire: `fn` travels as data (the closed aggregate
/// set), and `path` carries the source column's traversal as ordered hop
/// facts — the same hop shape as the `joins` section — rather than keying
/// into it.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct RecordExpr {
    /// Aggregate function applied to `column`.
    pub r#fn: AggregateFn,
    /// Source column the aggregate reads from.
    pub column: String,
    /// Relation hops from the root model to `column`'s table (`[]` = root
    /// model), in the `joins`-section hop-fact shape.
    pub path: Vec<QueryJoinHop>,
}

/// The closed set of aggregate functions a [`RecordExpr`] may apply
/// (ADR-0009). Carried as data on the wire; an unknown token fails the strict
/// parse naming the supported set.
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum AggregateFn {
    Count,
    Sum,
    Avg,
    Min,
    Max,
}

/// Field-wise wire shape backing [`RecordField`] deserialization, so the
/// exactly-one-source invariant is a parse-time rejection, not a downstream
/// walker check.
#[derive(Debug, Deserialize)]
struct RecordFieldWire {
    name: String,
    #[serde(default)]
    column: Option<String>,
    path: Vec<String>,
    #[serde(default)]
    expr: Option<RecordExpr>,
    #[serde(default)]
    present: bool,
}

impl TryFrom<RecordFieldWire> for RecordField {
    type Error = String;

    fn try_from(wire: RecordFieldWire) -> Result<Self, Self::Error> {
        match (&wire.column, &wire.expr) {
            (Some(_), Some(_)) => Err(format!(
                "record field {:?} carries both `column` and `expr`; \
                 a field reads from exactly one source",
                wire.name
            )),
            (None, None) => Err(format!(
                "record field {:?} carries neither `column` nor `expr`; \
                 a field reads from exactly one source",
                wire.name
            )),
            (None, Some(_)) if !wire.path.is_empty() => Err(format!(
                "record field {:?} carries an `expr` and a non-empty field \
                 `path` {:?}; an expression field's traversal travels on \
                 `expr.path` (hop facts), so its field `path` must be empty",
                wire.name, wire.path
            )),
            _ if wire.present && wire.expr.is_some() => Err(format!(
                "record field {:?} is `present` but carries an `expr`; \
                 presence reads whether a column is not null, so it needs a \
                 `column`",
                wire.name
            )),
            _ => Ok(RecordField {
                name: wire.name,
                column: wire.column,
                path: wire.path,
                expr: wire.expr,
                present: wire.present,
            }),
        }
    }
}

/// One relation JOIN collected from query-time traversal (#270 lands rendering).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct QueryJoin {
    /// `"inner"` (default traversal semantics) or `"left"` (`.left_join`).
    pub join_type: String,
    /// Relation hops from the root model to the joined table, in traversal order.
    pub path: Vec<QueryJoinHop>,
}

/// One hop in a [`QueryJoin`] path: a single FK edge between two tables.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct QueryJoinHop {
    /// Relation field name on the source side of this hop.
    pub relation: String,
    /// Local column the hop joins from (the forward relation's foreign-key column).
    pub from_column: String,
    /// Table this hop joins into.
    pub to_table: String,
    /// Column on `to_table` the hop joins against (usually the target PK).
    pub to_column: String,
}

/// One `ORDER BY` term.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct QueryOrderBy {
    /// Column name or qualified identifier.
    pub column: String,
    /// Sort direction (`"asc"` or `"desc"`, case-insensitive in the planner).
    pub direction: String,
    /// Relation field names from the root model to the ordered column's table;
    /// `[]` = root model (#269 requires this empty until #270 renders joins).
    pub path: Vec<String>,
    /// Required NULLS placement (`"first"` / `"last"` / `"native"`, case-
    /// insensitive in the planner). Every order_by term on the wire carries
    /// this key; Python omitted ``nulls=`` compiles to ``"last"`` (#392).
    pub nulls: String,
}

/// Predicate tree node in query IR: leaf comparison, compound AND/OR, a
/// recursive NOT wrapping any child (uniform negation, v6, ADR-0008), or a
/// recursive existence test over a reverse/M2M relation (v7, ADR-0007).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "node_kind")]
pub enum QueryNode {
    /// Column comparison (`==`, `!=`, `<`, `IN`, …) with a typed RHS.
    #[serde(rename = "leaf")]
    Leaf {
        /// Comparison or membership operator token.
        operator: String,
        /// Left-hand column name.
        column: String,
        /// Typed right-hand value.
        value: QueryValue,
        /// Relation field names from the root model to `column`'s table;
        /// `[]` = root model (#269 requires this empty until #270 renders joins).
        path: Vec<String>,
    },
    /// Binary boolean combination of two child nodes.
    #[serde(rename = "compound")]
    Compound {
        /// `"AND"` or `"OR"`.
        operator: String,
        /// Left subtree.
        left: Box<QueryNode>,
        /// Right subtree.
        right: Box<QueryNode>,
    },
    /// Uniform negation (`~`, ADR-0008): SQL `NOT (...)` over the child.
    /// Fully general — the child may be any node kind, at any depth; there
    /// are no per-operator negative forms on the wire.
    #[serde(rename = "not")]
    Not {
        /// The negated subtree.
        child: Box<QueryNode>,
    },
    /// Existence test on a reverse or M2M relation (ADR-0007): a correlated
    /// `EXISTS (SELECT 1 ...)` at every cardinality. Carries no negation
    /// flag — NOT EXISTS is the `not` node over this one.
    #[serde(rename = "exists")]
    Exists {
        /// Correlation hop path in the `joins`-section hop-fact shape: one
        /// hop for a reverse FK (`FROM child WHERE child.fk = root.pk`), two
        /// for M2M (join table, then target). The first hop's table is the
        /// subquery FROM, correlated to the enclosing scope's alias;
        /// remaining hops render as inner joins inside the subquery.
        hops: Vec<QueryJoinHop>,
        /// Ordinary inner condition tree over the relation's target model
        /// (`[]` = bare test). May itself contain `exists`/`not` nodes —
        /// nesting is recursion, not a second mechanism.
        #[serde(rename = "where")]
        where_clause: Vec<QueryNode>,
        /// Forward-traversal joins the inner tree references (#315),
        /// rendered INSIDE the subquery as inner joins (ADR-0006 traversal
        /// semantics are unchanged there; `left_join` has no inner-lambda
        /// spelling). Absent on the wire when empty — pinned bytes.
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        joins: Vec<QueryJoin>,
    },
}

/// Typed literal or parameter value on the RHS of a leaf predicate.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct QueryValue {
    /// Wire kind discriminator (`"null"`, `"string"`, `"int"`, …).
    pub kind: String,
    /// JSON-encoded value matching `kind`.
    pub value: Value,
}

/// Codec IR: bind/fetch rules and hydration ABI metadata for cross-language parity tests.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CodecIrPayload {
    /// Rules for encoding Python/Rust values into SQL bind parameters.
    pub bind_rules: Vec<CodecBindRule>,
    /// Rules for decoding wire values into Python-facing types.
    pub fetch_rules: Vec<CodecFetchRule>,
    /// How hydrated instances must initialize Pydantic slots (see AGENTS.md I-2).
    pub hydration_abi: HydrationAbi,
}

/// Maps a logical column type to wire and null bind kinds.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CodecBindRule {
    /// Pydantic JSON type family.
    pub logical_type: String,
    /// Canonical `db_type` token.
    pub db_type: String,
    /// Bind kind for non-null values.
    pub non_null_wire_kind: String,
    /// Bind kind for SQL `NULL` (typed null binds on Postgres).
    pub null_wire_kind: String,
}

/// Maps a stored SQL type to wire and Python kinds after fetch.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CodecFetchRule {
    /// Canonical or declared SQL type token.
    pub db_type: String,
    /// Kind on the Rust wire (`EngineValue` family).
    pub wire_kind: String,
    /// Python type name after hydration (`str`, `int`, `datetime`, …).
    pub python_kind: String,
}

/// Contract for direct-to-dict hydration without calling `BaseModel.__init__`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct HydrationAbi {
    /// Construction mode (`"direct_dict"` today).
    pub constructor_mode: String,
    /// Pydantic slot names that must be initialized on every hydrated instance.
    pub required_slots: Vec<String>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn schema_rename_hints_v2_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/schema_rename_hints_v2.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("schema fixture must parse");
        let ir = parsed.get("ir").cloned().expect("fixture must contain ir");
        let envelope: IrEnvelope<SchemaIrPayload> =
            serde_json::from_value(ir.clone()).expect("schema IR v2 must deserialize");
        assert_eq!(envelope.ir_version, 2);
        let book = envelope
            .payload
            .models
            .iter()
            .find(|model| model.table_name == "book")
            .expect("book model");
        assert_eq!(book.renamed_from.as_deref(), Some("volume"));
        let hint = |name: &str| {
            book.columns
                .iter()
                .find(|col| col.name == name)
                .and_then(|col| col.renamed_from.as_deref())
        };
        assert_eq!(hint("full_name"), Some("name"));
        assert_eq!(hint("house_id"), Some("press_id"));
        assert_eq!(hint("id"), None);
        assert_eq!(book.foreign_keys[0].renamed_from.as_deref(), Some("press"));
        let encoded = serde_json::to_value(&envelope).expect("schema IR must serialize");
        assert_eq!(encoded, ir, "schema v2 round-trip must not drift");
    }

    #[test]
    fn schema_retired_column_v2_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/schema_retired_column_v2.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("schema fixture must parse");
        let ir = parsed.get("ir").cloned().expect("fixture must contain ir");
        let envelope: IrEnvelope<SchemaIrPayload> =
            serde_json::from_value(ir.clone()).expect("schema IR v2 must deserialize");
        let author = envelope
            .payload
            .models
            .iter()
            .find(|model| model.table_name == "author")
            .expect("author model");
        let retired: Vec<&str> = author
            .columns
            .iter()
            .filter(|col| col.retired)
            .map(|col| col.name.as_str())
            .collect();
        assert_eq!(retired, vec!["bio", "nickname", "team_id"]);
        assert!(
            author
                .columns
                .iter()
                .filter(|col| col.retired)
                .all(|col| col.nullable)
        );
        let encoded = serde_json::to_value(&envelope).expect("schema IR must serialize");
        assert_eq!(encoded, ir, "schema v2 round-trip must not drift");
    }

    #[test]
    fn schema_generated_column_v4_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/schema_generated_column_v4.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("schema fixture must parse");
        let ir = parsed.get("ir").cloned().expect("fixture must contain ir");
        let envelope: IrEnvelope<SchemaIrPayload> =
            serde_json::from_value(ir.clone()).expect("schema IR v4 must deserialize");
        assert_eq!(envelope.ir_version, 4);
        let generated: Vec<_> = envelope.payload.models[0]
            .columns
            .iter()
            .filter_map(|col| col.generated.as_ref().map(|expr| (col.name.as_str(), expr)))
            .collect();
        assert_eq!(
            generated,
            [(
                "direction",
                &ValueExpr::Func {
                    name: "sign".to_string(),
                    args: vec![ValueExpr::Column {
                        name: "amount_minor".to_string()
                    }],
                }
            )]
        );
        let encoded = serde_json::to_value(&envelope).expect("schema IR must serialize");
        assert_eq!(encoded, ir, "schema v4 round-trip must not drift");
    }

    #[test]
    fn schema_check_fn_v4_roundtrip() {
        let fixture = include_str!("../../../tests/fixtures/ir_vectors/schema_check_fn_v4.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("schema fixture must parse");
        let ir = parsed.get("ir").cloned().expect("fixture must contain ir");
        let envelope: IrEnvelope<SchemaIrPayload> =
            serde_json::from_value(ir.clone()).expect("schema IR v4 must deserialize");
        assert_eq!(envelope.ir_version, 4);
        assert!(matches!(
            envelope.payload.models[0].table_checks[0].predicate,
            CheckExpr::Compare { .. }
        ));
        let encoded = serde_json::to_value(&envelope).expect("schema IR must serialize");
        assert_eq!(encoded, ir, "schema v4 round-trip must not drift");
    }

    #[test]
    fn value_expr_binary_ops_serialize_as_their_tokens() {
        for (op, token) in [
            (ValueBinaryOp::Add, "add"),
            (ValueBinaryOp::Sub, "sub"),
            (ValueBinaryOp::Mul, "mul"),
            (ValueBinaryOp::Div, "div"),
        ] {
            assert_eq!(serde_json::to_value(op).unwrap(), token);
        }
        let negate: ValueExpr = serde_json::from_value(serde_json::json!({
            "kind": "negate",
            "operand": {"kind": "literal", "token": "1"}
        }))
        .unwrap();
        assert_eq!(
            negate,
            ValueExpr::Negate {
                operand: Box::new(ValueExpr::Literal {
                    token: "1".to_string()
                })
            }
        );
    }

    #[test]
    fn a_retired_column_carries_the_flag_and_an_unretired_one_has_no_key() {
        let declared = serde_json::json!({
            "name": "bio",
            "logical_type": "string",
            "nullable": true,
            "primary_key": false,
            "autoincrement": false,
            "unique": false,
            "index": true,
            "default": null,
            "format": null,
            "retired": true,
        });
        let column: SchemaColumn =
            serde_json::from_value(declared.clone()).expect("column must deserialize");
        assert!(column.retired);
        assert_eq!(serde_json::to_value(&column).expect("serialize"), declared);

        let mut plain = declared;
        plain.as_object_mut().expect("object").remove("retired");
        let column: SchemaColumn =
            serde_json::from_value(plain.clone()).expect("a column without the flag loads");
        assert!(!column.retired);
        assert_eq!(
            serde_json::to_value(&column).expect("serialize"),
            plain,
            "not retired, no key: every existing envelope stays byte-identical"
        );
    }

    #[test]
    fn label_rename_hints_ride_the_enum_column_and_are_absent_when_undeclared() {
        let declared = serde_json::json!({
            "name": "status",
            "logical_type": "string",
            "nullable": false,
            "primary_key": false,
            "autoincrement": false,
            "unique": false,
            "index": false,
            "default": null,
            "format": null,
            "enum_values": ["cancelled", "paid"],
            "enum_type_name": "orderstatus",
            "enum_renamed_labels": {
                "enum_class": "OrderStatus",
                "labels": {"cancelled": "canceled"},
            },
        });
        let column: SchemaColumn =
            serde_json::from_value(declared.clone()).expect("column must deserialize");
        assert_eq!(
            column.enum_renamed_labels,
            Some(SchemaRenamedLabels {
                enum_class: "OrderStatus".to_string(),
                labels: BTreeMap::from([("cancelled".to_string(), "canceled".to_string())]),
            })
        );
        assert_eq!(serde_json::to_value(&column).expect("serialize"), declared);

        let mut plain = declared;
        plain
            .as_object_mut()
            .expect("object")
            .remove("enum_renamed_labels");
        let column: SchemaColumn =
            serde_json::from_value(plain.clone()).expect("a v2 column without hints loads");
        assert_eq!(column.enum_renamed_labels, None);
        assert_eq!(
            serde_json::to_value(&column).expect("serialize"),
            plain,
            "no hint, no key: every existing envelope stays byte-identical"
        );
    }

    #[test]
    fn enum_retired_labels_round_trip_and_stay_absent_when_undeclared() {
        let declared = serde_json::json!({
            "name": "status",
            "logical_type": "string",
            "nullable": false,
            "primary_key": false,
            "autoincrement": false,
            "unique": false,
            "index": false,
            "default": null,
            "format": null,
            "enum_values": ["canceled", "paid"],
            "enum_type_name": "orderstatus",
            "enum_retired_labels": ["canceled"],
        });
        let column: SchemaColumn =
            serde_json::from_value(declared.clone()).expect("column must deserialize");
        assert_eq!(
            column.enum_retired_labels,
            Some(vec!["canceled".to_string()])
        );
        assert_eq!(serde_json::to_value(&column).expect("serialize"), declared);

        let mut plain = declared;
        plain
            .as_object_mut()
            .expect("object")
            .remove("enum_retired_labels");
        let column: SchemaColumn =
            serde_json::from_value(plain.clone()).expect("a column without retirement loads");
        assert_eq!(column.enum_retired_labels, None);
        assert_eq!(serde_json::to_value(&column).expect("serialize"), plain);
    }

    #[test]
    fn schema_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/schema_invoice_baseline_v1.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("schema fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<SchemaIrPayload> =
            serde_json::from_value(ir.clone()).expect("schema IR must deserialize");
        let encoded = serde_json::to_value(&envelope).expect("schema IR must serialize");
        assert_eq!(encoded, ir, "schema round-trip must not drift");
    }

    #[test]
    fn schema_table_check_roundtrip() {
        let wire = serde_json::json!({
            "ir_kind": "schema",
            "ir_version": 1,
            "payload": {
                "dialect_agnostic": true,
                "models": [{
                    "model_name": "Transfer",
                    "table_name": "transfer",
                    "columns": [],
                    "foreign_keys": [],
                    "indexes": [],
                    "uniques": [],
                    "checks": [],
                    "table_checks": [{
                        "name": "ck_transfer_at_most_one_outflow",
                        "predicate": {
                            "kind": "or",
                            "left": {
                                "kind": "is_null",
                                "column": "outflow_transaction_id"
                            },
                            "right": {
                                "kind": "is_null",
                                "column": "outflow_activity_id"
                            }
                        }
                    }]
                }]
            }
        });
        let envelope: IrEnvelope<SchemaIrPayload> =
            serde_json::from_value(wire.clone()).expect("table check schema IR must deserialize");
        assert_eq!(envelope.payload.models.len(), 1);
        assert_eq!(envelope.payload.models[0].table_checks.len(), 1);
        let encoded =
            serde_json::to_value(&envelope).expect("table check schema IR must serialize");
        assert_eq!(encoded, wire, "table check round-trip must not drift");
    }

    #[test]
    fn schema_without_table_checks_deserializes() {
        let wire = serde_json::json!({
            "ir_kind": "schema",
            "ir_version": 1,
            "payload": {
                "dialect_agnostic": true,
                "models": [{
                    "model_name": "User",
                    "table_name": "user",
                    "columns": [],
                    "foreign_keys": [],
                    "indexes": [],
                    "uniques": [],
                    "checks": []
                }]
            }
        });
        let envelope: IrEnvelope<SchemaIrPayload> = serde_json::from_value(wire)
            .expect("legacy schema payload without table_checks must deserialize");
        assert!(envelope.payload.models[0].table_checks.is_empty());
        assert!(envelope.payload.models[0].row_security.is_none());
    }

    #[test]
    fn schema_row_security_roundtrip() {
        let wire = serde_json::json!({
            "ir_kind": "schema",
            "ir_version": 1,
            "payload": {
                "dialect_agnostic": true,
                "models": [{
                    "model_name": "LedgerRow",
                    "table_name": "ledgerrow",
                    "columns": [],
                    "foreign_keys": [],
                    "indexes": [],
                    "uniques": [],
                    "checks": [],
                    "row_security": {
                        "force": true,
                        "policies": [
                            {
                                "name": "rls_ledgerrow_ledger_id",
                                "command": "all",
                                "restrictive": false,
                                "expr": {
                                    "kind": "setting",
                                    "column": "ledger_id",
                                    "setting": "pinch.ledger_id"
                                }
                            },
                            {
                                "name": "rls_ledgerrow_invitee_read",
                                "command": "select",
                                "restrictive": true,
                                "expr": {
                                    "kind": "raw",
                                    "using": "id IN (SELECT row_id FROM membership)"
                                }
                            }
                        ]
                    }
                }]
            }
        });
        let envelope: IrEnvelope<SchemaIrPayload> =
            serde_json::from_value(wire.clone()).expect("row security schema IR must deserialize");
        let declaration = envelope.payload.models[0]
            .row_security
            .as_ref()
            .expect("row security must survive the wire");
        assert!(declaration.force);
        assert_eq!(declaration.policies.len(), 2);
        assert_eq!(declaration.policies[0].command, RowPolicyCommand::All);
        assert!(declaration.policies[1].restrictive);
        let encoded =
            serde_json::to_value(&envelope).expect("row security schema IR must serialize");
        assert_eq!(encoded, wire, "row security round-trip must not drift");
    }

    #[test]
    fn query_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_compound_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query IR must deserialize");
        // v3 (#278): the materialization plan travels with the query.
        assert_eq!(
            envelope.payload.materialization,
            Materialization::RootInstances
        );
        let encoded = serde_json::to_value(&envelope).expect("query IR must serialize");
        assert_eq!(encoded, ir, "query round-trip must not drift");
    }

    #[test]
    fn query_literal_set_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_literal_set_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query literal-set fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query literal-set IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        assert_eq!(envelope.payload.set_assignments.len(), 3);
        assert_eq!(envelope.payload.set_assignments[0].column, "active");
        match &envelope.payload.set_assignments[2].value {
            QueryValueExpr::Literal { value } => {
                assert_eq!(value.kind, "bytes");
                assert_eq!(value.value, serde_json::json!([137, 0, 255]));
            }
            other => panic!("expected literal bytes assignment, got {other:?}"),
        }
        let encoded = serde_json::to_value(&envelope).expect("query literal-set IR must serialize");
        assert_eq!(encoded, ir, "query literal-set round-trip must not drift");
    }

    #[test]
    fn query_mixed_set_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_mixed_set_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query mixed-set fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query mixed-set IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        assert_eq!(envelope.payload.set_assignments.len(), 2);
        assert_eq!(envelope.payload.set_assignments[0].column, "email");
        match &envelope.payload.set_assignments[0].value {
            QueryValueExpr::Literal { value } => {
                assert_eq!(value.kind, "string");
                assert_eq!(value.value, serde_json::json!("updated@ferro.dev"));
            }
            other => panic!("expected literal email assignment, got {other:?}"),
        }
        assert_eq!(envelope.payload.set_assignments[1].column, "bonus");
        match &envelope.payload.set_assignments[1].value {
            QueryValueExpr::Column { column } => assert_eq!(column, "score"),
            other => panic!("expected column-ref bonus assignment, got {other:?}"),
        }
        let encoded = serde_json::to_value(&envelope).expect("query mixed-set IR must serialize");
        assert_eq!(encoded, ir, "query mixed-set round-trip must not drift");
    }

    #[test]
    fn query_add_literal_set_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_add_literal_set_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query add-literal-set fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query add-literal-set IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        match &envelope.payload.set_assignments[0].value {
            QueryValueExpr::Add { left, right } => {
                match left.as_ref() {
                    QueryValueExpr::Column { column } => assert_eq!(column, "n"),
                    other => panic!("expected column left, got {other:?}"),
                }
                match right.as_ref() {
                    QueryValueExpr::Literal { value } => {
                        assert_eq!(value.kind, "int");
                        assert_eq!(value.value, serde_json::json!(1));
                    }
                    other => panic!("expected literal right, got {other:?}"),
                }
            }
            other => panic!("expected add assignment, got {other:?}"),
        }
        let encoded =
            serde_json::to_value(&envelope).expect("query add-literal-set IR must serialize");
        assert_eq!(
            encoded, ir,
            "query add-literal-set round-trip must not drift"
        );
    }

    #[test]
    fn query_add_columns_set_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_add_columns_set_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query add-columns-set fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query add-columns-set IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        match &envelope.payload.set_assignments[0].value {
            QueryValueExpr::Add { left, right } => {
                match left.as_ref() {
                    QueryValueExpr::Column { column } => assert_eq!(column, "a"),
                    other => panic!("expected column left, got {other:?}"),
                }
                match right.as_ref() {
                    QueryValueExpr::Column { column } => assert_eq!(column, "b"),
                    other => panic!("expected column right, got {other:?}"),
                }
            }
            other => panic!("expected add assignment, got {other:?}"),
        }
        let encoded =
            serde_json::to_value(&envelope).expect("query add-columns-set IR must serialize");
        assert_eq!(
            encoded, ir,
            "query add-columns-set round-trip must not drift"
        );
    }

    #[test]
    fn query_now_set_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_now_set_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query now-set fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query now-set IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        match &envelope.payload.set_assignments[0].value {
            QueryValueExpr::Now => {}
            other => panic!("expected now assignment, got {other:?}"),
        }
        let encoded = serde_json::to_value(&envelope).expect("query now-set IR must serialize");
        assert_eq!(encoded, ir, "query now-set round-trip must not drift");
    }

    #[test]
    fn query_merge_set_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_merge_set_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query merge-set fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query merge-set IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        match &envelope.payload.set_assignments[0].value {
            QueryValueExpr::Merge { left, right } => {
                match left.as_ref() {
                    QueryValueExpr::Column { column } => assert_eq!(column, "turns"),
                    other => panic!("expected column left, got {other:?}"),
                }
                match right.as_ref() {
                    QueryValueExpr::Literal { value } => {
                        assert_eq!(value.kind, "object");
                        assert_eq!(value.value, serde_json::json!({"run": {"ok": true}}));
                    }
                    other => panic!("expected literal right, got {other:?}"),
                }
            }
            other => panic!("expected merge assignment, got {other:?}"),
        }
        let encoded = serde_json::to_value(&envelope).expect("query merge-set IR must serialize");
        assert_eq!(encoded, ir, "query merge-set round-trip must not drift");
    }

    #[test]
    fn query_not_leaf_fixture_roundtrip() {
        // The not-over-leaf golden vector (#312, ADR-0008): uniform negation
        // travels as one recursive `not` node wrapping its child — here a
        // leaf `IN` comparison (the NOT IN spelling) — and must survive a
        // deserialize/serialize round-trip without drift.
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_not_leaf_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query not-leaf fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query not-leaf IR must deserialize");
        // The wire carries a `not` node whose child is the IN leaf.
        match &envelope.payload.where_clause[0] {
            QueryNode::Not { child } => match child.as_ref() {
                QueryNode::Leaf { operator, .. } => assert_eq!(operator, "IN"),
                other => panic!("not child must be the IN leaf, got {other:?}"),
            },
            other => panic!("where[0] must be a not node, got {other:?}"),
        }
        let encoded = serde_json::to_value(&envelope).expect("query not-leaf IR must serialize");
        assert_eq!(encoded, ir, "query not-leaf round-trip must not drift");
    }

    #[test]
    fn query_not_compound_fixture_roundtrip() {
        // The not-over-compound golden vector (#313, ADR-0008): `~` wraps an
        // OR compound whole — no De Morgan expansion on the wire — and must
        // survive a deserialize/serialize round-trip without drift.
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_not_compound_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query not-compound fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query not-compound IR must deserialize");
        match &envelope.payload.where_clause[0] {
            QueryNode::Not { child } => match child.as_ref() {
                QueryNode::Compound { operator, .. } => assert_eq!(operator, "OR"),
                other => panic!("not child must be the OR compound, got {other:?}"),
            },
            other => panic!("where[0] must be a not node, got {other:?}"),
        }
        let encoded =
            serde_json::to_value(&envelope).expect("query not-compound IR must serialize");
        assert_eq!(encoded, ir, "query not-compound round-trip must not drift");
    }

    #[test]
    fn query_exists_fixture_roundtrip() {
        // The bare 1-hop existence-test golden vector (#314, ADR-0007): an
        // `exists` node carries its correlation hop path plus an empty inner
        // condition tree, and must survive a deserialize/serialize
        // round-trip without drift.
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_account_exists_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query exists fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query exists IR must deserialize");
        match &envelope.payload.where_clause[0] {
            QueryNode::Exists {
                hops, where_clause, ..
            } => {
                assert_eq!(hops.len(), 1);
                assert_eq!(hops[0].relation, "transactions");
                assert_eq!(hops[0].from_column, "id");
                assert_eq!(hops[0].to_table, "transaction");
                assert_eq!(hops[0].to_column, "account_id");
                assert!(where_clause.is_empty(), "bare test carries no inner tree");
            }
            other => panic!("where[0] must be an exists node, got {other:?}"),
        }
        let encoded = serde_json::to_value(&envelope).expect("query exists IR must serialize");
        assert_eq!(encoded, ir, "query exists round-trip must not drift");
    }

    #[test]
    fn query_not_exists_fixture_roundtrip() {
        // NOT EXISTS on the wire is the ordinary `not` node over an `exists`
        // node — the exists node carries no negation flag (ADR-0008
        // composition; #314).
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_owner_not_exists_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query not-exists fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query not-exists IR must deserialize");
        match &envelope.payload.where_clause[0] {
            QueryNode::Not { child } => match child.as_ref() {
                QueryNode::Exists { hops, .. } => assert_eq!(hops[0].relation, "accounts"),
                other => panic!("not child must be the exists node, got {other:?}"),
            },
            other => panic!("where[0] must be a not node, got {other:?}"),
        }
        let encoded = serde_json::to_value(&envelope).expect("query not-exists IR must serialize");
        assert_eq!(encoded, ir, "query not-exists round-trip must not drift");
    }

    #[test]
    fn query_scoped_exists_fixture_roundtrip() {
        // The scoped existence-test golden vector (#315): the inner tree is
        // an ordinary condition tree, and a traversed inner leaf's hop facts
        // ride the exists node's own `joins` section (rendered INSIDE the
        // subquery). Must survive a deserialize/serialize round-trip.
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_account_scoped_exists_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query scoped-exists fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query scoped-exists IR must deserialize");
        match &envelope.payload.where_clause[0] {
            QueryNode::Exists {
                hops,
                where_clause,
                joins,
            } => {
                assert_eq!(hops.len(), 1);
                assert_eq!(where_clause.len(), 1);
                assert_eq!(joins.len(), 1);
                assert_eq!(joins[0].join_type, "inner");
                assert_eq!(joins[0].path[0].relation, "account");
            }
            other => panic!("where[0] must be an exists node, got {other:?}"),
        }
        let encoded =
            serde_json::to_value(&envelope).expect("query scoped-exists IR must serialize");
        assert_eq!(encoded, ir, "query scoped-exists round-trip must not drift");
    }

    #[test]
    fn query_nested_exists_fixture_roundtrip() {
        // Nested exists-in-exists (#315): depth is recursion, not a second
        // mechanism, and the bare inner node omits `joins` entirely (absent,
        // not empty — pinned wire bytes via skip_serializing_if).
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_owner_nested_exists_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query nested-exists fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query nested-exists IR must deserialize");
        match &envelope.payload.where_clause[0] {
            QueryNode::Exists { where_clause, .. } => match &where_clause[0] {
                QueryNode::Exists { hops, joins, .. } => {
                    assert_eq!(hops[0].relation, "transactions");
                    assert!(joins.is_empty(), "bare nested test carries no joins");
                }
                other => panic!("inner where[0] must be an exists node, got {other:?}"),
            },
            other => panic!("where[0] must be an exists node, got {other:?}"),
        }
        let encoded =
            serde_json::to_value(&envelope).expect("query nested-exists IR must serialize");
        assert_eq!(encoded, ir, "query nested-exists round-trip must not drift");
    }

    #[test]
    fn query_m2m_exists_fixture_roundtrip() {
        // The two-hop M2M existence-test golden vector (#316): the SAME
        // exists node, a two-hop correlation path — join table first, then
        // the target — with the scoped inner tree over the target model.
        // Must survive a deserialize/serialize round-trip without drift.
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_user_m2m_exists_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query m2m-exists fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query m2m-exists IR must deserialize");
        match &envelope.payload.where_clause[0] {
            QueryNode::Exists {
                hops, where_clause, ..
            } => {
                assert_eq!(hops.len(), 2, "M2M correlates through two hops");
                assert_eq!(hops[0].to_table, "tag_users");
                assert_eq!(hops[0].to_column, "user_id");
                assert_eq!(hops[1].from_column, "tag_id");
                assert_eq!(hops[1].to_table, "tag");
                assert_eq!(where_clause.len(), 1);
            }
            other => panic!("where[0] must be an exists node, got {other:?}"),
        }
        let encoded = serde_json::to_value(&envelope).expect("query m2m-exists IR must serialize");
        assert_eq!(encoded, ir, "query m2m-exists round-trip must not drift");
    }

    #[test]
    fn query_traversal_fixture_roundtrip() {
        // Multi-hop `joins` section + path-carrying leaves must survive a
        // deserialize/serialize round-trip without drift (#270 wire stability).
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_transaction_traversal_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query traversal fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query traversal IR must deserialize");
        // The joins section must actually carry the multi-hop path.
        assert_eq!(envelope.payload.joins.len(), 2);
        assert_eq!(envelope.payload.joins[1].path.len(), 2);
        // An order_by entry carrying a relation path (#271) survives round-trip too.
        assert_eq!(
            envelope.payload.order_by[0].path,
            vec!["account".to_string()]
        );
        let encoded = serde_json::to_value(&envelope).expect("query traversal IR must serialize");
        assert_eq!(encoded, ir, "query traversal round-trip must not drift");
    }

    #[test]
    fn query_left_join_fixture_roundtrip() {
        // A LEFT-marked path plus a deeper INNER entry sharing its prefix
        // (mixed LEFT-prefix/INNER-suffix, #272) must survive a
        // deserialize/serialize round-trip without drift, and the join_type
        // tokens must reach Rust exactly as written on the wire.
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_transaction_left_join_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query left_join fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query left_join IR must deserialize");
        // The wire carries the mixed edge types: a "left" 1-hop prefix and an
        // "inner" 2-hop entry sharing it.
        assert_eq!(envelope.payload.joins.len(), 2);
        assert_eq!(envelope.payload.joins[0].join_type, "left");
        assert_eq!(envelope.payload.joins[0].path.len(), 1);
        assert_eq!(envelope.payload.joins[1].join_type, "inner");
        assert_eq!(envelope.payload.joins[1].path.len(), 2);
        let encoded = serde_json::to_value(&envelope).expect("query left_join IR must serialize");
        assert_eq!(encoded, ir, "query left_join round-trip must not drift");
    }

    #[test]
    fn query_record_fixture_roundtrip() {
        // The record-plan golden vector (#279): a projected query's full
        // payload — predicate, order, limit, and a two-field record plan —
        // survives a deserialize/serialize round-trip without drift.
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_transaction_record_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query record fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query record IR must deserialize");
        let Materialization::Record { fields } = &envelope.payload.materialization else {
            panic!(
                "expected a record plan, got {:?}",
                envelope.payload.materialization
            );
        };
        assert_eq!(fields.len(), 2);
        assert_eq!(fields[0].name, "id");
        assert_eq!(fields[1].name, "amount");
        let encoded = serde_json::to_value(&envelope).expect("query record IR must serialize");
        assert_eq!(encoded, ir, "query record round-trip must not drift");
    }

    #[test]
    fn record_expr_fields_roundtrip() {
        // v5 (#292): expression fields — root and traversed sources. `fn`
        // travels as data; `expr.path` carries hop facts (the `joins`-section
        // shape), self-contained rather than keying into the joins list.
        let wire = serde_json::json!({
            "kind": "record",
            "fields": [
                {"name": "acct", "column": "account_id", "path": []},
                {"name": "total", "path": [],
                 "expr": {"fn": "sum", "column": "amount", "path": []}},
                {"name": "avg_balance", "path": [],
                 "expr": {"fn": "avg", "column": "balance", "path": [
                     {"relation": "account", "from_column": "account_id",
                      "to_table": "account", "to_column": "id"}
                 ]}}
            ]
        });
        let plan: Materialization =
            serde_json::from_value(wire.clone()).expect("expr fields must deserialize");
        let Materialization::Record { fields } = &plan else {
            panic!("expected Record, got {plan:?}");
        };
        assert_eq!(fields.len(), 3);
        // The group-key field is a plain column source.
        assert_eq!(fields[0].column.as_deref(), Some("account_id"));
        assert!(fields[0].expr.is_none());
        // The root aggregate: fn as data, no column, empty hop path.
        let total = fields[1].expr.as_ref().expect("total must carry an expr");
        assert!(fields[1].column.is_none());
        assert_eq!(total.r#fn, AggregateFn::Sum);
        assert_eq!(total.column, "amount");
        assert!(total.path.is_empty());
        // The traversed aggregate: hop facts on the expression itself.
        let avg = fields[2].expr.as_ref().expect("avg must carry an expr");
        assert_eq!(avg.r#fn, AggregateFn::Avg);
        assert_eq!(avg.path.len(), 1);
        assert_eq!(avg.path[0].relation, "account");
        assert_eq!(avg.path[0].from_column, "account_id");
        let encoded = serde_json::to_value(&plan).expect("expr fields must serialize");
        assert_eq!(encoded, wire, "expr record round-trip must not drift");
    }

    #[test]
    fn record_field_with_both_column_and_expr_is_rejected() {
        // Exactly-one-of is a deserialization invariant (#292): both sources
        // present fails the strict parse naming the field.
        let err = serde_json::from_value::<Materialization>(serde_json::json!({
            "kind": "record",
            "fields": [{
                "name": "total", "column": "amount", "path": [],
                "expr": {"fn": "sum", "column": "amount", "path": []}
            }]
        }))
        .expect_err("both column and expr must fail to deserialize");
        let msg = err.to_string();
        assert!(
            msg.contains("total") && msg.contains("both"),
            "must name the field and the violation: {msg}"
        );
    }

    #[test]
    fn record_field_with_neither_column_nor_expr_is_rejected() {
        let err = serde_json::from_value::<Materialization>(serde_json::json!({
            "kind": "record",
            "fields": [{"name": "total", "path": []}]
        }))
        .expect_err("neither column nor expr must fail to deserialize");
        let msg = err.to_string();
        assert!(
            msg.contains("total") && msg.contains("neither"),
            "must name the field and the violation: {msg}"
        );
    }

    #[test]
    fn record_expr_with_unknown_fn_is_rejected() {
        // `fn` is the closed aggregate set (ADR-0009); an unknown token fails
        // the strict parse naming the bad token and the supported set.
        let err = serde_json::from_value::<Materialization>(serde_json::json!({
            "kind": "record",
            "fields": [{
                "name": "mid", "path": [],
                "expr": {"fn": "median", "column": "amount", "path": []}
            }]
        }))
        .expect_err("an unknown aggregate fn must fail to deserialize");
        let msg = err.to_string();
        assert!(msg.contains("median"), "must name the bad fn: {msg}");
        for supported in ["count", "sum", "avg", "min", "max"] {
            assert!(
                msg.contains(supported),
                "must name supported fn {supported:?}: {msg}"
            );
        }
    }

    #[test]
    fn record_expr_field_with_outer_path_is_rejected() {
        // An expression field's traversal travels on `expr.path`; a non-empty
        // field-level `path` next to an `expr` is two contradictory traversal
        // claims and fails the strict parse.
        let err = serde_json::from_value::<Materialization>(serde_json::json!({
            "kind": "record",
            "fields": [{
                "name": "avg_balance", "path": ["account"],
                "expr": {"fn": "avg", "column": "balance", "path": []}
            }]
        }))
        .expect_err("an expr field with a field-level path must fail to deserialize");
        let msg = err.to_string();
        assert!(
            msg.contains("avg_balance") && msg.contains("expr.path"),
            "must name the field and point at expr.path: {msg}"
        );
    }

    #[test]
    fn query_global_aggregate_fixture_roundtrip() {
        // The global-aggregate golden vector (#294): an aggregate-only record
        // plan — count, root sum, and a traversed avg carrying hop facts on
        // the expression, plus a `joins` entry sharing the avg's path (join
        // identity) — survives a deserialize/serialize round-trip without
        // drift. No group keys: the whole result collapses to one record.
        let fixture = include_str!(
            "../../../tests/fixtures/ir_vectors/query_transaction_global_aggregate_v16.json"
        );
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("global aggregate fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("global aggregate IR must deserialize");
        let Materialization::Record { fields } = &envelope.payload.materialization else {
            panic!(
                "expected a record plan, got {:?}",
                envelope.payload.materialization
            );
        };
        assert_eq!(fields.len(), 3);
        assert!(
            fields.iter().all(|f| f.expr.is_some()),
            "a global aggregate plan is aggregate-only"
        );
        assert_eq!(
            fields[0].expr.as_ref().map(|e| e.r#fn),
            Some(AggregateFn::Count)
        );
        let encoded = serde_json::to_value(&envelope).expect("global aggregate IR must serialize");
        assert_eq!(encoded, ir, "global aggregate round-trip must not drift");
    }

    #[test]
    fn query_traversed_record_fixture_roundtrip() {
        // The traversed-projection golden vector (#293): an aliased root
        // field, a 1-hop field under a LEFT-marked path, and a 2-hop field
        // sharing that path's prefix — the full dict-selector wire shape,
        // joins section included — survives a deserialize/serialize
        // round-trip without drift.
        let fixture = include_str!(
            "../../../tests/fixtures/ir_vectors/query_transaction_traversed_record_v16.json"
        );
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query traversed record fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query traversed record IR must deserialize");
        let Materialization::Record { fields } = &envelope.payload.materialization else {
            panic!(
                "expected a record plan, got {:?}",
                envelope.payload.materialization
            );
        };
        assert_eq!(fields.len(), 3);
        // The root field is aliased: name and column differ.
        assert_eq!(fields[0].name, "txn_id");
        assert_eq!(fields[0].column.as_deref(), Some("id"));
        // Traversed fields carry relation-name paths keying into `joins`.
        assert_eq!(fields[1].path, vec!["account".to_string()]);
        assert_eq!(fields[2].path.len(), 2);
        assert_eq!(envelope.payload.joins[0].join_type, "left");
        let encoded =
            serde_json::to_value(&envelope).expect("query traversed record IR must serialize");
        assert_eq!(
            encoded, ir,
            "query traversed record round-trip must not drift"
        );
    }

    #[test]
    fn query_nested_present_fixture_roundtrip() {
        // A nested reader's presence flag (v15, #1099): `present` survives a
        // round-trip on the joined key's field and stays off the wire on the
        // others.
        let fixture = include_str!(
            "../../../tests/fixtures/ir_vectors/query_article_nested_present_v16.json"
        );
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query nested present fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query nested present IR must deserialize");
        let Materialization::Record { fields } = &envelope.payload.materialization else {
            panic!(
                "expected a record plan, got {:?}",
                envelope.payload.materialization
            );
        };
        let present: Vec<bool> = fields.iter().map(|field| field.present).collect();
        assert_eq!(present, vec![false, true, false]);
        let encoded =
            serde_json::to_value(&envelope).expect("query nested present IR must serialize");
        assert_eq!(
            encoded, ir,
            "query nested present round-trip must not drift"
        );
    }

    #[test]
    fn query_nested_key_set_fixture_roundtrip() {
        // A nested reader over a nullable key (v16, #1147): the root row's
        // `present` key-set flag rides beside the joined row's.
        let fixture = include_str!(
            "../../../tests/fixtures/ir_vectors/query_story_nested_key_set_v16.json"
        );
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query nested key-set fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query nested key-set IR must deserialize");
        let Materialization::Record { fields } = &envelope.payload.materialization else {
            panic!(
                "expected a record plan, got {:?}",
                envelope.payload.materialization
            );
        };
        let present: Vec<(bool, bool)> = fields
            .iter()
            .map(|field| (field.present, field.path.is_empty()))
            .collect();
        assert_eq!(
            present,
            vec![(false, true), (true, true), (true, false), (false, false)]
        );
        let encoded =
            serde_json::to_value(&envelope).expect("query nested key-set IR must serialize");
        assert_eq!(
            encoded, ir,
            "query nested key-set round-trip must not drift"
        );
    }

    #[test]
    fn a_present_field_reads_a_column_on_any_path_and_never_an_expression() {
        let root: RecordField = serde_json::from_value(
            serde_json::json!({"name": "0.key", "column": "author_id", "path": [], "present": true}),
        )
        .expect("a present column on the root path must parse");
        assert!(root.present && root.path.is_empty());

        let refused = serde_json::from_value::<RecordField>(serde_json::json!({
            "name": "0",
            "path": [],
            "expr": {"fn": "count", "column": "id", "path": []},
            "present": true,
        }))
        .expect_err("a present expression must be refused")
        .to_string();
        assert!(refused.contains("is `present` but carries an `expr`"));
    }

    #[test]
    fn query_aggregate_fixture_roundtrip() {
        // The aggregate-projection golden vector (#292): a grouped query's
        // full payload — a traversed group key sharing its path with the
        // `joins` section, a root aggregate, a traversed aggregate carrying
        // hop facts on the expression, and an output-name ORDER BY — survives
        // a deserialize/serialize round-trip without drift. GROUP BY does not
        // travel: the renderer derives it from the non-expr fields (ADR-0009).
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_transaction_aggregate_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query aggregate fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query aggregate IR must deserialize");
        let Materialization::Record { fields } = &envelope.payload.materialization else {
            panic!(
                "expected a record plan, got {:?}",
                envelope.payload.materialization
            );
        };
        assert_eq!(fields.len(), 3);
        assert_eq!(fields[0].path, vec!["account".to_string()]);
        assert_eq!(
            fields[1].expr.as_ref().map(|e| e.r#fn),
            Some(AggregateFn::Sum)
        );
        assert_eq!(
            fields[2].expr.as_ref().map(|e| e.path.len()),
            Some(1),
            "the traversed aggregate carries its hop facts"
        );
        let encoded = serde_json::to_value(&envelope).expect("query aggregate IR must serialize");
        assert_eq!(encoded, ir, "query aggregate round-trip must not drift");
    }

    #[test]
    fn instances_materialization_roundtrips() {
        // v4 (#285): the `instances` kind carries `paths` — ordered hop-fact
        // lists in the same hop shape as the `joins` section — and nothing
        // else. The types are the contract; the walkers reject the kind until
        // the tracer bullet (#286) builds the fetch path.
        let wire = serde_json::json!({
            "kind": "instances",
            "paths": [
                [
                    {"relation": "account", "from_column": "account_id",
                     "to_table": "account", "to_column": "id"},
                    {"relation": "owner", "from_column": "owner_id",
                     "to_table": "owner", "to_column": "id"}
                ]
            ]
        });
        let plan: Materialization =
            serde_json::from_value(wire.clone()).expect("instances kind must deserialize");
        let Materialization::Instances { paths } = &plan else {
            panic!("expected Instances, got {plan:?}");
        };
        assert_eq!(paths.len(), 1);
        assert_eq!(paths[0].len(), 2);
        assert_eq!(paths[0][0].relation, "account");
        assert_eq!(paths[0][0].from_column, "account_id");
        assert_eq!(paths[0][1].to_table, "owner");
        let encoded = serde_json::to_value(&plan).expect("instances kind must serialize");
        assert_eq!(encoded, wire, "instances round-trip must not drift");
    }

    #[test]
    fn instances_fixture_roundtrip() {
        // The instances-plan golden vector (#285): an included query's full
        // payload — root predicate, empty `joins`, and a one-path instances
        // plan — survives a deserialize/serialize round-trip without drift.
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_transaction_include_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query include fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query include IR must deserialize");
        let Materialization::Instances { paths } = &envelope.payload.materialization else {
            panic!(
                "expected an instances plan, got {:?}",
                envelope.payload.materialization
            );
        };
        // Include paths ride the materialization plan, never the `joins`
        // section (ADR-0008): the fixture pins an include-only query with an
        // EMPTY joins list and one single-hop path.
        assert!(envelope.payload.joins.is_empty());
        assert_eq!(paths.len(), 1);
        assert_eq!(paths[0].len(), 1);
        assert_eq!(paths[0][0].relation, "account");
        let encoded = serde_json::to_value(&envelope).expect("query include IR must serialize");
        assert_eq!(encoded, ir, "query include round-trip must not drift");
    }

    #[test]
    fn instances_without_paths_is_rejected() {
        // v4 `instances` always carries `paths`; a bare `{"kind": "instances"}`
        // (the v3 unit shape) must fail the strict parse loudly.
        let err =
            serde_json::from_value::<Materialization>(serde_json::json!({"kind": "instances"}))
                .expect_err("instances without paths must fail to deserialize");
        assert!(
            err.to_string().contains("paths"),
            "must name the missing field: {err}"
        );
    }

    #[test]
    fn instances_with_malformed_paths_is_rejected() {
        // A hop missing its facts fails the strict parse loudly.
        let err = serde_json::from_value::<Materialization>(serde_json::json!({
            "kind": "instances",
            "paths": [[{"relation": "account"}]]
        }))
        .expect_err("a malformed hop must fail to deserialize");
        assert!(
            err.to_string().contains("from_column"),
            "must name the missing hop fact: {err}"
        );
    }

    #[test]
    fn unknown_materialization_kind_is_rejected() {
        let err =
            serde_json::from_value::<Materialization>(serde_json::json!({"kind": "row_dicts"}))
                .expect_err("an unknown materialization kind must fail to deserialize");
        let msg = err.to_string();
        assert!(msg.contains("row_dicts"), "must name the bad kind: {msg}");
        assert!(
            msg.contains("root_instances") && msg.contains("record") && msg.contains("instances"),
            "must name the supported kinds: {msg}"
        );
    }

    #[test]
    fn query_order_by_nulls_required_wire() {
        // #392: every order_by term carries required `nulls`; absent key fails.
        let with: QueryOrderBy = serde_json::from_value(serde_json::json!({
            "column": "pinned_at",
            "direction": "desc",
            "path": [],
            "nulls": "last"
        }))
        .expect("order_by with nulls must deserialize");
        assert_eq!(with.nulls, "last");
        let encoded = serde_json::to_value(&with).expect("serialize with nulls");
        assert_eq!(encoded["nulls"], "last");

        let native: QueryOrderBy = serde_json::from_value(serde_json::json!({
            "column": "pinned_at",
            "direction": "desc",
            "path": [],
            "nulls": "native"
        }))
        .expect("order_by with native nulls must deserialize");
        assert_eq!(native.nulls, "native");

        let err = serde_json::from_value::<QueryOrderBy>(serde_json::json!({
            "column": "pinned_at",
            "direction": "desc",
            "path": []
        }))
        .expect_err("order_by without nulls must fail");
        assert!(
            err.to_string().contains("nulls"),
            "missing nulls must name the field: {err}"
        );
    }

    #[test]
    fn query_card_nulls_fixture_roundtrip() {
        // #392: golden vector with explicit nulls on every order_by term.
        let fixture = include_str!("../../../tests/fixtures/ir_vectors/query_card_nulls_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query card-nulls fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query card-nulls IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        assert_eq!(envelope.payload.order_by.len(), 2);
        assert_eq!(envelope.payload.order_by[0].nulls, "last");
        assert_eq!(
            envelope.payload.order_by[1].nulls, "last",
            "second term must carry explicit nulls"
        );
        let encoded = serde_json::to_value(&envelope).expect("query card-nulls IR must serialize");
        assert_eq!(encoded, ir, "query card-nulls round-trip must not drift");
    }

    #[test]
    fn query_after_fixture_roundtrip() {
        let fixture = include_str!("../../../tests/fixtures/ir_vectors/query_user_after_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query after fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query after IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        let after = envelope
            .payload
            .after
            .as_ref()
            .expect("fetch payload must carry after");
        assert_eq!(after.len(), 2);
        assert_eq!(after[0].kind, "int");
        assert_eq!(after[0].value, serde_json::json!(10));
        assert_eq!(after[1].kind, "int");
        assert_eq!(after[1].value, serde_json::json!(3));
        let encoded = serde_json::to_value(&envelope).expect("query after IR must serialize");
        assert_eq!(encoded, ir, "query after round-trip must not drift");
    }

    #[test]
    fn query_after_null_slot_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/query_card_after_null_slot_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query after-null-slot fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query after-null-slot IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        let after = envelope
            .payload
            .after
            .as_ref()
            .expect("fetch payload must carry after");
        assert_eq!(after.len(), 2);
        assert_eq!(after[0].kind, "null");
        assert_eq!(after[0].value, serde_json::json!(null));
        assert_eq!(after[1].kind, "int");
        assert_eq!(after[1].value, serde_json::json!(4));
        assert_eq!(envelope.payload.order_by[0].nulls, "last");
        assert_eq!(envelope.payload.order_by[1].nulls, "last");
        let encoded =
            serde_json::to_value(&envelope).expect("query after-null-slot IR must serialize");
        assert_eq!(
            encoded, ir,
            "query after-null-slot round-trip must not drift"
        );
    }

    #[test]
    fn query_before_fixture_roundtrip() {
        let fixture = include_str!("../../../tests/fixtures/ir_vectors/query_user_before_v16.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("query before fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<QueryIrPayload> =
            serde_json::from_value(ir.clone()).expect("query before IR must deserialize");
        assert_eq!(envelope.ir_version, 16);
        let before = envelope
            .payload
            .before
            .as_ref()
            .expect("fetch payload must carry before");
        assert_eq!(before.len(), 2);
        assert_eq!(before[0].kind, "int");
        assert_eq!(before[0].value, serde_json::json!(10));
        assert_eq!(before[1].kind, "int");
        assert_eq!(before[1].value, serde_json::json!(3));
        assert!(envelope.payload.after.is_none());
        let encoded = serde_json::to_value(&envelope).expect("query before IR must serialize");
        assert_eq!(encoded, ir, "query before round-trip must not drift");
    }

    #[test]
    fn codec_fixture_roundtrip() {
        let fixture =
            include_str!("../../../tests/fixtures/ir_vectors/codec_registry_core_v1.json");
        let parsed: serde_json::Value =
            serde_json::from_str(fixture).expect("codec fixture must parse");
        let ir = parsed
            .get("ir")
            .cloned()
            .expect("fixture must contain ir envelope");
        let envelope: IrEnvelope<CodecIrPayload> =
            serde_json::from_value(ir.clone()).expect("codec IR must deserialize");
        let encoded = serde_json::to_value(&envelope).expect("codec IR must serialize");
        assert_eq!(encoded, ir, "codec round-trip must not drift");
    }
}
