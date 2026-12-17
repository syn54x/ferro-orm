//! The migration generator (ADR-0023, ADR-0026, ADR-0027, ADR-0037): the
//! difference between the head schema snapshot and the declared modelset,
//! decided by the one planner and rendered once per target dialect into the
//! steps of a new migration — never read from a database.
//!
//! ```text
//! parent snapshot ──plan_from_ir──▶ up ops   ──render──▶ 01_schema.up.<dialect>.sql
//! target modelset ──plan_from_ir──▶ down ops ──render──▶ 01_schema.down.<dialect>.sql
//! ```
//!
//! The down is the same planner run backwards (target → parent), restricted
//! to what each step touches ([`downs::render_down`]), so a dropped model's
//! down recreates it from the parent snapshot exactly as a new model's up
//! creates it. Every statement comes from the one renderer: the
//! generator decides which step an op lands in and which headers the file
//! carries, never a statement (AGENTS.md § I-1).
//!
//! It generates new and dropped models (their tables, the enum types they
//! introduce or retire, and everything a `CREATE TABLE` carries), the plain
//! `ALTER TABLE` edits of an existing table where the dialect has a native
//! statement, and on SQLite a table rebuild for every change `ALTER TABLE`
//! cannot express ([`rebuild`]), in the same step as its Postgres twin. On a
//! table that already exists ([`staging`]) every index change is its own
//! index step, after the others, and on Postgres every foreign key and check
//! is added `NOT VALID` and validated by a last `validate` step. A label added
//! to an enum type is a first `labels` step whose down reverses nothing, and a
//! label or type rename is a rename of the `schema` step ([`enums`]).
//! The phase table in [`columns`] reads each op's step off its verdict; an op
//! no emitter runs is refused with its recipe.

pub(crate) mod backfill;
mod columns;
mod compose;
mod downs;
pub(crate) mod enums;
pub(crate) mod rebuild;
mod renames;
mod stages;
pub(crate) mod staging;

pub use backfill::{STAGED_NOT_NULL_PREFIX, staged_not_null_name};
pub use compose::{ComposeError, Composed, DeadKind, DeadName, compose_range};
pub use rebuild::{NEW_TABLE_PREFIX, new_table_name};

use crate::directory::{DirectoryError, Headers, MigrationsDir, StepDialect, StepKind};
use crate::plan::{HintError, renamed_snapshot};
use crate::render::render_ops;
use crate::run_plan::step_class::{LaidOutStep, SchemaStep, Sides, StepClass, step_class};
use crate::snapshot::{Snapshot, SnapshotError, WitnessEntry};
use crate::{
    AnsweredBy, Dialect, EmissionError, Execution, MigrationOp, Plan, PlanOptions, PlannedOp,
    Refusal, RenderedOp, ReportKind, Side, plan_from_ir,
};
use columns::Phase;
use ferro_ddl_lowering::{ConstraintMode, IndexMode};
use ferro_schema_ir::{IrEnvelope, SchemaIrPayload, SchemaModel};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

/// The model of `ir` whose table is `table`: the generator's one lookup by
/// table name over a whole envelope.
fn find_model<'a>(ir: &'a IrEnvelope<SchemaIrPayload>, table: &str) -> Option<&'a SchemaModel> {
    ir.payload
        .models
        .iter()
        .find(|model| model.table_name == table)
}

/// One dialect's up and down file of a generated step, as written to disk.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub struct Rendering {
    /// The up file's full text, headers included.
    pub up: String,
    /// The down file's full text, headers included.
    pub down: String,
    /// The up file's headers.
    pub headers: Headers,
    /// The down file's headers.
    pub down_headers: Headers,
}

/// One step of a generated migration.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub struct GeneratedStep {
    /// `NN`, from 1.
    pub ordinal: u8,
    /// The name after `NN_`.
    pub name: String,
    /// What the step is.
    pub kind: StepKind,
    /// One rendering per target dialect; empty for a data step, whose one
    /// `NN_<name>.py` file the Python side writes from [`Self::data`].
    pub renderings: BTreeMap<StepDialect, Rendering>,
    /// A generated data step's scaffold inputs ([`backfill::DataStep`]).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub data: Option<backfill::DataStep>,
    /// A data step a person writes (`ferro migrate new --data-step <Model>`):
    /// its model's class name, which the Python side writes the step's
    /// skeleton over. Placed by [`generate_with`], never appended after it.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hand_model: Option<String>,
    /// The step's class on each dialect it renders for (ADR-0054), decided
    /// from the step as the layout puts it together ([`step_class`]):
    /// what a run or a baseline records when it applies the step. Empty for a
    /// hand-written SQL step, whose class its file declares
    /// (`-- ferro: expand`), and never written into a file: a class header
    /// would change every applied file's checksum (ADR-0030).
    #[serde(skip)]
    pub class: BTreeMap<StepDialect, StepClass>,
    /// A step carried across from the migration `ferro migrate new
    /// --replace` regenerates: the files of the carry entry it names are
    /// written back byte for byte, under the ordinal this step takes.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub carried: Option<Carried>,
}

/// Where a carried step landed: the placement the generator decides, which
/// the Python side maps to the files it read (`--replace`'s per-file lines)
/// and decides nothing of.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
pub struct Carried {
    /// Which step was carried: its position in [`GenerateOptions::carry`].
    pub carry: usize,
    /// Whether it took the place of a step of its name and kind the
    /// regeneration laid out (a rescaffolded backfill), which it wins over.
    pub over_namesake: bool,
}

/// A step of a replaced migration a person wrote or filled in (a data step,
/// a hand-written SQL step), carried across into the regenerated migration
/// by name with its body intact (`ferro migrate new --replace`). Its header
/// lines (`-- ferro: expand`, …) are part of its body.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CarriedStep {
    /// The name after `NN_`.
    pub name: String,
    /// The up file's text: a data step's one `.py` file, or a hand-written
    /// SQL step's `.up.sql`.
    pub body: String,
    /// [`StepKind::Data`] or [`StepKind::PortableSql`]; generated DDL is
    /// regenerated, never carried.
    pub kind: StepKind,
    /// A hand-written SQL step's `.down.sql` text (`None` for a data step,
    /// whose down lives in its one file).
    #[serde(default)]
    pub down: Option<String>,
}

/// Everything a new migration directory holds, ready to write.
#[derive(Clone, Debug, PartialEq, serde::Serialize)]
pub struct GeneratedMigration {
    /// Its steps, in order.
    pub steps: Vec<GeneratedStep>,
    /// Its snapshot.
    #[serde(serialize_with = "crate::directory::serialize_snapshot")]
    pub snapshot: Snapshot,
    /// The snapshot's `ir.json` text, exactly as it is to be stored.
    pub snapshot_json: String,
    /// What changed: the models added, changed and dropped, the enum types
    /// and labels introduced, renamed and retired, as data beside its one
    /// plain rendering (ADR-0055).
    pub summary: ChangeSummary,
    /// The lines `new` prints after the summary, each once: a hint to declare
    /// a rename where a column was dropped and another added (ADR-0032).
    pub notes: Vec<String>,
    /// Warnings rendering raised (a backend limitation a dialect skips, such as
    /// row security on SQLite), each once.
    pub warnings: Vec<String>,
}

/// What a [`Change`] does to the things it names; serialised as
/// [`ChangeVerb::word`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ChangeVerb {
    /// Added by the migration.
    New,
    /// Altered in place (a model whose table an op edits).
    Changed,
    /// Dropped by the migration.
    Dropped,
    /// Renamed (`old → new`).
    Renamed,
    /// Removed (an enum label).
    Removed,
}

impl ChangeVerb {
    /// The word the plain rendering opens a change with.
    pub fn word(self) -> &'static str {
        match self {
            Self::New => "new",
            Self::Changed => "changed",
            Self::Dropped => "dropped",
            Self::Renamed => "renamed",
            Self::Removed => "removed",
        }
    }
}

impl serde::Serialize for ChangeVerb {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.word())
    }
}

/// What kind of thing a [`Change`] names; serialised as
/// [`ChangeKind::words`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ChangeKind {
    /// Models, by class name.
    Models,
    /// Enum types, by type name.
    EnumTypes,
    /// Enum labels, as `type.label`.
    EnumLabels,
}

impl serde::Serialize for ChangeKind {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.words())
    }
}

impl ChangeKind {
    /// The words the plain rendering names the kind with.
    pub fn words(self) -> &'static str {
        match self {
            Self::Models => "models",
            Self::EnumTypes => "enum types",
            Self::EnumLabels => "enum labels",
        }
    }
}

/// One entry of a [`ChangeSummary`]: what happened to which names of one
/// kind (`new models: Team, TeamMember`).
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub struct Change {
    /// What happened.
    pub verb: ChangeVerb,
    /// To what kind of thing.
    pub kind: ChangeKind,
    /// The names, sorted; never empty.
    pub names: Vec<String>,
}

/// What a migration adds, changes, drops or renames (ADR-0055): the changes
/// as data, in the generator's order, beside the one plain rendering `new`,
/// `check` and the library's error text print. A reader lays the changes out
/// from the data; none takes the text apart.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize)]
pub struct ChangeSummary {
    /// Every change, in the order the rendering names them.
    pub changes: Vec<Change>,
    /// [`ChangeSummary::render`] of `changes`.
    pub text: String,
}

impl ChangeSummary {
    /// The summary of `changes`, with its rendering.
    pub fn new(changes: Vec<Change>) -> Self {
        let text = Self::render(&changes);
        Self { changes, text }
    }

    /// The plain rendering: each change as `<verb> <kind>: <names>`, names
    /// joined with `, ` and changes with `; ` (`new models: Team; changed
    /// models: Account`); empty for no change.
    pub fn render(changes: &[Change]) -> String {
        changes
            .iter()
            .map(|change| {
                format!(
                    "{} {}: {}",
                    change.verb.word(),
                    change.kind.words(),
                    change.names.join(", ")
                )
            })
            .collect::<Vec<_>>()
            .join("; ")
    }

    /// Whether nothing changed.
    pub fn is_empty(&self) -> bool {
        self.changes.is_empty()
    }
}

/// Why `new` writes nothing.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum GenerateError {
    /// The planner decided an op this generator does not generate yet.
    NotGeneratedYet {
        /// The op kind (`AddColumn`, …).
        op: String,
        /// The table, or the enum type, it changes.
        subject: String,
        /// The ticket that generates it.
        ticket: u32,
    },
    /// The models change a table's primary key (B4: the key moves to other
    /// columns, gains or loses one, or a key column's type changes). No emitter
    /// changes a key in place; the refusal is the restructure recipe, and the
    /// Alembic bridge refuses with this same text.
    PrimaryKeyChange {
        /// The table whose key changes.
        table: String,
    },
    /// A column of an existing table moves to or from a native Postgres enum
    /// type (one of two columns of a type now declaring another), which no
    /// statement converts in place; the refusal is the recipe.
    EnumTypeMove {
        /// The table.
        table: String,
        /// The column.
        column: String,
        /// On a move to an enum type from a text column, the `db_type` token
        /// that keeps the values in a text column.
        keep: Option<String>,
    },
    /// The renderer has no statement for an op on a dialect, only a warning
    /// saying why (a cast the pass refuses): writing the file without it
    /// would be a silent omission.
    Unrenderable {
        /// The op kind.
        op: String,
        /// The table it changes.
        table: String,
        /// The dialect.
        dialect: StepDialect,
        /// The renderer's warning.
        warning: String,
    },
    /// The planner reported a change between the two snapshots that it turns
    /// into no op (a drifting foreign key ferro does not own) — writing
    /// nothing for it would be a silent omission.
    Unplanned {
        /// The dialect the plan was for.
        dialect: StepDialect,
        /// The planner's report.
        warning: String,
    },
    /// No target dialect was given.
    NoDialects,
    /// A `--no-backfill` the migration cannot honour, saying why and the fix.
    NoBackfill(String),
    /// A `--data-step` naming a model the migration's snapshot does not hold,
    /// listing those it does.
    DataStep(String),
    /// A carried step (`--replace`) that is generated DDL, named: only a
    /// data step or a hand-written SQL step is carried.
    Carry(String),
    /// A declared rename hint `new` refuses (ADR-0032): its old name is still
    /// declared, or two hints claim one old name.
    Hint(HintError),
    /// An op the planner refuses for a reason only its recipe answers (a row
    /// policy over a generated column the plan drops and adds back): the
    /// refusal, in every emitter's words.
    Refused(Refusal),
    /// An op could not render.
    Render(String),
}

impl std::fmt::Display for GenerateError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            GenerateError::NotGeneratedYet {
                op,
                subject,
                ticket,
            } => write!(f, "not generated yet: {op} on {subject} (ticket #{ticket})"),
            GenerateError::PrimaryKeyChange { table } => Refusal::PrimaryKeyChange {
                table: table.clone(),
            }
            .fmt(f),
            GenerateError::EnumTypeMove {
                table,
                column,
                keep,
            } => Refusal::EnumTypeMove {
                table: table.clone(),
                column: column.clone(),
                keep: keep.clone(),
            }
            .fmt(f),
            GenerateError::Unrenderable {
                op,
                table,
                dialect,
                warning,
            } => write!(
                f,
                "not generated yet: {op} on {table} has no statement on {}: {warning}",
                dialect.suffix().unwrap_or("every dialect")
            ),
            GenerateError::Unplanned { dialect, warning } => write!(
                f,
                "not generated yet: the models change something the planner has no \
                 operation for on {}: {warning}",
                dialect.suffix().unwrap_or("every dialect")
            ),
            GenerateError::NoDialects => write!(
                f,
                "no target dialect: the database's config needs dialects = [...]"
            ),
            GenerateError::NoBackfill(message) | GenerateError::DataStep(message) => {
                f.write_str(message)
            }
            GenerateError::Carry(name) => write!(
                f,
                "a carried step is a data step or a hand-written SQL step; {name} is generated \
                 DDL, which --replace regenerates"
            ),
            GenerateError::Hint(err) => write!(f, "rename hint refused: {err}"),
            GenerateError::Refused(refusal) => refusal.fmt(f),
            GenerateError::Render(message) => f.write_str(message),
        }
    }
}

impl std::error::Error for GenerateError {}

impl From<EmissionError> for GenerateError {
    fn from(err: EmissionError) -> Self {
        GenerateError::Render(err.message)
    }
}

impl From<SnapshotError> for GenerateError {
    fn from(err: SnapshotError) -> Self {
        GenerateError::Render(format!("the generated snapshot {err}"))
    }
}

/// The op's kind as the plan JSON spells it (`AddTable`, …).
fn op_kind(op: &MigrationOp) -> String {
    serde_json::to_value(op)
        .ok()
        .and_then(|value| value.get("kind")?.as_str().map(str::to_string))
        .unwrap_or_else(|| format!("{op:?}"))
}

/// What `op` changes, for a refusal: its table, or the enum type.
fn op_subject(op: &MigrationOp) -> String {
    match op {
        MigrationOp::AddEnumLabel { type_name, .. }
        | MigrationOp::CreateEnumType { type_name, .. }
        | MigrationOp::DropEnumType { type_name }
        | MigrationOp::RenameEnumLabel { type_name, .. }
        | MigrationOp::RemoveEnumLabel { type_name, .. }
        | MigrationOp::RenameEnumType { new: type_name, .. } => type_name.clone(),
        other => other.table().unwrap_or_default().to_string(),
    }
}

/// Which step `op` of a migration's up belongs in, in a migration that has
/// (`data_steps`) or lacks a data step after its schema step: the phase
/// table over its verdict ([`columns::phase`]), or the refusal its verdict
/// carries. An op that demands values of existing rows is
/// [`Phase::Backfill`]: the migration answers it with its expand → backfill →
/// contract ([`backfill`]), and plans every step against the expanded schema,
/// where no op demands anything.
fn phase_of(op: &PlannedOp, data_steps: bool) -> Result<Phase, GenerateError> {
    if let Some(phase) = columns::phase(op, data_steps) {
        return Ok(phase);
    }
    Err(match &op.verdict.execution {
        Execution::Refused(Refusal::PrimaryKeyChange { table }) => {
            GenerateError::PrimaryKeyChange {
                table: table.clone(),
            }
        }
        Execution::Refused(Refusal::EnumTypeMove {
            table,
            column,
            keep,
        }) => GenerateError::EnumTypeMove {
            table: table.clone(),
            column: column.clone(),
            keep: keep.clone(),
        },
        Execution::Refused(refusal @ Refusal::PolicyReadsReplacedColumn { .. }) => {
            GenerateError::Refused(refusal.clone())
        }
        // Between two declared snapshots every op is expressible (ADR-0033):
        // meeting one that is not is a planner bug, said loudly.
        other => GenerateError::Render(format!(
            "{} on {} has no phase step ({other:?}); between two declared snapshots every \
             op is expressible",
            op_kind(&op.op),
            op_subject(&op.op)
        )),
    })
}

/// Refuse an op the renderer answered with a report that stands in for its
/// statement ([`crate::Report::blocks`]: a cast the pass refuses, a change
/// SQLite cannot make in place): the file would otherwise silently leave it
/// out. A report that does not block (row security skipped on a new SQLite
/// table, whose table is created) is reported, not refused.
fn refuse_unrendered(rendered: &[RenderedOp], dialect: Dialect) -> Result<(), GenerateError> {
    for op in rendered {
        if let Some(report) = op.reports.iter().find(|report| report.blocks()) {
            return Err(GenerateError::Unrenderable {
                op: op_kind(&op.op),
                table: op_subject(&op.op),
                dialect: dialect.into(),
                warning: report.text.clone(),
            });
        }
    }
    Ok(())
}

/// The modelset with no models, in `like`'s IR version: the parent of `0001`.
pub(crate) fn empty_modelset(like: &IrEnvelope<SchemaIrPayload>) -> IrEnvelope<SchemaIrPayload> {
    IrEnvelope {
        ir_kind: like.ir_kind.clone(),
        ir_version: like.ir_version,
        payload: SchemaIrPayload {
            dialect_agnostic: like.payload.dialect_agnostic,
            models: Vec::new(),
        },
    }
}

const DESTRUCTIVE: PlanOptions = PlanOptions { destructive: true };

/// Plan `old → new` on `dialect` as two declared snapshots: every drop is
/// planned (a dropped model is always rendered, marked destructive; review is
/// the gate).
fn plan(
    old: &IrEnvelope<SchemaIrPayload>,
    new: &IrEnvelope<SchemaIrPayload>,
    dialect: Dialect,
) -> Plan {
    plan_from_ir(
        &Side::declared(old.clone()),
        &Side::declared(new.clone()),
        dialect,
        DESTRUCTIVE,
    )
}

/// Refuse anything in `plan` this generator does not generate: an op no
/// emitter runs (its verdict's refusal), or a report no op of the same plan
/// answers ([`AnsweredBy`]) — a leftover CHECK's report is answered by the
/// plan's drop of it, a refused rename hint by nothing. Between two declared
/// snapshots every report is the change's own: a snapshot carries no
/// standing live condition.
fn refuse_unsupported(plan: &Plan) -> Result<(), GenerateError> {
    let dialect = plan.dialect();
    for op in &plan.operations {
        phase_of(op, false)?;
    }
    let ops: Vec<MigrationOp> = plan.ops().cloned().collect();
    match plan.reports.iter().find(|report| !report.answered_by(&ops)) {
        None => Ok(()),
        Some(report) => Err(match &report.kind {
            ReportKind::HintRefused(refusal) => GenerateError::Hint(refusal.clone()),
            _ => GenerateError::Unplanned {
                dialect: dialect.into(),
                warning: report.text.clone(),
            },
        }),
    }
}

/// The text of one step file: its headers, then each statement terminated by
/// `;`, a blank line between them. A file with no statements is the one-line
/// `-- ferro: not-applicable`.
fn step_text(headers: &Headers, statements: &[String]) -> String {
    let mut out = headers.render();
    for statement in statements {
        if !out.is_empty() {
            out.push('\n');
        }
        out.push_str(statement);
        out.push_str(";\n");
    }
    out
}

/// The text of every report rendering `ops` from `before` to `after` on
/// `dialect` raises (a backend limitation a dialect skips, such as row
/// security on SQLite), each once, into `warnings`; an op the renderer leaves
/// out with a blocking report is refused. An op on a table SQLite rebuilds
/// is not rendered alone: its rebuild carries it.
fn render_warnings(
    ops: &[MigrationOp],
    before: &IrEnvelope<SchemaIrPayload>,
    after: &IrEnvelope<SchemaIrPayload>,
    dialect: Dialect,
    warnings: &mut Vec<String>,
) -> Result<(), GenerateError> {
    let decided: Vec<PlannedOp> = downs::decided(ops, before, after, dialect);
    let rebuilt = rebuild::tables_to_rebuild(&decided);
    let native: Vec<MigrationOp> = decided
        .into_iter()
        .map(|planned| planned.op)
        .filter(|op| !op.table().is_some_and(|table| rebuilt.contains(table)))
        .collect();
    let rendered = render_ops(
        &native,
        before,
        after,
        dialect,
        ConstraintMode::Plain,
        IndexMode::Plain,
    )?;
    refuse_unrendered(&rendered, dialect)?;
    for report in rendered.into_iter().flat_map(|rendered| rendered.reports) {
        if !warnings.contains(&report.text) {
            warnings.push(report.text);
        }
    }
    Ok(())
}

/// The name a step's file carries for a step named after an artifact or a
/// model: each ASCII letter, digit and `_` kept, every other character
/// written as `u` and its code point in lowercase hex, at least four digits
/// (`größe` is `gru00f6u00dfe`). The migrations reader takes ASCII step names
/// only, so a filesystem that stores names decomposed never hands one back
/// changed. An ASCII name is unchanged.
pub(super) fn ascii_step_name(name: &str) -> String {
    name.chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '_' {
                c.to_string()
            } else {
                format!("u{:04x}", u32::from(c))
            }
        })
        .collect()
}

/// The short name of a model (`Author` for `myapp.models.Author`).
fn short_model_name(model_name: &str) -> &str {
    model_name.rsplit('.').next().unwrap_or(model_name)
}

/// What the up ops change over every dialect, beside the enum labels the
/// models add (`type.label`; a dialect that keeps labels as text has no op
/// for them).
fn summarize(
    ups: &[Vec<MigrationOp>],
    labels: &BTreeSet<String>,
    parent: &IrEnvelope<SchemaIrPayload>,
    target: &IrEnvelope<SchemaIrPayload>,
) -> ChangeSummary {
    let model_of = |ir: &IrEnvelope<SchemaIrPayload>, table: &str| {
        ir.payload
            .models
            .iter()
            .find(|model| model.table_name == table)
            .map(|model| short_model_name(&model.model_name).to_string())
            .unwrap_or_else(|| table.to_string())
    };
    let mut added = BTreeSet::new();
    let mut dropped = BTreeSet::new();
    let mut types_added = BTreeSet::new();
    let mut types_dropped = BTreeSet::new();
    let mut changed = BTreeSet::new();
    let mut types_renamed = BTreeSet::new();
    let mut labels_added = labels.clone();
    let mut labels_renamed = BTreeSet::new();
    let mut labels_removed = BTreeSet::new();
    for op in ups.iter().flatten() {
        match op {
            MigrationOp::AddTable { table } => {
                added.insert(model_of(target, table));
            }
            MigrationOp::DropTable { table } => {
                dropped.insert(model_of(parent, table));
            }
            MigrationOp::CreateEnumType { type_name, .. } => {
                types_added.insert(type_name.clone());
            }
            MigrationOp::DropEnumType { type_name } => {
                types_dropped.insert(type_name.clone());
            }
            MigrationOp::RenameEnumType { old, new } => {
                types_renamed.insert(format!("{old} → {new}"));
            }
            MigrationOp::AddEnumLabel { type_name, label } => {
                labels_added.insert(format!("{type_name}.{label}"));
            }
            MigrationOp::RenameEnumLabel {
                type_name,
                old,
                new,
                ..
            } => {
                labels_renamed.insert(format!("{type_name}.{old} → {new}"));
            }
            MigrationOp::RemoveEnumLabel {
                type_name, label, ..
            } => {
                labels_removed.insert(format!("{type_name}.{label}"));
            }
            other => {
                // An op on a table the migration creates or drops (its row
                // security, #753) is part of the new or the dropped model.
                let whole = |op: &MigrationOp| {
                    matches!(op, MigrationOp::AddTable { table } | MigrationOp::DropTable { table }
                        if Some(table.as_str()) == other.table())
                };
                if let Some(table) = other.table()
                    && !ups.iter().flatten().any(whole)
                {
                    changed.insert(model_of(target, table));
                }
            }
        }
    }
    use ChangeKind::{EnumLabels, EnumTypes, Models};
    use ChangeVerb::{Changed, Dropped, New, Removed, Renamed};
    ChangeSummary::new(
        [
            (New, Models, added),
            (Changed, Models, changed),
            (Dropped, Models, dropped),
            (New, EnumTypes, types_added),
            (Dropped, EnumTypes, types_dropped),
            (Renamed, EnumTypes, types_renamed),
            (New, EnumLabels, labels_added),
            (Renamed, EnumLabels, labels_renamed),
            (Removed, EnumLabels, labels_removed),
        ]
        .into_iter()
        .filter(|(_, _, names)| !names.is_empty())
        .map(|(verb, kind, names)| Change {
            verb,
            kind,
            names: names.into_iter().collect(),
        })
        .collect(),
    )
}

/// The migration that turns `parent` (the head snapshot; `None` before the
/// first migration, which is generated against the empty modelset) into
/// `target`, rendered for every dialect in `dialects`.
///
/// Returns `Ok(None)` when no dialect has anything to do: a difference
/// outside the DDL-bearing projection (a Python default, a back-reference, a
/// method) is not a schema change (ADR-0027).
///
/// # Errors
/// [`GenerateError::NotGeneratedYet`] and [`GenerateError::PrimaryKeyChange`]
/// for a change this generator does not generate yet,
/// [`GenerateError::Unrenderable`] for an op the renderer leaves out with a
/// warning, [`GenerateError::Unplanned`] for a change the planner reports but
/// has no op for, [`GenerateError::Render`] when an op cannot render.
pub fn generate(
    parent: Option<&Snapshot>,
    target: &IrEnvelope<SchemaIrPayload>,
    dialects: &[Dialect],
) -> Result<Option<GeneratedMigration>, GenerateError> {
    generate_with(parent, target, dialects, &GenerateOptions::default())
}

/// What `ferro migrate new` asks of [`generate_with`] beyond the models.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GenerateOptions {
    /// `--no-backfill <table>.<column>`: each column whose backfill becomes
    /// the model's guard step (ADR-0037).
    #[serde(default)]
    pub no_backfill: Vec<String>,
    /// `--data-step <Model>`: a data step a person writes over that model,
    /// placed after every generated data step and before the contract.
    #[serde(default)]
    pub data_step: Option<String>,
    /// `--sql-step <name>`: a portable SQL step a person writes, placed right
    /// before the `--data-step` (which it usually prepares), or last when
    /// there is none.
    #[serde(default)]
    pub sql_step: Option<String>,
    /// `--data-only`: the migration is the `--data-step` alone, with no
    /// schema plan, whatever the models changed; its snapshot is the
    /// parent's, linked to it (ADR-0037).
    #[serde(default)]
    pub data_only: bool,
    /// `--replace`: the replaced migration's data steps and hand-written SQL
    /// steps, in their order. Each takes the place of the first step of its
    /// name and kind the regeneration lays out (a rescaffolded backfill, a
    /// `--data-step` or `--sql-step` of the same name), which it wins over;
    /// any other takes the place a person's step of its kind takes: a data
    /// step after every generated step but the contract (ADR-0025), a SQL
    /// step right before the data steps, or last when there are none.
    #[serde(default)]
    pub carry: Vec<CarriedStep>,
    /// `ferro migrate squash`: the squash's witness, one entry per
    /// migration of the range it replaces, in chain order (ADR-0056), stored
    /// beside the parent link in the snapshot. Empty for every other
    /// migration (`new`, `--replace`), whose snapshot carries none. Read as
    /// the snapshot loader reads one, so a malformed witness is refused
    /// before anything is generated.
    #[serde(default, deserialize_with = "deserialize_witness")]
    pub replaces: Vec<WitnessEntry>,
}

/// [`GenerateOptions::replaces`] in its wire shape (`ir.json`'s): an empty
/// list is no witness; any other value is read by the snapshot loader.
fn deserialize_witness<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Vec<WitnessEntry>, D::Error> {
    let value = <serde_json::Value as serde::Deserialize>::deserialize(deserializer)?;
    if value.as_array().is_some_and(Vec::is_empty) {
        return Ok(Vec::new());
    }
    crate::snapshot::load_witness(&value)
        .map_err(|why| serde::de::Error::custom(format!("the witness {why}")))
}

impl GenerateOptions {
    /// `no_backfill` as `(table, column)` pairs, each once.
    ///
    /// # Errors
    /// [`GenerateError::NoBackfill`] for an entry that is not
    /// `<table>.<column>`.
    pub fn skipped(&self) -> Result<Vec<(String, String)>, GenerateError> {
        let mut out: Vec<(String, String)> = Vec::new();
        for entry in &self.no_backfill {
            let pair = entry
                .split_once('.')
                .filter(|(t, c)| !t.is_empty() && !c.is_empty() && !c.contains('.'))
                .map(|(t, c)| (t.to_string(), c.to_string()))
                .ok_or_else(|| {
                    GenerateError::NoBackfill(format!(
                        "--no-backfill '{entry}': name the column as <table>.<column> (e.g. \
                         author.slug)"
                    ))
                })?;
            if !out.contains(&pair) {
                out.push(pair);
            }
        }
        Ok(out)
    }
}

/// [`generate`] with `options`: a `--no-backfill` column's backfill is its
/// model's guard step, and the steps a person asks for (`--sql-step`,
/// `--data-step`) are laid out here whether or not the models changed. A
/// migration made only of such steps stores the target snapshot; with
/// `--data-only` the target is the parent (no schema plan). `Ok(None)` only
/// when the models change nothing and no step is asked for.
///
/// # Errors
/// What [`generate`] raises, [`GenerateError::NoBackfill`] for a
/// `--no-backfill` the migration cannot honour (malformed, naming a column
/// nothing backfills, or only some of a model's columns, or given when the
/// models change nothing, or beside `--data-only`), and
/// [`GenerateError::DataStep`] for a `--data-step` model the snapshot lacks
/// or a `--data-only` without exactly one `--data-step`.
pub fn generate_with(
    parent: Option<&Snapshot>,
    target: &IrEnvelope<SchemaIrPayload>,
    dialects: &[Dialect],
    options: &GenerateOptions,
) -> Result<Option<GeneratedMigration>, GenerateError> {
    let skipped = options.skipped()?;
    if dialects.is_empty() {
        return Err(GenerateError::NoDialects);
    }
    if options.data_only && !skipped.is_empty() {
        return Err(GenerateError::NoBackfill(
            "--no-backfill replaces a generated backfill, and --data-only generates none; \
             drop one of them"
                .to_string(),
        ));
    }
    if options.data_only && (options.data_step.is_none() || options.sql_step.is_some()) {
        return Err(GenerateError::DataStep(
            "--data-only writes one data step and nothing else; name its model with \
             --data-step <Model> (and drop --sql-step)"
                .to_string(),
        ));
    }
    let empty = empty_modelset(target);
    let parent_ir = parent.map(|snapshot| &snapshot.ir).unwrap_or(&empty);
    // `--data-only` plans nothing: the migration leads from the parent to
    // the parent.
    let target = if options.data_only { parent_ir } else { target };
    let hand = options
        .data_step
        .as_deref()
        .map(|model| backfill::hand_data_step(target, model))
        .transpose()?;
    let sql = options.sql_step.as_ref().map(|name| GeneratedStep {
        ordinal: 0,
        name: name.clone(),
        kind: StepKind::PortableSql,
        renderings: BTreeMap::new(),
        data: None,
        hand_model: None,
        class: BTreeMap::new(),
        carried: None,
    });
    // Declared renames (ADR-0032): the planner puts them first; every other
    // op reads its table from `before`, the parent as the renames leave it.
    // A refused hint stops `new` here, before anything is written.
    let hints = renames::live(parent_ir, target)?;
    let before = renamed_snapshot(parent_ir, &hints);

    // One plan per dialect, every op placed in its step by its verdict, and
    // the schemas between the steps (ADR-0050).
    // A carried data step is a person's data step: what the migration drops
    // waits for it in the contract (ADR-0025).
    if let Some(ddl) = options.carry.iter().find(|c| c.kind == StepKind::Ddl) {
        return Err(GenerateError::Carry(ddl.name.clone()));
    }
    let carries_data = options.carry.iter().any(|c| c.kind == StepKind::Data);
    let layout = stages::Layout::plan(
        parent_ir,
        before,
        target,
        dialects,
        hand.is_some() || carries_data,
    )?;
    let stages::Stages {
        before,
        expanded,
        kept,
        loose,
    } = &layout.stages;
    if layout.is_empty() && !skipped.is_empty() {
        backfill::data_steps(&[], target, &skipped)?;
    }
    if layout.is_empty() && hand.is_none() && sql.is_none() && options.carry.is_empty() {
        return Ok(None);
    }

    let mut warnings = Vec::new();
    let mut staged = Vec::new();
    let mut suggestions = Vec::new();
    for placed in &layout.placed {
        let dialect = placed.dialect;
        let early: Vec<MigrationOp> = placed
            .labels
            .iter()
            .chain(&placed.schema)
            .cloned()
            .collect();
        render_warnings(&early, parent_ir, expanded, dialect, &mut warnings)?;
        for constraint in staging::staged_constraints(&early, before, expanded, dialect)? {
            if !staged.contains(&constraint) {
                staged.push(constraint);
            }
        }
        let ops: Vec<MigrationOp> = placed.plan.ops().cloned().collect();
        for line in renames::suggestions(&ops) {
            if !suggestions.contains(&line) {
                suggestions.push(line);
            }
        }
    }

    // With a backfill, the schema step is the expand (ADR-0040).
    let schema_step = if layout.backfills { "expand" } else { "schema" };
    let mut steps = Vec::new();
    for phase in layout.early_phases() {
        let mut renderings = BTreeMap::new();
        for placed in &layout.placed {
            let dialect = placed.dialect;
            let rendering = if phase == Phase::Labels {
                enums::render_labels_step(&placed.labels, before, expanded, dialect)?
            } else {
                downs::render_down(&placed.schema, parent_ir, expanded, dialect, &hints)?
            };
            renderings.insert(StepDialect::from(dialect), rendering);
        }
        let class = layout
            .placed
            .iter()
            .map(|placed| {
                let sides = Sides {
                    before,
                    target: expanded,
                };
                let class = if phase == Phase::Labels {
                    step_class(&LaidOutStep::Labels {
                        ops: &planned_ops(placed, &placed.labels)?,
                        sides,
                    })
                } else {
                    step_class(&LaidOutStep::Schema(SchemaStep {
                        ops: &planned_ops(placed, &placed.schema)?,
                        sides,
                        dialect: placed.dialect,
                    }))
                };
                Ok((StepDialect::from(placed.dialect), class))
            })
            .collect::<Result<_, GenerateError>>()?;
        steps.push(GeneratedStep {
            ordinal: 0,
            name: match phase {
                Phase::Schema => schema_step.to_string(),
                other => other.step_name().to_string(),
            },
            kind: StepKind::Ddl,
            renderings,
            data: None,
            hand_model: None,
            class,
            carried: None,
        });
    }
    let mut data_steps: Vec<GeneratedStep> =
        backfill::data_steps(&layout.demands, target, &skipped)?
            .into_iter()
            .map(|step| data_class(step, dialects))
            .collect();
    let mut hand = hand.map(|step| data_class(step, dialects));
    let mut sql = sql;
    // The steps `--replace` carries across: each in the place of the first
    // step of its name and kind laid out here (a rescaffolded backfill), which
    // it wins over, or else where a person's step of its kind goes.
    let mut loose_data = Vec::new();
    let mut loose_sql = Vec::new();
    for (at, carry) in options.carry.iter().enumerate() {
        let namesake = data_steps
            .iter_mut()
            .chain(hand.iter_mut())
            .chain(sql.iter_mut())
            .find(|s| s.carried.is_none() && s.name == carry.name && s.kind == carry.kind);
        match (namesake, carry.kind) {
            (Some(namesake), _) => *namesake = carried_step(at, carry, true, dialects),
            (None, StepKind::Data) => loose_data.push(carried_step(at, carry, false, dialects)),
            (None, _) => loose_sql.push(carried_step(at, carry, false, dialects)),
        }
    }
    steps.extend(data_steps);
    for (at, op) in layout.index_ops.iter().enumerate() {
        let (step_before, step_after) = layout.index_stages(at, target);
        let step = staging::index_step(op, &step_before, &step_after, dialects)?;
        let class = step_class(&LaidOutStep::Index { op, target });
        steps.push(with_class(step, dialects, class));
    }
    // The steps a person asks for (`--sql-step`, `--data-step`) or carries
    // (`--replace`), laid out whether or not the models changed: the SQL
    // steps right before the data steps, or last; a data step after every
    // generated step but the contract, which drops what it may still read
    // (ADR-0025). A carried step goes ahead of a new one of its kind.
    let hand: Vec<GeneratedStep> = loose_data.into_iter().chain(hand).collect();
    let sql: Vec<GeneratedStep> = loose_sql.into_iter().chain(sql).collect();
    let (sql_first, sql_last) = if hand.is_empty() {
        (Vec::new(), sql)
    } else {
        (sql, Vec::new())
    };
    if !layout.contracts() {
        // A step every configured dialect would render not-applicable is not
        // generated: only Postgres stages a constraint (ADR-0043).
        if !staged.is_empty() {
            steps.push(constraint_classes(staging::validate_step(
                &staged, dialects,
            )));
        }
        steps.extend(sql_first);
        steps.extend(hand);
    } else {
        // The contract validates what the expand staged (ADR-0043): no
        // separate validate step.
        steps.extend(
            backfill::add_constraint_step(&layout.demands, dialects).map(constraint_classes),
        );
        steps.extend(sql_first);
        steps.extend(hand);
        let held: Vec<Vec<MigrationOp>> = layout
            .placed
            .iter()
            .map(|placed| placed.held.clone())
            .collect();
        let relabel: Vec<Vec<MigrationOp>> = layout
            .placed
            .iter()
            .map(|placed| placed.relabel.clone())
            .collect();
        let contract = backfill::contract_step(
            &layout.demands,
            &staged,
            &held,
            &relabel,
            kept,
            loose,
            target,
            dialects,
        )?;
        // The contract validates what the expand staged and makes each
        // demanded column `NOT NULL` (on SQLite, by a rebuild), beside the
        // drops and label removals it was handed.
        let class = layout
            .placed
            .iter()
            .map(|placed| {
                let ops: Vec<MigrationOp> =
                    placed.held.iter().chain(&placed.relabel).cloned().collect();
                let class = step_class(&LaidOutStep::Contract {
                    ops: &planned_ops(placed, &ops)?,
                    sides: Sides {
                        before: kept,
                        target,
                    },
                    expand: SchemaStep {
                        ops: &planned_ops(placed, &placed.schema)?,
                        sides: Sides {
                            before,
                            target: expanded,
                        },
                        dialect: placed.dialect,
                    },
                    demands: &layout.demands,
                });
                Ok((StepDialect::from(placed.dialect), class))
            })
            .collect::<Result<_, GenerateError>>()?;
        steps.push(GeneratedStep { class, ..contract });
    }
    steps.extend(sql_last);
    for (ordinal, step) in (1u8..).zip(&mut steps) {
        step.ordinal = ordinal;
    }
    backfill::name_reverse(&mut steps);

    // The schema snapshot is the declared modelset the migration was
    // generated from, whether its steps are generated or a person's.
    let bytes = Snapshot::store(
        target,
        parent.map(|snapshot| snapshot.checksum),
        &options.replaces,
    )?;
    let snapshot = Snapshot::load(&bytes)?;
    let snapshot_json = String::from_utf8(bytes).map_err(|err| {
        GenerateError::Render(format!("the generated snapshot is not UTF-8: {err}"))
    })?;
    let changes: Vec<Vec<MigrationOp>> = layout
        .placed
        .iter()
        .map(|placed| placed.plan.ops().cloned().collect())
        .collect();
    Ok(Some(GeneratedMigration {
        steps,
        snapshot,
        snapshot_json,
        summary: summarize(&changes, &layout.labels_added, parent_ir, target),
        notes: suggestions,
        warnings,
    }))
}

/// `ops`, each with the verdict `placed`'s plan decided for it: the
/// inputs of a step's class.
///
/// # Errors
/// [`GenerateError::Render`] for an op the plan did not decide: the layout
/// places only the plan's own ops, so meeting one is a generator bug, said
/// loudly rather than classified without a verdict.
fn planned_ops(
    placed: &stages::Placed,
    ops: &[MigrationOp],
) -> Result<Vec<PlannedOp>, GenerateError> {
    ops.iter()
        .map(|op| {
            placed
                .plan
                .operations
                .iter()
                .find(|planned| &planned.op == op)
                .cloned()
                .ok_or_else(|| {
                    GenerateError::Render(format!(
                        "{} on {} was placed in a step but not planned, so it has no verdict \
                         to classify the step by",
                        op_kind(op),
                        op_subject(op)
                    ))
                })
        })
        .collect()
}

/// The step `carry`, the carry entry at `at`, becomes: its body written back
/// as it was, its class a data step's (`expand`) or, for a hand-written SQL
/// step, the one its file declares when it is applied.
fn carried_step(
    at: usize,
    carry: &CarriedStep,
    over_namesake: bool,
    dialects: &[Dialect],
) -> GeneratedStep {
    let step = GeneratedStep {
        ordinal: 0,
        name: carry.name.clone(),
        kind: carry.kind,
        renderings: BTreeMap::new(),
        data: None,
        hand_model: None,
        class: BTreeMap::new(),
        carried: Some(Carried {
            carry: at,
            over_namesake,
        }),
    };
    if carry.kind == StepKind::Data {
        data_class(step, dialects)
    } else {
        step
    }
}

/// `step` with `class` its class on each of `dialects`.
fn with_class(step: GeneratedStep, dialects: &[Dialect], class: StepClass) -> GeneratedStep {
    GeneratedStep {
        class: dialects
            .iter()
            .map(|&dialect| (StepDialect::from(dialect), class))
            .collect(),
        ..step
    }
}

/// A data step (a generated backfill or guard, a person's, a carried one),
/// with its class on each of `dialects`.
fn data_class(step: GeneratedStep, dialects: &[Dialect]) -> GeneratedStep {
    with_class(step, dialects, step_class(&LaidOutStep::Data))
}

/// A step that only stages or validates constraints (the validate and
/// add-constraint steps), with its class on each dialect it renders for,
/// read off that rendering.
fn constraint_classes(step: GeneratedStep) -> GeneratedStep {
    let class = step
        .renderings
        .iter()
        .map(|(on, rendering)| {
            let class = step_class(&LaidOutStep::Constraints {
                headers: &rendering.headers,
            });
            (*on, class)
        })
        .collect();
    GeneratedStep { class, ..step }
}

/// One thing `ferro migrate check` found wrong.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub struct Problem {
    /// A stable identifier: a [`DirectoryError::kind`], or `ungenerated`.
    pub kind: String,
    /// What is wrong and how to fix it.
    pub message: String,
    /// An `ungenerated` problem's change summary, as data: what the
    /// migration `new` would write changes. Empty for every other kind.
    pub changes: Vec<Change>,
    /// An `ungenerated` problem's message without the summary and notes it
    /// quotes (`the models changed since 0001_initial and no migration
    /// records it; run ...`): what a terminal prints above the summary it
    /// lays out from `changes`. `None` for every other problem.
    pub headline: Option<String>,
    /// The notes an `ungenerated` problem's message quotes after its
    /// summary, one per line, as `new` prints them. Empty for every other
    /// problem.
    pub notes: Vec<String>,
}

/// What `ferro migrate check` reports.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize)]
pub struct CheckReport {
    /// `true` when there is no problem.
    pub ok: bool,
    /// The head migration's directory name, when there is one.
    pub head: Option<String>,
    /// Every problem found.
    pub problems: Vec<Problem>,
}

fn problem(err: &DirectoryError) -> Problem {
    Problem {
        kind: err.kind().to_string(),
        message: err.to_string(),
        changes: Vec::new(),
        headline: None,
        notes: Vec::new(),
    }
}

/// The `ungenerated` problem for a change `since` describes and no
/// migration records: its message quotes the summary's rendering, then
/// each note `new` prints after it, one per line, in parentheses; its
/// headline is the same sentence without them.
fn ungenerated(since: &str, summary: ChangeSummary, notes: Vec<String>) -> Problem {
    const FIX: &str = "; run `ferro migrate new <name>` and commit the migration it writes";
    let said = std::iter::once(&summary.text)
        .chain(&notes)
        .filter(|line| !line.is_empty())
        .map(String::as_str)
        .collect::<Vec<_>>()
        .join("\n");
    Problem {
        kind: "ungenerated".to_string(),
        message: format!("{since} and no migration records it ({said}){FIX}"),
        changes: summary.changes,
        headline: Some(format!("{since} and no migration records it{FIX}")),
        notes,
    }
}

/// The offline check (`ferro migrate check`): read the migrations directory
/// at `path` and report every problem — a malformed directory or broken
/// chain, a DDL step missing a rendering a target dialect needs, and a model
/// change no migration records yet. Reads files only.
pub fn check_migrations(
    path: &Path,
    target: &IrEnvelope<SchemaIrPayload>,
    dialects: &[Dialect],
) -> CheckReport {
    let mut report = CheckReport::default();
    match MigrationsDir::read(path) {
        Err(err) => report.problems.push(problem(&err)),
        Ok(dir) => {
            report.head = dir.head().map(|head| head.dir_name());
            report
                .problems
                .extend(dir.missing_renderings(dialects).iter().map(problem));
            let since = match &report.head {
                Some(head) => format!("the models changed since {head}"),
                None => "there is no migration yet".to_string(),
            };
            let head_snapshot = dir.head().map(|head| &head.snapshot);
            match generate(head_snapshot, target, dialects) {
                Ok(None) => {}
                Ok(Some(migration)) => {
                    report
                        .problems
                        .push(ungenerated(&since, migration.summary, migration.notes))
                }
                Err(err) => report.problems.push(Problem {
                    kind: "ungenerated".to_string(),
                    message: format!(
                        "{since} and no migration records it, and `ferro migrate new` cannot \
                         generate it: {err}"
                    ),
                    changes: Vec::new(),
                    headline: None,
                    notes: Vec::new(),
                }),
            }
        }
    }
    report.ok = report.problems.is_empty();
    report
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::render_create_table;
    use ferro_schema_ir::{
        RowPolicyCommand, RowPolicyExpr, SchemaColumn, SchemaForeignKey, SchemaIndex, SchemaModel,
        SchemaRowPolicy, SchemaRowSecurity,
    };

    const BOTH: [Dialect; 2] = [Dialect::Postgres, Dialect::Sqlite];

    pub(super) fn ir(models: Vec<SchemaModel>) -> IrEnvelope<SchemaIrPayload> {
        IrEnvelope {
            ir_kind: "schema".into(),
            ir_version: 1,
            payload: SchemaIrPayload {
                dialect_agnostic: true,
                models,
            },
        }
    }

    pub(super) fn column(name: &str, logical_type: &str) -> SchemaColumn {
        SchemaColumn {
            renamed_from: None,
            name: name.into(),
            logical_type: logical_type.into(),
            db_type: None,
            db_type_explicit: None,
            nullable: false,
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

    pub(super) fn pk() -> SchemaColumn {
        SchemaColumn {
            primary_key: true,
            autoincrement: true,
            ..column("id", "integer")
        }
    }

    fn status(labels: &[&str]) -> SchemaColumn {
        SchemaColumn {
            enum_values: Some(labels.iter().map(|l| serde_json::json!(l)).collect()),
            enum_type_name: Some("status".into()),
            ..column("status", "string")
        }
    }

    pub(super) fn model(name: &str, columns: Vec<SchemaColumn>) -> SchemaModel {
        SchemaModel {
            renamed_from: None,
            model_name: format!("myapp.models.{name}"),
            table_name: name.to_lowercase(),
            columns,
            foreign_keys: Vec::new(),
            indexes: Vec::new(),
            uniques: Vec::new(),
            checks: Vec::new(),
            table_checks: Vec::new(),
            row_security: None,
        }
    }

    pub(super) fn author() -> SchemaModel {
        model(
            "Author",
            vec![pk(), column("name", "string"), status(&["draft", "live"])],
        )
    }

    pub(super) fn post() -> SchemaModel {
        SchemaModel {
            foreign_keys: vec![SchemaForeignKey {
                renamed_from: None,
                column: "author_id".into(),
                to_table: "author".into(),
                to_column: "id".into(),
                on_delete: Some("CASCADE".into()),
                name: Some("fk_post_author_id_author".into()),
            }],
            indexes: vec![SchemaIndex {
                name: "idx_post_title".into(),
                columns: vec!["title".into()],
                unique: false,
            }],
            ..model(
                "Post",
                vec![
                    pk(),
                    column("author_id", "integer"),
                    SchemaColumn {
                        index: true,
                        ..column("title", "string")
                    },
                ],
            )
        }
    }

    fn snapshot_of(ir: &IrEnvelope<SchemaIrPayload>, parent: Option<&Snapshot>) -> Snapshot {
        Snapshot::load(&Snapshot::store(ir, parent.map(|p| p.checksum), &[]).expect("store"))
            .expect("load")
    }

    /// Every statement the create pass executes for `model` alone, in its
    /// order: its row security last, after the pass's last `CREATE TABLE`.
    pub(super) fn create_pass(model: &SchemaModel, dialect: Dialect) -> Vec<String> {
        let emission = render_create_table(model, dialect).expect("create");
        let mut out = emission.pre_create_sqls;
        out.push(emission.create_sql);
        out.extend(emission.post_create_sqls);
        out.extend(emission.row_security_sqls);
        out
    }

    pub(super) fn file(statements: &[String], headers: &str) -> String {
        let mut out = headers.to_string();
        for statement in statements {
            if !out.is_empty() {
                out.push('\n');
            }
            out.push_str(statement);
            out.push_str(";\n");
        }
        out
    }

    fn rendering(migration: &GeneratedMigration, dialect: StepDialect) -> &Rendering {
        assert_eq!(migration.steps.len(), 1);
        assert_eq!(migration.steps[0].name, "schema");
        assert_eq!(migration.steps[0].ordinal, 1);
        &migration.steps[0].renderings[&dialect]
    }

    #[test]
    fn the_first_migration_creates_the_model_exactly_as_the_create_pass_does() {
        let target = ir(vec![author()]);
        let migration = generate(None, &target, &BOTH)
            .expect("ok")
            .expect("a change");
        assert_eq!(
            migration.steps[0]
                .renderings
                .keys()
                .copied()
                .collect::<Vec<_>>(),
            [StepDialect::Postgres, StepDialect::Sqlite]
        );
        for dialect in BOTH {
            let r = rendering(&migration, dialect.into());
            assert_eq!(
                r.up,
                file(&create_pass(&author(), dialect), ""),
                "{dialect:?}"
            );
            assert_eq!(r.headers, Headers::default());
            assert_eq!(
                r.down_headers,
                Headers::default(),
                "a down is never destructive"
            );
        }
        let pg = rendering(&migration, StepDialect::Postgres);
        assert_eq!(pg.down, "DROP TABLE \"author\";\n\nDROP TYPE \"status\";\n");
        assert_eq!(
            rendering(&migration, StepDialect::Sqlite).down,
            "DROP TABLE \"author\";\n"
        );
        assert_eq!(migration.snapshot.parent_checksum, None);
        assert_eq!(migration.snapshot.ir, target);
        assert_eq!(
            migration.snapshot_json.as_bytes(),
            Snapshot::store(&target, None, &[])
                .expect("store")
                .as_slice()
        );
        assert_eq!(
            migration.summary.changes,
            [
                change(ChangeVerb::New, ChangeKind::Models, &["Author"]),
                change(ChangeVerb::New, ChangeKind::EnumTypes, &["status"]),
            ]
        );
        assert_eq!(
            migration.summary.text,
            "new models: Author; new enum types: status"
        );
        assert!(migration.warnings.is_empty());
    }

    #[test]
    fn a_child_model_is_chained_to_its_parent_snapshot_and_dropped_alone() {
        let first = snapshot_of(&ir(vec![author()]), None);
        let target = ir(vec![author(), post()]);
        let migration = generate(Some(&first), &target, &[Dialect::Postgres])
            .expect("ok")
            .expect("a change");
        assert_eq!(migration.snapshot.parent_checksum, Some(first.checksum));
        assert_eq!(
            migration.steps[0]
                .renderings
                .keys()
                .copied()
                .collect::<Vec<_>>(),
            [StepDialect::Postgres],
            "only the configured dialects are rendered"
        );
        let pg = rendering(&migration, StepDialect::Postgres);
        assert_eq!(pg.up, file(&create_pass(&post(), Dialect::Postgres), ""));
        assert_eq!(pg.down, "DROP TABLE \"post\";\n");
        assert_eq!(
            migration.summary.changes,
            [change(ChangeVerb::New, ChangeKind::Models, &["Post"])]
        );
        assert_eq!(migration.summary.text, "new models: Post");
    }

    #[test]
    fn dropping_models_drops_children_first_and_the_down_recreates_them() {
        let parent = snapshot_of(&ir(vec![author(), post()]), None);
        let target = ir(vec![model("Tag", vec![pk()])]);
        let migration = generate(Some(&parent), &target, &BOTH)
            .expect("ok")
            .expect("a change");
        let pg = rendering(&migration, StepDialect::Postgres);
        assert!(pg.headers.destructive);
        let mut up = create_pass(&model("Tag", vec![pk()]), Dialect::Postgres);
        up.extend([
            "DROP TABLE \"post\"".to_string(),
            "DROP TABLE \"author\"".to_string(),
            "DROP TYPE \"status\"".to_string(),
        ]);
        assert_eq!(pg.up, file(&up, "-- ferro: destructive\n"));
        // The down recreates the parent snapshot's tables, parents first, and
        // drops the table the up created: data-dependent, never destructive.
        let mut down = create_pass(&author(), Dialect::Postgres);
        down.extend(create_pass(&post(), Dialect::Postgres));
        down.push("DROP TABLE \"tag\"".to_string());
        assert_eq!(pg.down, file(&down, "-- ferro: data-dependent\n"));
        assert_eq!(
            migration.summary.changes,
            [
                change(ChangeVerb::New, ChangeKind::Models, &["Tag"]),
                change(ChangeVerb::Dropped, ChangeKind::Models, &["Author", "Post"]),
                change(ChangeVerb::Dropped, ChangeKind::EnumTypes, &["status"]),
            ]
        );
        assert_eq!(
            migration.summary.text,
            "new models: Tag; dropped models: Author, Post; dropped enum types: status"
        );
    }

    #[test]
    fn an_edit_outside_the_ddl_bearing_projection_is_no_schema_change() {
        let parent = snapshot_of(&ir(vec![author()]), None);
        let mut edited = author();
        edited.columns[1].default = Some(serde_json::json!("anonymous"));
        edited.model_name = "myapp.renamed_module.Author".into();
        assert_eq!(generate(Some(&parent), &ir(vec![edited]), &BOTH), Ok(None));
    }

    #[test]
    fn hand_steps_alone_are_laid_out_here_and_store_the_target_snapshot() {
        // The models change nothing that renders DDL, but they did change:
        // the migration's snapshot is the target (the glossary's "declared
        // modelset as it was when a migration was generated").
        let parent = snapshot_of(&ir(vec![author()]), None);
        let mut edited = author();
        edited.columns[1].default = Some(serde_json::json!("anonymous"));
        let target = ir(vec![edited]);
        let sql = GenerateOptions {
            sql_step: Some("audit".into()),
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &target, &BOTH, &sql)
            .expect("ok")
            .expect("a migration");
        assert_eq!(step_names(&migration), ["01_audit"]);
        assert_eq!(migration.steps[0].kind, StepKind::PortableSql);
        assert_eq!(migration.snapshot.ir, target);
        assert_eq!(migration.snapshot.parent_checksum, Some(parent.checksum));
        assert_eq!(
            migration.snapshot_json.as_bytes(),
            Snapshot::store(&target, Some(parent.checksum), &[])
                .expect("store")
                .as_slice()
        );
        assert_eq!(migration.summary.changes, []);
        assert_eq!(migration.summary.text, "");
        // With a data step too, the SQL step goes right before it.
        let both = GenerateOptions {
            data_step: Some("Author".into()),
            ..sql.clone()
        };
        let migration = generate_with(Some(&parent), &target, &BOTH, &both)
            .expect("ok")
            .expect("a migration");
        assert_eq!(step_names(&migration), ["01_audit", "02_backfill_author"]);
        assert_eq!(migration.steps[1].hand_model.as_deref(), Some("Author"));
        // `--data-only` is the same path with no schema plan: whatever the
        // models changed, its snapshot is the parent's, linked to it.
        let changed = ir(vec![with_columns(vec![column("slug", "string")])]);
        let data_only = GenerateOptions {
            data_step: Some("Author".into()),
            data_only: true,
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &changed, &BOTH, &data_only)
            .expect("ok")
            .expect("a migration");
        assert_eq!(step_names(&migration), ["01_backfill_author"]);
        assert_eq!(migration.snapshot.ir, parent.ir);
        assert_eq!(migration.snapshot.parent_checksum, Some(parent.checksum));
    }

    #[test]
    fn a_squash_stores_its_witness_beside_the_parent_link() {
        let parent = snapshot_of(&ir(vec![author()]), None);
        let mut target = ir(vec![with_columns(vec![column("bio", "string")])]);
        target.ir_version = crate::snapshot::CURRENT_SCHEMA_IR_VERSION;
        let witness = serde_json::json!([
            {"migration": "0002_b", "snapshot_checksum": "ab".repeat(48), "steps": [1, 2],
             "replaces": []},
        ]);
        let options: GenerateOptions =
            serde_json::from_value(serde_json::json!({"replaces": witness})).expect("options");
        let migration = generate_with(Some(&parent), &target, &BOTH, &options)
            .expect("ok")
            .expect("a migration");
        assert_eq!(migration.snapshot.replaces, options.replaces);
        assert_eq!(
            migration.snapshot_json.as_bytes(),
            Snapshot::store(&target, Some(parent.checksum), &options.replaces)
                .expect("store")
                .as_slice()
        );
        // No witness, or an empty one, stores none (`new`, `--replace`).
        let none: GenerateOptions =
            serde_json::from_value(serde_json::json!({"replaces": []})).expect("options");
        assert_eq!(none, GenerateOptions::default());
        // A malformed witness is refused as the snapshot loader refuses it.
        let bad = serde_json::from_value::<GenerateOptions>(serde_json::json!({
            "replaces": [{"migration": "0002_b", "snapshot_checksum": "ab", "steps": [1],
                          "replaces": []}]
        }))
        .expect_err("malformed");
        assert!(bad.to_string().contains("not a SHA-384 in hex"), "{bad}");
    }

    /// What the reconciliation pass executes to turn `before` into `after`
    /// on `dialect`, statement by statement.
    fn pass(
        before: &IrEnvelope<SchemaIrPayload>,
        after: &IrEnvelope<SchemaIrPayload>,
        dialect: Dialect,
    ) -> Vec<String> {
        plan(before, after, dialect)
            .render()
            .expect("render")
            .into_iter()
            .flat_map(|rendered| rendered.statements)
            .collect()
    }

    fn with_columns(extra: Vec<SchemaColumn>) -> SchemaModel {
        let mut model = author();
        model.columns.extend(extra);
        model
    }

    fn optional(name: &str, logical_type: &str) -> SchemaColumn {
        SchemaColumn {
            nullable: true,
            ..column(name, logical_type)
        }
    }

    /// The one-step migration from `before` to `after` on `dialects`.
    fn edit(
        before: Vec<SchemaModel>,
        after: Vec<SchemaModel>,
        dialects: &[Dialect],
    ) -> GeneratedMigration {
        let parent = snapshot_of(&ir(before), None);
        generate(Some(&parent), &ir(after), dialects)
            .expect("ok")
            .expect("a change")
    }

    fn refusal(before: Vec<SchemaModel>, after: Vec<SchemaModel>, dialects: &[Dialect]) -> String {
        let parent = snapshot_of(&ir(before), None);
        generate(Some(&parent), &ir(after), dialects)
            .expect_err("refused")
            .to_string()
    }

    #[test]
    fn a_required_column_with_a_literal_default_backfills_it_and_keeps_no_default() {
        let tier = SchemaColumn {
            default: Some(serde_json::json!("free")),
            ..column("tier", "string")
        };
        let after = with_columns(vec![tier]);
        let migration = edit(vec![author()], vec![after.clone()], &BOTH);
        // Postgres: the pass's backfill DEFAULT, dropped in the same step.
        let r = rendering(&migration, StepDialect::Postgres);
        let up = pass(
            &ir(vec![author()]),
            &ir(vec![after.clone()]),
            Dialect::Postgres,
        );
        assert_eq!(r.up, file(&up, ""));
        assert_eq!(
            r.up,
            "ALTER TABLE \"author\" ADD COLUMN \"tier\" varchar NOT NULL DEFAULT 'free';\n\n\
             ALTER TABLE \"author\" ALTER COLUMN \"tier\" DROP DEFAULT;\n"
        );
        assert_eq!(r.down, "ALTER TABLE \"author\" DROP COLUMN \"tier\";\n");
        // SQLite cannot drop a DEFAULT: the table is rebuilt with the column
        // NOT NULL and default-free, the literal copied into every row.
        let r = rendering(&migration, StepDialect::Sqlite);
        assert_eq!(
            r.up,
            "-- ferro: foreign-keys-off\n\n\
             CREATE TABLE IF NOT EXISTS \"_ferro_new_author\" ( \"id\" integer NOT NULL PRIMARY KEY \
             AUTOINCREMENT, \"name\" varchar NOT NULL, \"status\" varchar(5) NOT NULL, \"tier\" \
             varchar NOT NULL );\n\n\
             INSERT INTO \"_ferro_new_author\" (\"id\", \"name\", \"status\", \"tier\") SELECT \"id\", \
             \"name\", \"status\", 'free' FROM \"author\";\n\n\
             DELETE FROM sqlite_sequence WHERE name = '_ferro_new_author';\n\n\
             INSERT INTO sqlite_sequence (name, seq) SELECT '_ferro_new_author', seq FROM \
             sqlite_sequence WHERE name = 'author';\n\n\
             DROP TABLE \"author\";\n\n\
             ALTER TABLE \"_ferro_new_author\" RENAME TO \"author\";\n"
        );
        assert_eq!(r.down, "ALTER TABLE \"author\" DROP COLUMN \"tier\";\n");
    }

    #[test]
    fn dropping_an_optional_column_is_destructive_and_its_down_adds_it_back() {
        let before = with_columns(vec![optional("bio", "string")]);
        let migration = edit(vec![before], vec![author()], &BOTH);
        for dialect in BOTH {
            let r = rendering(&migration, dialect.into());
            assert_eq!(
                r.up,
                "-- ferro: destructive\n\nALTER TABLE \"author\" DROP COLUMN \"bio\";\n"
            );
            assert_eq!(
                r.down,
                "ALTER TABLE \"author\" ADD COLUMN \"bio\" varchar;\n"
            );
            assert_eq!(r.down_headers, Headers::default());
        }
    }

    #[test]
    fn a_dropped_not_null_column_comes_back_not_null_marked_data_dependent() {
        let before = with_columns(vec![column("bio", "string")]);
        let migration = edit(vec![before.clone()], vec![author()], &[Dialect::Postgres]);
        let pg = rendering(&migration, StepDialect::Postgres);
        assert!(pg.headers.destructive);
        assert_eq!(
            pg.down,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" ADD COLUMN \"bio\" varchar;\n\n\
             ALTER TABLE \"author\" ALTER COLUMN \"bio\" SET NOT NULL;\n"
        );
        assert!(pg.down_headers.data_dependent && !pg.down_headers.destructive);
        // SQLite has no SET NOT NULL and refuses a NOT NULL ADD COLUMN with
        // no default: the down is a rebuild, its copy giving the column no
        // value, so a populated table fails it (ADR-0033).
        let migration = edit(vec![before.clone()], vec![author()], &BOTH);
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        assert_eq!(
            sqlite.up,
            "-- ferro: destructive\n\nALTER TABLE \"author\" DROP COLUMN \"bio\";\n"
        );
        let mut down = vec![
            created_as_new(&before),
            "INSERT INTO \"_ferro_new_author\" (\"id\", \"name\", \"status\") \
             SELECT \"id\", \"name\", \"status\" FROM \"author\""
                .to_string(),
        ];
        down.extend(carried_sequence());
        down.extend([
            "DROP TABLE \"author\"".to_string(),
            "ALTER TABLE \"_ferro_new_author\" RENAME TO \"author\"".to_string(),
        ]);
        down.extend(create_pass_indexes(&before));
        assert_eq!(
            sqlite.down,
            file(
                &down,
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
    }

    #[test]
    fn a_dropped_columns_index_and_check_go_with_it() {
        let mut before = with_columns(vec![SchemaColumn {
            index: true,
            ..optional("bio", "string")
        }]);
        before.indexes.push(ferro_schema_ir::SchemaIndex {
            name: "idx_author_bio".into(),
            columns: vec!["bio".into()],
            unique: false,
        });
        before.checks.push(ferro_schema_ir::SchemaCheck {
            name: "ck_author_bio".into(),
            column: "bio".into(),
            values: vec!["'a'".into()],
        });
        let migration = edit(vec![before.clone()], vec![author()], &BOTH);
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        assert_eq!(
            sqlite.up,
            "-- ferro: destructive\n\nDROP INDEX IF EXISTS \"idx_author_bio\";\n\n\
             ALTER TABLE \"author\" DROP COLUMN \"bio\";\n"
        );
        assert!(migration.warnings.is_empty(), "{:?}", migration.warnings);
        let pg = rendering(&migration, StepDialect::Postgres);
        assert_eq!(
            pg.up,
            file(
                &pass(&ir(vec![before]), &ir(vec![author()]), Dialect::Postgres),
                "-- ferro: destructive\n"
            )
        );
        assert!(
            pg.down
                .contains("CREATE INDEX IF NOT EXISTS \"idx_author_bio\"")
        );
    }

    #[test]
    fn a_postgres_type_change_casts_both_ways_marked_data_dependent() {
        let before = with_columns(vec![column("age", "integer")]);
        let after = with_columns(vec![column("age", "string")]);
        let migration = edit(vec![before], vec![after], &[Dialect::Postgres]);
        let pg = rendering(&migration, StepDialect::Postgres);
        assert_eq!(
            pg.up,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" ALTER COLUMN \"age\" TYPE varchar USING \"age\"::varchar;\n"
        );
        assert_eq!(
            pg.down,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" ALTER COLUMN \"age\" TYPE integer USING \"age\"::integer;\n"
        );
    }

    #[test]
    fn relaxing_not_null_on_postgres_and_its_down_sets_it_again() {
        let before = with_columns(vec![column("bio", "string")]);
        let after = with_columns(vec![optional("bio", "string")]);
        let migration = edit(vec![before], vec![after], &[Dialect::Postgres]);
        let pg = rendering(&migration, StepDialect::Postgres);
        assert_eq!(
            pg.up,
            "ALTER TABLE \"author\" ALTER COLUMN \"bio\" DROP NOT NULL;\n"
        );
        assert_eq!(
            pg.down,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" ALTER COLUMN \"bio\" SET NOT NULL;\n"
        );
    }

    /// The step names of `migration`, `NN_name`, in order.
    fn step_names(migration: &GeneratedMigration) -> Vec<String> {
        migration
            .steps
            .iter()
            .map(|step| format!("{:02}_{}", step.ordinal, step.name))
            .collect()
    }

    /// The rendering of the step named `NN_name` on `dialect`.
    fn step<'a>(migration: &'a GeneratedMigration, name: &str, dialect: Dialect) -> &'a Rendering {
        let step = migration
            .steps
            .iter()
            .find(|step| format!("{:02}_{}", step.ordinal, step.name) == name)
            .unwrap_or_else(|| panic!("no step {name} in {:?}", step_names(migration)));
        &step.renderings[&StepDialect::from(dialect)]
    }

    fn unique_name(model: &SchemaModel) -> SchemaModel {
        let mut after = model.clone();
        after.columns[1].unique = true;
        after.uniques.push(ferro_schema_ir::SchemaUnique {
            name: "uq_author_name".into(),
            columns: vec!["name".into()],
        });
        after
    }

    const NOT_APPLICABLE: &str = "-- ferro: not-applicable\n";

    #[test]
    fn a_unique_on_an_existing_table_is_its_own_index_step_on_every_dialect() {
        let after = unique_name(&author());
        let migration = edit(vec![author()], vec![after.clone()], &BOTH);
        assert_eq!(step_names(&migration), ["01_uq_author_name"]);
        assert_eq!(
            migration.summary.changes,
            [change(ChangeVerb::Changed, ChangeKind::Models, &["Author"])]
        );
        assert_eq!(migration.summary.text, "changed models: Author");
        // Postgres: built concurrently outside a transaction, exact from the
        // top; a duplicate fails it, so it is the data-dependent step.
        let pg = step(&migration, "01_uq_author_name", Dialect::Postgres);
        assert_eq!(
            pg.up,
            "-- ferro: no-transaction\n-- ferro: data-dependent\n\n\
             DROP INDEX CONCURRENTLY IF EXISTS \"uq_author_name\";\n\n\
             CREATE UNIQUE INDEX CONCURRENTLY \"uq_author_name\" ON \"author\" (\"name\");\n"
        );
        assert!(pg.headers.no_transaction && pg.headers.data_dependent);
        assert_eq!(
            pg.down,
            "-- ferro: no-transaction\n\n\
             DROP INDEX CONCURRENTLY IF EXISTS \"uq_author_name\";\n"
        );
        // SQLite: the plain statement, in a transaction, under the same step.
        let sqlite = step(&migration, "01_uq_author_name", Dialect::Sqlite);
        assert_eq!(
            sqlite.up,
            "-- ferro: data-dependent\n\n\
             CREATE UNIQUE INDEX IF NOT EXISTS \"uq_author_name\" ON \"author\" (\"name\");\n"
        );
        assert_eq!(sqlite.down, "DROP INDEX IF EXISTS \"uq_author_name\";\n");
        // A SQLite-only project gets the same step.
        let migration = edit(vec![author()], vec![after], &[Dialect::Sqlite]);
        assert_eq!(step_names(&migration), ["01_uq_author_name"]);
    }

    #[test]
    fn dropping_an_index_on_an_existing_table_is_the_reverse_index_step() {
        let before = unique_name(&author());
        let migration = edit(vec![before], vec![author()], &BOTH);
        assert_eq!(step_names(&migration), ["01_uq_author_name"]);
        let pg = step(&migration, "01_uq_author_name", Dialect::Postgres);
        assert_eq!(
            pg.up,
            "-- ferro: no-transaction\n\n\
             DROP INDEX CONCURRENTLY IF EXISTS \"uq_author_name\";\n"
        );
        assert!(!pg.headers.destructive, "an index holds no data");
        assert_eq!(
            pg.down,
            "-- ferro: no-transaction\n-- ferro: data-dependent\n\n\
             DROP INDEX CONCURRENTLY IF EXISTS \"uq_author_name\";\n\n\
             CREATE UNIQUE INDEX CONCURRENTLY \"uq_author_name\" ON \"author\" (\"name\");\n"
        );
        let sqlite = step(&migration, "01_uq_author_name", Dialect::Sqlite);
        assert_eq!(sqlite.up, "DROP INDEX IF EXISTS \"uq_author_name\";\n");
        assert_eq!(
            sqlite.down,
            "-- ferro: data-dependent\n\n\
             CREATE UNIQUE INDEX IF NOT EXISTS \"uq_author_name\" ON \"author\" (\"name\");\n"
        );
    }

    #[test]
    fn a_redefined_index_is_built_over_the_old_one_and_its_down_builds_the_old_one_back() {
        let index = |columns: &[&str]| ferro_schema_ir::SchemaIndex {
            name: "idx_author_lookup".into(),
            columns: columns.iter().map(|c| c.to_string()).collect(),
            unique: false,
        };
        let mut before = author();
        before.indexes.push(index(&["name"]));
        let mut after = author();
        after.indexes.push(index(&["name", "status"]));
        let migration = edit(vec![before], vec![after], &BOTH);
        assert_eq!(step_names(&migration), ["01_idx_author_lookup"]);
        let pg = step(&migration, "01_idx_author_lookup", Dialect::Postgres);
        assert_eq!(
            pg.up,
            "-- ferro: no-transaction\n\n\
             DROP INDEX CONCURRENTLY IF EXISTS \"idx_author_lookup\";\n\n\
             CREATE INDEX CONCURRENTLY \"idx_author_lookup\" ON \"author\" (\"name\", \"status\");\n"
        );
        assert_eq!(
            pg.down,
            "-- ferro: no-transaction\n\n\
             DROP INDEX CONCURRENTLY IF EXISTS \"idx_author_lookup\";\n\n\
             CREATE INDEX CONCURRENTLY \"idx_author_lookup\" ON \"author\" (\"name\");\n"
        );
        // SQLite drops the old definition first too: `IF NOT EXISTS` alone
        // would keep it under the name (ADR-0051).
        let sqlite = step(&migration, "01_idx_author_lookup", Dialect::Sqlite);
        assert_eq!(
            sqlite.up,
            "DROP INDEX IF EXISTS \"idx_author_lookup\";\n\n\
             CREATE INDEX IF NOT EXISTS \"idx_author_lookup\" ON \"author\" (\"name\", \"status\");\n"
        );
        assert_eq!(
            sqlite.down,
            "DROP INDEX IF EXISTS \"idx_author_lookup\";\n\n\
             CREATE INDEX IF NOT EXISTS \"idx_author_lookup\" ON \"author\" (\"name\");\n"
        );
    }

    /// `author` with an optional `email`, unique when `unique`, and the table
    /// check `ck_author_email_nonempty` when `checked`.
    fn author_email(unique: bool, checked: bool) -> SchemaModel {
        let mut model = with_columns(vec![SchemaColumn {
            unique,
            ..optional("email", "string")
        }]);
        if unique {
            model.uniques.push(ferro_schema_ir::SchemaUnique {
                name: "uq_author_email".into(),
                columns: vec!["email".into()],
            });
        }
        if checked {
            model.table_checks.push(ferro_schema_ir::SchemaTableCheck {
                name: "ck_author_email_nonempty".into(),
                predicate: ferro_schema_ir::CheckExpr::IsNotNull {
                    column: "email".into(),
                },
            });
        }
        model
    }

    #[test]
    fn a_check_on_an_existing_postgres_table_is_added_not_valid_and_validated_in_its_own_step() {
        let (before, after) = (author_email(false, false), author_email(false, true));
        let migration = edit(vec![before.clone()], vec![after.clone()], &BOTH);
        assert_eq!(step_names(&migration), ["01_schema", "02_validate"]);
        let add = "ALTER TABLE \"author\" ADD CONSTRAINT \"ck_author_email_nonempty\" \
                   CHECK (\"email\" IS NOT NULL)";
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        // NOT VALID takes its lock for no scan: nothing in it fails on rows.
        assert_eq!(pg.up, format!("{add} NOT VALID;\n"));
        assert_eq!(pg.headers, Headers::default());
        assert_eq!(
            pg.down,
            "ALTER TABLE \"author\" DROP CONSTRAINT \"ck_author_email_nonempty\";\n"
        );
        let validate = step(&migration, "02_validate", Dialect::Postgres);
        assert_eq!(
            validate.up,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" VALIDATE CONSTRAINT \"ck_author_email_nonempty\";\n"
        );
        // There is no un-validate: the down drops it and puts it back
        // NOT VALID, the state its parent step left (ADR-0043).
        assert_eq!(
            validate.down,
            format!(
                "ALTER TABLE \"author\" DROP CONSTRAINT \"ck_author_email_nonempty\";\n\n\
                 {add} NOT VALID;\n"
            )
        );
        // SQLite rebuilds in the schema step, and its validate step is the
        // one-line not-applicable file both ways.
        let sqlite = step(&migration, "01_schema", Dialect::Sqlite);
        assert_eq!(
            sqlite.up,
            file(&rebuild_of(&before, &after, &[]), &sqlite.headers.render())
        );
        let sqlite_validate = step(&migration, "02_validate", Dialect::Sqlite);
        assert_eq!(sqlite_validate.up, NOT_APPLICABLE);
        assert_eq!(sqlite_validate.down, NOT_APPLICABLE);
        // A SQLite-only project gets no validate step at all.
        let migration = edit(vec![before], vec![after], &[Dialect::Sqlite]);
        assert_eq!(step_names(&migration), ["01_schema"]);
    }

    #[test]
    fn the_ticket_transcript_schema_then_index_step_then_validate() {
        let (before, after) = (author_email(false, false), author_email(true, true));
        let migration = edit(vec![before], vec![after], &BOTH);
        assert_eq!(
            step_names(&migration),
            ["01_schema", "02_uq_author_email", "03_validate"]
        );
        assert_eq!(
            step(&migration, "02_uq_author_email", Dialect::Postgres).up,
            "-- ferro: no-transaction\n-- ferro: data-dependent\n\n\
             DROP INDEX CONCURRENTLY IF EXISTS \"uq_author_email\";\n\n\
             CREATE UNIQUE INDEX CONCURRENTLY \"uq_author_email\" ON \"author\" (\"email\");\n"
        );
        assert!(
            !step(&migration, "01_schema", Dialect::Postgres)
                .up
                .contains("uq_author_email")
        );
    }

    #[test]
    fn a_new_columns_index_unique_check_and_foreign_key_are_staged_on_an_existing_postgres_table() {
        let team = model("Team", vec![pk()]);
        let mut after = with_columns(vec![SchemaColumn {
            unique: true,
            ..optional("team_id", "integer")
        }]);
        after.uniques.push(ferro_schema_ir::SchemaUnique {
            name: "uq_author_team_id".into(),
            columns: vec!["team_id".into()],
        });
        after.foreign_keys.push(SchemaForeignKey {
            renamed_from: None,
            column: "team_id".into(),
            to_table: "team".into(),
            to_column: "id".into(),
            on_delete: Some("SET NULL".into()),
            name: Some("fk_author_team_id_team".into()),
        });
        let migration = edit(
            vec![team.clone(), author()],
            vec![team, after.clone()],
            &BOTH,
        );
        assert_eq!(
            step_names(&migration),
            ["01_schema", "02_uq_author_team_id", "03_validate"]
        );
        let fk = "ALTER TABLE \"author\" ADD CONSTRAINT \"fk_author_team_id_team\" FOREIGN KEY \
                  (\"team_id\") REFERENCES \"team\" (\"id\") ON DELETE SET NULL";
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        assert_eq!(
            pg.up,
            format!("ALTER TABLE \"author\" ADD COLUMN \"team_id\" integer;\n\n{fk} NOT VALID;\n")
        );
        // The unique is the index step's; the schema step's down never
        // meets it.
        assert_eq!(pg.down, "ALTER TABLE \"author\" DROP COLUMN \"team_id\";\n");
        assert_eq!(
            step(&migration, "03_validate", Dialect::Postgres).up,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" VALIDATE CONSTRAINT \"fk_author_team_id_team\";\n"
        );
        // SQLite: the inline REFERENCES, the plain unique in its index step,
        // and no validation to do.
        let sqlite = step(&migration, "01_schema", Dialect::Sqlite);
        assert!(sqlite.up.contains("REFERENCES \"team\""), "{}", sqlite.up);
        assert!(!sqlite.up.contains("uq_author_team_id"), "{}", sqlite.up);
        assert_eq!(
            step(&migration, "02_uq_author_team_id", Dialect::Sqlite).up,
            "-- ferro: data-dependent\n\n\
             CREATE UNIQUE INDEX IF NOT EXISTS \"uq_author_team_id\" ON \"author\" (\"team_id\");\n"
        );
        assert_eq!(
            step(&migration, "03_validate", Dialect::Sqlite).up,
            NOT_APPLICABLE
        );
    }

    #[test]
    fn a_retargeted_foreign_key_on_postgres_drops_adds_not_valid_and_validates() {
        let team = model("Team", vec![pk()]);
        let club = model("Club", vec![pk()]);
        let fk = |to: &str| SchemaForeignKey {
            renamed_from: None,
            column: "team_id".into(),
            to_table: to.into(),
            to_column: "id".into(),
            on_delete: Some("CASCADE".into()),
            name: Some(format!("fk_author_team_id_{to}")),
        };
        let mut on_team = with_columns(vec![optional("team_id", "integer")]);
        on_team.foreign_keys.push(fk("team"));
        let mut on_club = on_team.clone();
        on_club.foreign_keys = vec![fk("club")];
        let migration = edit(
            vec![team.clone(), club.clone(), on_team],
            vec![team, club, on_club],
            &[Dialect::Postgres],
        );
        assert_eq!(step_names(&migration), ["01_schema", "02_validate"]);
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        assert_eq!(
            pg.up,
            "ALTER TABLE \"author\" DROP CONSTRAINT \"fk_author_team_id_team\";\n\n\
             ALTER TABLE \"author\" ADD CONSTRAINT \"fk_author_team_id_club\" FOREIGN KEY \
             (\"team_id\") REFERENCES \"club\" (\"id\") ON DELETE CASCADE NOT VALID;\n"
        );
        assert_eq!(
            step(&migration, "02_validate", Dialect::Postgres).up,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" VALIDATE CONSTRAINT \"fk_author_team_id_club\";\n"
        );
    }

    #[test]
    fn several_models_edited_at_once_share_one_schema_step_parents_first() {
        let tag = || model("Tag", vec![pk()]);
        let mut post_after = post();
        post_after.columns.push(optional("subtitle", "string"));
        let author_after = with_columns(vec![optional("bio", "string")]);
        let migration = edit(
            vec![author(), post(), tag()],
            vec![author_after, post_after, tag()],
            &BOTH,
        );
        for dialect in BOTH {
            assert_eq!(
                rendering(&migration, dialect.into()).up,
                "ALTER TABLE \"author\" ADD COLUMN \"bio\" varchar;\n\n\
                 ALTER TABLE \"post\" ADD COLUMN \"subtitle\" varchar;\n"
            );
            assert_eq!(
                rendering(&migration, dialect.into()).down,
                "ALTER TABLE \"author\" DROP COLUMN \"bio\";\n\n\
                 ALTER TABLE \"post\" DROP COLUMN \"subtitle\";\n"
            );
        }
    }

    /// What the create pass writes for `model` on SQLite, its `CREATE TABLE`
    /// naming `_ferro_new_<table>`: a rebuild's first statement (ADR-0034).
    fn created_as_new(model: &SchemaModel) -> String {
        let emission = render_create_table(model, Dialect::Sqlite).expect("create");
        let table = format!("\"{}\"", model.table_name);
        let renamed = format!("\"_ferro_new_{}\"", model.table_name);
        emission.create_sql.replacen(&table, &renamed, 1)
    }

    /// The indexes the create pass builds for `model` after its table.
    fn create_pass_indexes(model: &SchemaModel) -> Vec<String> {
        render_create_table(model, Dialect::Sqlite)
            .expect("create")
            .post_create_sqls
    }

    /// The `author` rebuild's carry of its `AUTOINCREMENT` sequence.
    fn carried_sequence() -> [String; 2] {
        [
            "DELETE FROM sqlite_sequence WHERE name = '_ferro_new_author'".to_string(),
            "INSERT INTO sqlite_sequence (name, seq) SELECT '_ferro_new_author', seq \
             FROM sqlite_sequence WHERE name = 'author'"
                .to_string(),
        ]
    }

    /// The check a rebuild runs on a retyped column of `author`.
    fn guarded(column: &str, target: &str, class: &str) -> Vec<String> {
        vec![
            format!(
                "CREATE TEMP TABLE \"_ferro_rebuild_guard\" (\"value\", CONSTRAINT \
                 \"ferro: author.{column} has a value that cannot become {target}\" CHECK (0))"
            ),
            format!(
                "INSERT INTO \"_ferro_rebuild_guard\" (\"value\") SELECT \"{column}\" FROM \
                 \"_ferro_new_author\" WHERE typeof(\"{column}\") NOT IN ({class}, 'null')"
            ),
            "DROP TABLE \"_ferro_rebuild_guard\"".to_string(),
        ]
    }

    #[test]
    fn a_sqlite_type_change_is_a_table_rebuild_copying_as_it_stands_and_checked_both_ways() {
        let mut before = with_columns(vec![column("age", "integer")]);
        before.columns[1].unique = true;
        before.uniques.push(ferro_schema_ir::SchemaUnique {
            name: "uq_author_name".into(),
            columns: vec!["name".into()],
        });
        let mut after = before.clone();
        after.columns[3] = column("age", "string");
        let migration = edit(vec![before.clone()], vec![after.clone()], &BOTH);
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        let mut up = vec![
            created_as_new(&after),
            "INSERT INTO \"_ferro_new_author\" (\"id\", \"name\", \"status\", \"age\") \
             SELECT \"id\", \"name\", \"status\", \"age\" FROM \"author\""
                .to_string(),
        ];
        up.extend(guarded("age", "varchar", "'text'"));
        up.extend(carried_sequence());
        up.extend([
            "DROP TABLE \"author\"".to_string(),
            "ALTER TABLE \"_ferro_new_author\" RENAME TO \"author\"".to_string(),
        ]);
        up.extend(create_pass_indexes(&after));
        assert_eq!(
            sqlite.up,
            file(
                &up,
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
        assert!(sqlite.headers.foreign_keys_off && sqlite.headers.data_dependent);
        let mut down = vec![
            created_as_new(&before),
            "INSERT INTO \"_ferro_new_author\" (\"id\", \"name\", \"status\", \"age\") \
             SELECT \"id\", \"name\", \"status\", \"age\" FROM \"author\""
                .to_string(),
        ];
        down.extend(guarded("age", "integer", "'integer'"));
        down.extend(carried_sequence());
        down.extend([
            "DROP TABLE \"author\"".to_string(),
            "ALTER TABLE \"_ferro_new_author\" RENAME TO \"author\"".to_string(),
        ]);
        down.extend(create_pass_indexes(&before));
        assert_eq!(
            sqlite.down,
            file(
                &down,
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
        assert!(!sqlite.down_headers.destructive);
        // Postgres: byte-unchanged from #524.
        let pg = rendering(&migration, StepDialect::Postgres);
        assert_eq!(
            pg.up,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" ALTER COLUMN \"age\" TYPE varchar USING \"age\"::varchar;\n"
        );
        assert!(!pg.headers.foreign_keys_off);
    }

    /// The rebuild statements of `table` from `before` into `after` with
    /// `values` copied: what the generator folds a table's changes into.
    fn rebuild_of(
        before: &SchemaModel,
        after: &SchemaModel,
        values: &[(&str, &str)],
    ) -> Vec<String> {
        let casts: Vec<(String, String)> = values
            .iter()
            .map(|(column, value)| (column.to_string(), value.to_string()))
            .collect();
        rebuild::render(&after.table_name, after, before, &casts).expect("rebuild")
    }

    #[test]
    fn two_tables_rebuilt_in_one_phase_share_one_step_and_one_header() {
        let age = |logical: &str| optional("age", logical);
        let author_before = with_columns(vec![age("integer")]);
        let author_after = with_columns(vec![age("string")]);
        let mut post_before = post();
        post_before.columns.push(age("integer"));
        let mut post_after = post();
        post_after.columns.push(age("string"));
        let migration = edit(
            vec![author_before.clone(), post_before.clone()],
            vec![author_after.clone(), post_after.clone()],
            &[Dialect::Sqlite],
        );
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        let cast: [(&str, &str); 0] = [];
        let mut up = rebuild_of(&author_before, &author_after, &cast);
        up.extend(rebuild_of(&post_before, &post_after, &cast));
        assert_eq!(
            sqlite.up,
            file(
                &up,
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
    }

    #[test]
    fn a_step_name_keeps_ascii_and_spells_every_other_character_as_its_code_point() {
        assert_eq!(ascii_step_name("idx_author_email"), "idx_author_email");
        assert_eq!(
            ascii_step_name("idx_messung_größen_idx"),
            "idx_messung_gru00f6u00dfen_idx"
        );
        for name in [
            "idx_author_email",
            "idx_messung_größen_idx",
            "backfill_größe",
        ] {
            let file = format!("01_{}.up.sqlite.sql", ascii_step_name(name));
            assert!(crate::step_file_role(&file).is_some(), "{file}");
        }
    }

    #[test]
    fn a_non_ascii_index_and_model_name_their_steps_in_ascii() {
        let field = "größenänderungsüberprüfungsübertragungsfähigkeit";
        let mut after = with_columns(vec![optional(field, "integer")]);
        let index = ferro_schema_ir::SchemaIndex {
            name: "idx_author_größenänderungsüberprüfungsübertragungsfäh_idx".into(),
            columns: vec![field.into()],
            unique: false,
        };
        after.indexes.push(index);
        let migration = edit(
            vec![with_columns(vec![optional(field, "integer")])],
            vec![after],
            &BOTH,
        );
        let expected = "01_idx_author_gru00f6u00dfenu00e4nderungsu00fcberpru00fcfungsu00fcbertragungsfu00e4h_idx";
        assert_eq!(step_names(&migration), [expected]);
        for step in &migration.steps {
            for dialect in ["postgres", "sqlite"] {
                let file = format!("{:02}_{}.up.{dialect}.sql", step.ordinal, step.name);
                assert!(crate::step_file_role(&file).is_some(), "{file}");
            }
        }
        // A required column added to a model named `Größe` is filled by a
        // backfill step named in ASCII too.
        let größe = || model("Größe", vec![pk()]);
        let mut grown = größe();
        grown.columns.push(column("slug", "string"));
        let migration = edit(vec![größe()], vec![grown], &BOTH);
        assert!(
            step_names(&migration).contains(&"02_backfill_gru00f6u00dfe".to_string()),
            "{:?}",
            step_names(&migration)
        );
    }

    #[test]
    fn a_type_change_and_a_new_index_on_one_table_copy_it_once_and_build_the_index_after() {
        let before = with_columns(vec![
            optional("age", "integer"),
            optional("email", "string"),
        ]);
        let shape = with_columns(vec![optional("age", "string"), optional("email", "string")]);
        let mut after = shape.clone();
        after.indexes.push(ferro_schema_ir::SchemaIndex {
            name: "idx_author_email".into(),
            columns: vec!["email".into()],
            unique: false,
        });
        let migration = edit(
            vec![before.clone()],
            vec![after.clone()],
            &[Dialect::Sqlite],
        );
        assert_eq!(step_names(&migration), ["01_schema", "02_idx_author_email"]);
        // The rebuild recreates the table as it stands after its step; the
        // index step builds the index once, over the copied rows (ADR-0046).
        let sqlite = step(&migration, "01_schema", Dialect::Sqlite);
        assert_eq!(
            sqlite.up,
            file(
                &rebuild_of(&before, &shape, &[]),
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
        assert_eq!(sqlite.up.matches("CREATE TABLE").count(), 1);
        assert!(!sqlite.up.contains("idx_author_email"));
        assert_eq!(
            sqlite.down,
            file(
                &rebuild_of(&shape, &before, &[]),
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
        let index = step(&migration, "02_idx_author_email", Dialect::Sqlite);
        assert_eq!(
            index.up,
            "CREATE INDEX IF NOT EXISTS \"idx_author_email\" ON \"author\" (\"email\");\n"
        );
        assert_eq!(index.down, "DROP INDEX IF EXISTS \"idx_author_email\";\n");
    }

    #[test]
    fn a_check_added_changed_or_dropped_on_sqlite_is_a_rebuild_carrying_it_inline() {
        let plain = with_columns(vec![optional("tier", "string")]);
        let checked = |values: &[&str]| {
            let mut model = plain.clone();
            model.checks.push(ferro_schema_ir::SchemaCheck {
                name: "ck_author_tier".into(),
                column: "tier".into(),
                values: values.iter().map(|v| v.to_string()).collect(),
            });
            model
        };
        let free = checked(&["'free'"]);
        let pro = checked(&["'free'", "'pro'"]);
        for (before, after) in [(&plain, &free), (&free, &pro), (&free, &plain)] {
            // Postgres stages an added or changed check NOT VALID and
            // validates it in its own step; a drop needs no validation.
            let both = edit(vec![before.clone()], vec![after.clone()], &BOTH);
            if after.checks.is_empty() {
                assert_eq!(step_names(&both), ["01_schema"]);
            } else {
                assert_eq!(step_names(&both), ["01_schema", "02_validate"]);
                assert!(
                    step(&both, "01_schema", Dialect::Postgres)
                        .up
                        .contains("CHECK (\"tier\" IN ('free'")
                );
                assert!(
                    step(&both, "01_schema", Dialect::Postgres)
                        .up
                        .contains("NOT VALID")
                );
            }
            let migration = edit(
                vec![before.clone()],
                vec![after.clone()],
                &[Dialect::Sqlite],
            );
            let sqlite = rendering(&migration, StepDialect::Sqlite);
            assert!(sqlite.headers.foreign_keys_off);
            assert_eq!(
                sqlite.up,
                file(&rebuild_of(before, after, &[]), &sqlite.headers.render())
            );
            assert_eq!(
                sqlite.up.contains("CONSTRAINT \"ck_author_tier\""),
                !after.checks.is_empty()
            );
            assert_eq!(
                sqlite.down,
                file(
                    &rebuild_of(after, before, &[]),
                    &sqlite.down_headers.render()
                )
            );
            // Adding or changing a check can fail on the rows; dropping one
            // cannot.
            assert_eq!(sqlite.headers.data_dependent, !after.checks.is_empty());
        }
    }

    #[test]
    fn a_foreign_key_column_dropped_or_retargeted_on_sqlite_is_a_rebuild() {
        let team = model("Team", vec![pk()]);
        let club = model("Club", vec![pk()]);
        let fk = |to: &str| SchemaForeignKey {
            renamed_from: None,
            column: "team_id".into(),
            to_table: to.into(),
            to_column: "id".into(),
            on_delete: Some("CASCADE".into()),
            name: Some(format!("fk_author_team_id_{to}")),
        };
        let mut on_team = with_columns(vec![optional("team_id", "integer")]);
        on_team.foreign_keys.push(fk("team"));
        let mut on_club = on_team.clone();
        on_club.foreign_keys = vec![fk("club")];
        // C3: retarget.
        let migration = edit(
            vec![team.clone(), club.clone(), on_team.clone()],
            vec![team.clone(), club.clone(), on_club.clone()],
            &[Dialect::Sqlite],
        );
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        assert_eq!(
            sqlite.up,
            file(
                &rebuild_of(&on_team, &on_club, &[]),
                &sqlite.headers.render()
            )
        );
        assert!(sqlite.up.contains("REFERENCES \"club\""), "{}", sqlite.up);
        assert!(
            sqlite.down.contains("REFERENCES \"team\""),
            "{}",
            sqlite.down
        );
        // C2: drop the column, and its down puts it back by a rebuild too.
        let plain = author();
        let migration = edit(
            vec![team.clone(), on_team.clone()],
            vec![team.clone(), plain.clone()],
            &[Dialect::Sqlite],
        );
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        assert!(sqlite.headers.destructive && sqlite.headers.foreign_keys_off);
        assert_eq!(
            sqlite.up,
            file(&rebuild_of(&on_team, &plain, &[]), &sqlite.headers.render())
        );
        // Its down puts the column back natively, an inline REFERENCES.
        assert_eq!(
            sqlite.down,
            "ALTER TABLE \"author\" ADD COLUMN \"team_id\" integer REFERENCES \"team\"(\"id\") \
             ON DELETE CASCADE;\n"
        );
        // A1 with a foreign key: native up, rebuilt down.
        let migration = edit(
            vec![team.clone(), plain.clone()],
            vec![team, on_team.clone()],
            &[Dialect::Sqlite],
        );
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        assert!(!sqlite.headers.foreign_keys_off);
        assert!(
            sqlite
                .up
                .starts_with("ALTER TABLE \"author\" ADD COLUMN \"team_id\"")
        );
        assert_eq!(
            sqlite.down,
            file(
                &rebuild_of(&on_team, &plain, &[]),
                "-- ferro: foreign-keys-off\n"
            )
        );
    }

    #[test]
    fn the_generator_refuses_exactly_the_reports_no_op_of_the_plan_answers() {
        let mut checked = author();
        checked
            .table_checks
            .push(ferro_schema_ir::SchemaTableCheck {
                name: "ck_author_named".into(),
                predicate: ferro_schema_ir::CheckExpr::IsNotNull {
                    column: "name".into(),
                },
            });
        let (before, after) = (ir(vec![checked]), ir(vec![author()]));
        for dialect in BOTH {
            // The dropped check's leftover report is answered by its drop.
            let dropped = plan(&before, &after, dialect);
            let leftover = dropped
                .reports
                .iter()
                .find(|report| {
                    report.kind
                        == ReportKind::LeftoverChecks {
                            names: vec!["ck_author_named".into()],
                        }
                })
                .expect("the leftover is reported");
            assert!(leftover.answered_by(&dropped.op_list()), "{dialect:?}");
            assert_eq!(refuse_unsupported(&dropped), Ok(()));
            // The same report with no drop of it is refused, by its text.
            let unanswered = Plan {
                reports: vec![leftover.clone()],
                ..plan(&after, &after, dialect)
            };
            assert!(!leftover.answered_by(&unanswered.op_list()));
            assert_eq!(
                refuse_unsupported(&unanswered),
                Err(GenerateError::Unplanned {
                    dialect: dialect.into(),
                    warning: leftover.text.clone(),
                })
            );
            // A drop of a different check answers nothing, and neither does a
            // drop of the same name on another table: a report is matched by
            // its subject.
            let other = vec![MigrationOp::DropCheck {
                table: "author".into(),
                name: "ck_author_other".into(),
            }];
            assert!(!leftover.answered_by(&other));
            let elsewhere = vec![MigrationOp::DropCheck {
                table: "book".into(),
                name: "ck_author_named".into(),
            }];
            assert!(!leftover.answered_by(&elsewhere));
        }
        // A refused hint is answered by no op, and refused as the hint it is.
        let refusal = HintError::OldStillDeclared {
            table: "author".into(),
            field: None,
            old: "author".into(),
            join_table: false,
        };
        let hinted = Plan {
            reports: vec![crate::plan::hint_refusal_warning(&refusal)],
            ..Plan::unplaced(Vec::new())
        };
        assert_eq!(
            refuse_unsupported(&hinted),
            Err(GenerateError::Hint(refusal))
        );
    }

    #[test]
    fn a_column_a_table_check_names_is_dropped_with_its_check_in_one_rebuild() {
        let mut before = with_columns(vec![optional("age", "integer")]);
        before.table_checks.push(ferro_schema_ir::SchemaTableCheck {
            name: "ck_author_age_positive".into(),
            predicate: ferro_schema_ir::CheckExpr::IsNotNull {
                column: "age".into(),
            },
        });
        let migration = edit(vec![before.clone()], vec![author()], &[Dialect::Sqlite]);
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        assert!(sqlite.headers.foreign_keys_off && sqlite.headers.destructive);
        assert_eq!(
            sqlite.up,
            file(
                &rebuild_of(&before, &author(), &[]),
                &sqlite.headers.render()
            )
        );
        assert_eq!(
            sqlite.down,
            file(
                &rebuild_of(&author(), &before, &[]),
                &sqlite.down_headers.render()
            )
        );
    }

    #[test]
    fn a_required_foreign_key_column_with_a_default_copies_the_default_into_its_rows() {
        let team = model("Team", vec![pk()]);
        let mut after = with_columns(vec![SchemaColumn {
            default: Some(serde_json::json!(1)),
            ..column("team_id", "integer")
        }]);
        after.foreign_keys.push(SchemaForeignKey {
            renamed_from: None,
            column: "team_id".into(),
            to_table: "team".into(),
            to_column: "id".into(),
            on_delete: Some("CASCADE".into()),
            name: Some("fk_author_team_id_team".into()),
        });
        let migration = edit(
            vec![team.clone(), author()],
            vec![team, after.clone()],
            &[Dialect::Sqlite],
        );
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        assert_eq!(
            sqlite.up,
            file(
                &rebuild_of(&author(), &after, &[("team_id", "1")]),
                &sqlite.headers.render()
            )
        );
        assert!(sqlite.headers.foreign_keys_off);
    }

    const NOT_NULL_CHECK: &str = "ALTER TABLE \"author\" ADD CONSTRAINT \
         \"_ferro_notnull_author_slug\" CHECK (\"slug\" IS NOT NULL) NOT VALID";
    const DROP_NOT_NULL_CHECK: &str =
        "ALTER TABLE \"author\" DROP CONSTRAINT \"_ferro_notnull_author_slug\"";

    #[test]
    fn a3_a_required_column_is_expanded_backfilled_staged_and_contracted() {
        let after = with_columns(vec![column("slug", "string")]);
        let migration = edit(vec![author()], vec![after.clone()], &BOTH);
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_author",
                "03_add_constraint",
                "04_contract"
            ]
        );
        let pg = |name| step(&migration, name, Dialect::Postgres);
        assert_eq!(
            pg("01_expand").up,
            "ALTER TABLE \"author\" ADD COLUMN \"slug\" varchar;\n"
        );
        assert_eq!(
            pg("01_expand").down,
            "ALTER TABLE \"author\" DROP COLUMN \"slug\";\n"
        );
        assert_eq!(pg("03_add_constraint").up, format!("{NOT_NULL_CHECK};\n"));
        assert_eq!(
            pg("03_add_constraint").down,
            format!("{DROP_NOT_NULL_CHECK};\n")
        );
        assert_eq!(
            pg("04_contract").up,
            format!(
                "-- ferro: data-dependent\n\n\
                 ALTER TABLE \"author\" VALIDATE CONSTRAINT \"_ferro_notnull_author_slug\";\n\n\
                 ALTER TABLE \"author\" ALTER COLUMN \"slug\" SET NOT NULL;\n\n\
                 {DROP_NOT_NULL_CHECK};\n"
            )
        );
        assert_eq!(
            pg("04_contract").down,
            format!(
                "{NOT_NULL_CHECK};\n\n\
                 ALTER TABLE \"author\" ALTER COLUMN \"slug\" DROP NOT NULL;\n"
            )
        );
        // SQLite: the same numbers; the staged check is not-applicable and
        // the contract is the rebuild to the target shape.
        let sqlite = |name| step(&migration, name, Dialect::Sqlite);
        assert_eq!(
            sqlite("01_expand").up,
            "ALTER TABLE \"author\" ADD COLUMN \"slug\" varchar;\n"
        );
        assert_eq!(sqlite("03_add_constraint").up, NOT_APPLICABLE);
        assert_eq!(sqlite("03_add_constraint").down, NOT_APPLICABLE);
        let relaxed = with_columns(vec![optional("slug", "string")]);
        assert_eq!(
            sqlite("04_contract").up,
            file(
                &rebuild::render("author", &after, &relaxed, &[]).expect("rebuild"),
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
        assert_eq!(
            sqlite("04_contract").down,
            file(
                &rebuild::render("author", &relaxed, &after, &[]).expect("rebuild"),
                "-- ferro: foreign-keys-off\n"
            )
        );
        // The data step is the Python side's to write, from its inputs.
        let data = &migration.steps[1];
        assert_eq!(data.kind, StepKind::Data);
        assert!(data.renderings.is_empty());
        assert_eq!(
            data.data,
            Some(backfill::DataStep {
                model: "Author".into(),
                table: "author".into(),
                columns: vec![backfill::DemandedColumn {
                    name: "slug".into(),
                    reason: backfill::Reason::NoDefault,
                }],
                driver: backfill::Driver::Chunked,
                key: Some("id".into()),
                reverse: "01_expand.down.sql drops the column".into(),
                guard: false,
            })
        );
        assert_eq!(
            migration.summary.changes,
            [change(ChangeVerb::Changed, ChangeKind::Models, &["Author"])]
        );
        assert_eq!(migration.summary.text, "changed models: Author");
    }

    fn data_of<'a>(migration: &'a GeneratedMigration, name: &str) -> &'a backfill::DataStep {
        migration
            .steps
            .iter()
            .find(|step| format!("{:02}_{}", step.ordinal, step.name) == name)
            .and_then(|step| step.data.as_ref())
            .unwrap_or_else(|| panic!("no data step {name} in {:?}", step_names(migration)))
    }

    #[test]
    fn a7a_making_a_column_required_has_no_expand_and_the_same_contract() {
        let before = with_columns(vec![optional("slug", "string")]);
        let after = with_columns(vec![column("slug", "string")]);
        for dialects in [&BOTH[..], &[Dialect::Postgres][..]] {
            let migration = edit(vec![before.clone()], vec![after.clone()], dialects);
            assert_eq!(
                step_names(&migration),
                ["01_backfill_author", "02_add_constraint", "03_contract"]
            );
            assert_eq!(
                step(&migration, "02_add_constraint", Dialect::Postgres).up,
                format!("{NOT_NULL_CHECK};\n")
            );
            assert!(
                step(&migration, "03_contract", Dialect::Postgres)
                    .up
                    .contains("ALTER COLUMN \"slug\" SET NOT NULL")
            );
            let data = data_of(&migration, "01_backfill_author");
            assert_eq!(data.columns[0].reason, backfill::Reason::NowNotNull);
            assert_eq!(
                data.reverse,
                "slug was nullable before this migration, so the values written stay"
            );
        }
        let migration = edit(vec![before.clone()], vec![after.clone()], &BOTH);
        assert_eq!(
            step(&migration, "03_contract", Dialect::Sqlite).up,
            file(
                &rebuild::render("author", &after, &before, &[]).expect("rebuild"),
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
    }

    #[test]
    fn c1_a_required_foreign_key_is_added_not_valid_in_the_expand_and_validated_in_the_contract() {
        let editor = SchemaForeignKey {
            renamed_from: None,
            column: "editor_id".into(),
            to_table: "author".into(),
            to_column: "id".into(),
            on_delete: Some("CASCADE".into()),
            name: Some("fk_post_editor_id_author".into()),
        };
        let mut after = post();
        after.columns.push(column("editor_id", "integer"));
        after.foreign_keys.push(editor);
        let migration = edit(vec![author(), post()], vec![author(), after.clone()], &BOTH);
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_post",
                "03_add_constraint",
                "04_contract"
            ]
        );
        let expand = step(&migration, "01_expand", Dialect::Postgres);
        assert_eq!(
            expand.up,
            "ALTER TABLE \"post\" ADD COLUMN \"editor_id\" integer;\n\n\
             ALTER TABLE \"post\" ADD CONSTRAINT \"fk_post_editor_id_author\" FOREIGN KEY \
             (\"editor_id\") REFERENCES \"author\" (\"id\") ON DELETE CASCADE NOT VALID;\n"
        );
        let contract = step(&migration, "04_contract", Dialect::Postgres);
        assert_eq!(
            contract.up,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"post\" VALIDATE CONSTRAINT \"_ferro_notnull_post_editor_id\";\n\n\
             ALTER TABLE \"post\" VALIDATE CONSTRAINT \"fk_post_editor_id_author\";\n\n\
             ALTER TABLE \"post\" ALTER COLUMN \"editor_id\" SET NOT NULL;\n\n\
             ALTER TABLE \"post\" DROP CONSTRAINT \"_ferro_notnull_post_editor_id\";\n"
        );
        assert!(
            contract.down.ends_with(
                "ALTER TABLE \"post\" DROP CONSTRAINT \"fk_post_editor_id_author\";\n\n\
                 ALTER TABLE \"post\" ADD CONSTRAINT \"fk_post_editor_id_author\" FOREIGN KEY \
                 (\"editor_id\") REFERENCES \"author\" (\"id\") ON DELETE CASCADE NOT VALID;\n"
            ),
            "{}",
            contract.down
        );
        assert_eq!(
            data_of(&migration, "02_backfill_post").columns[0].reason,
            backfill::Reason::RequiredFk
        );
    }

    #[test]
    fn a_check_and_a_unique_on_the_new_column_ride_the_expand_the_index_step_and_the_contract() {
        let mut after = with_columns(vec![SchemaColumn {
            unique: true,
            ..column("slug", "string")
        }]);
        after.uniques.push(ferro_schema_ir::SchemaUnique {
            name: "uq_author_slug".into(),
            columns: vec!["slug".into()],
        });
        after.table_checks.push(ferro_schema_ir::SchemaTableCheck {
            name: "ck_author_slug_nonempty".into(),
            predicate: ferro_schema_ir::CheckExpr::Cmp {
                column: "slug".into(),
                op: ferro_schema_ir::CheckCmpOp::Ne,
                other: ferro_schema_ir::CheckOperand::Literal { token: "''".into() },
            },
        });
        let migration = edit(vec![author()], vec![after], &BOTH);
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_author",
                "03_uq_author_slug",
                "04_add_constraint",
                "05_contract"
            ]
        );
        let pg = step(&migration, "01_expand", Dialect::Postgres);
        assert!(
            pg.up.contains("ADD CONSTRAINT \"ck_author_slug_nonempty\"")
                && pg.up.contains("NOT VALID"),
            "{}",
            pg.up
        );
        let contract = step(&migration, "05_contract", Dialect::Postgres);
        let validate_nn = contract
            .up
            .find("VALIDATE CONSTRAINT \"_ferro_notnull_author_slug\"")
            .expect("the staged NOT NULL is validated");
        let validate_ck = contract
            .up
            .find("VALIDATE CONSTRAINT \"ck_author_slug_nonempty\"")
            .expect("the expand's check is validated");
        assert!(validate_nn < validate_ck, "a late NULL fails first");
    }

    #[test]
    fn two_columns_on_one_model_share_a_backfill_and_two_models_get_one_each_parent_first() {
        let author_after = with_columns(vec![column("slug", "string"), column("bio", "string")]);
        let mut post_after = post();
        post_after.columns.push(column("summary", "string"));
        // The child is declared first; the parent's step still comes first.
        let migration = edit(
            vec![post(), author()],
            vec![post_after, author_after],
            &[Dialect::Postgres],
        );
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_author",
                "03_backfill_post",
                "04_add_constraint",
                "05_contract"
            ]
        );
        let names: Vec<&str> = data_of(&migration, "02_backfill_author")
            .columns
            .iter()
            .map(|c| c.name.as_str())
            .collect();
        assert_eq!(names, ["slug", "bio"]);
        assert_eq!(
            data_of(&migration, "02_backfill_author").reverse,
            "01_expand.down.sql drops the columns"
        );
    }

    #[test]
    fn no_backfill_makes_the_data_step_the_guard_under_its_number() {
        let after = with_columns(vec![column("slug", "string")]);
        let parent = snapshot_of(&ir(vec![author()]), None);
        let options = GenerateOptions {
            no_backfill: vec!["author.slug".into()],
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &ir(vec![after.clone()]), &BOTH, &options)
            .expect("ok")
            .expect("a change");
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_guard_author",
                "03_add_constraint",
                "04_contract"
            ]
        );
        assert!(data_of(&migration, "02_guard_author").guard);
        // Nothing to back fill: the flag has nothing to replace.
        let malformed = GenerateOptions {
            no_backfill: vec!["slug".into()],
            ..GenerateOptions::default()
        };
        assert_eq!(
            generate_with(Some(&parent), &ir(vec![after]), &BOTH, &malformed)
                .expect_err("refused")
                .to_string(),
            "--no-backfill 'slug': name the column as <table>.<column> (e.g. author.slug)"
        );
        assert!(
            generate_with(Some(&parent), &ir(vec![author()]), &BOTH, &options)
                .expect_err("refused")
                .to_string()
                .contains("the models change nothing that asks existing rows for a value")
        );
    }

    #[test]
    fn a_sqlite_only_project_has_no_add_constraint_step() {
        let after = with_columns(vec![column("slug", "string")]);
        let migration = edit(vec![author()], vec![after], &[Dialect::Sqlite]);
        assert_eq!(
            step_names(&migration),
            ["01_expand", "02_backfill_author", "03_contract"]
        );
    }

    /// `author(id, name, status)` → `author(id, slug required, status)`:
    /// `name` dropped, `slug` backfilled — from `name` (F1).
    fn slug_for_name() -> SchemaModel {
        model(
            "Author",
            vec![pk(), column("slug", "string"), status(&["draft", "live"])],
        )
    }

    /// `after` with `author.name` as the parent declares it, at its place:
    /// the table between the expand and the contract.
    fn keeping_name(after: &SchemaModel) -> SchemaModel {
        let mut kept = after.clone();
        kept.columns.insert(1, column("name", "string"));
        kept
    }

    const DROP_NAME: &str = "ALTER TABLE \"author\" DROP COLUMN \"name\"";
    const RESTORE_NAME: &str = "ALTER TABLE \"author\" ADD COLUMN \"name\" varchar;\n\n\
         ALTER TABLE \"author\" ALTER COLUMN \"name\" SET NOT NULL;\n";

    #[test]
    fn f1_a_column_dropped_beside_a_backfill_is_dropped_by_the_contract() {
        let after = slug_for_name();
        let migration = edit(vec![author()], vec![after.clone()], &BOTH);
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_author",
                "03_add_constraint",
                "04_contract"
            ]
        );
        // The backfill still finds `name`: the expand only adds.
        for dialect in BOTH {
            let expand = step(&migration, "01_expand", dialect);
            assert_eq!(
                expand.up, "ALTER TABLE \"author\" ADD COLUMN \"slug\" varchar;\n",
                "{dialect:?}"
            );
            assert_eq!(
                expand.down, "ALTER TABLE \"author\" DROP COLUMN \"slug\";\n",
                "{dialect:?}"
            );
        }
        let pg = step(&migration, "04_contract", Dialect::Postgres);
        assert_eq!(
            pg.up,
            format!(
                "-- ferro: destructive\n-- ferro: data-dependent\n\n\
                 ALTER TABLE \"author\" VALIDATE CONSTRAINT \"_ferro_notnull_author_slug\";\n\n\
                 ALTER TABLE \"author\" ALTER COLUMN \"slug\" SET NOT NULL;\n\n\
                 {DROP_NOT_NULL_CHECK};\n\n\
                 {DROP_NAME};\n"
            )
        );
        // The down puts `name` back as the parent declares it (ADR-0033).
        assert_eq!(
            pg.down,
            format!(
                "-- ferro: data-dependent\n\n\
                 {RESTORE_NAME}\n\
                 {NOT_NULL_CHECK};\n\n\
                 ALTER TABLE \"author\" ALTER COLUMN \"slug\" DROP NOT NULL;\n"
            )
        );
        // SQLite: the drop folds into the contract's one rebuild of the table.
        let kept = keeping_name(&with_slug_optional(&after));
        let sqlite = step(&migration, "04_contract", Dialect::Sqlite);
        assert_eq!(
            sqlite.up,
            file(
                &rebuild::render("author", &after, &kept, &[]).expect("rebuild"),
                "-- ferro: foreign-keys-off\n-- ferro: destructive\n-- ferro: data-dependent\n"
            )
        );
        assert!(!sqlite.up.contains("\"name\""), "{}", sqlite.up);
        assert_eq!(
            sqlite.down,
            file(
                &rebuild::render("author", &kept, &after, &[]).expect("rebuild"),
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
        assert_eq!(
            data_of(&migration, "02_backfill_author").reverse,
            "01_expand.down.sql drops the column"
        );
    }

    fn with_slug_optional(model: &SchemaModel) -> SchemaModel {
        let mut loose = model.clone();
        for col in &mut loose.columns {
            if col.name == "slug" {
                col.nullable = true;
            }
        }
        loose
    }

    #[test]
    fn f1_a_dropped_table_and_its_type_wait_for_the_contract_type_after_table() {
        let mood = SchemaColumn {
            enum_values: Some(vec![serde_json::json!("calm")]),
            enum_type_name: Some("mood".into()),
            ..column("mood", "string")
        };
        let note = model("Note", vec![pk(), mood]);
        let after = with_columns(vec![column("slug", "string")]);
        let migration = edit(vec![author(), note.clone()], vec![after], &BOTH);
        for dialect in BOTH {
            let expand = step(&migration, "01_expand", dialect);
            assert!(!expand.up.contains("DROP"), "{dialect:?}: {}", expand.up);
            assert!(!expand.down.contains("CREATE TABLE"), "{}", expand.down);
        }
        let pg = step(&migration, "04_contract", Dialect::Postgres);
        assert!(pg.headers.destructive);
        assert!(
            pg.up
                .ends_with("DROP TABLE \"note\";\n\nDROP TYPE \"mood\";\n"),
            "{}",
            pg.up
        );
        let mut recreated = create_pass(&note, Dialect::Postgres);
        recreated.push(NOT_NULL_CHECK.to_string());
        assert!(
            pg.down
                .starts_with(&file(&recreated[..1], "-- ferro: data-dependent\n")),
            "{}",
            pg.down
        );
        assert!(
            pg.down
                .contains(&file(&create_pass(&note, Dialect::Postgres), "")),
            "{}",
            pg.down
        );
        let sqlite = step(&migration, "04_contract", Dialect::Sqlite);
        // The drop, then the backfilled table's rebuild.
        assert!(
            sqlite.up.starts_with(
                "-- ferro: foreign-keys-off\n-- ferro: destructive\n-- ferro: data-dependent\n\n\
                 DROP TABLE \"note\";\n"
            ),
            "{}",
            sqlite.up
        );
        assert!(
            sqlite
                .down
                .ends_with(&file(&create_pass(&note, Dialect::Sqlite), "")),
            "{}",
            sqlite.down
        );
        assert!(sqlite.down_headers.data_dependent);
    }

    #[test]
    fn f1_a_dropped_columns_index_waits_with_it_and_drops_before_it() {
        let mut untitled = post();
        untitled.columns.retain(|col| col.name != "title");
        untitled.indexes.clear();
        let migration = edit(
            vec![author(), post()],
            vec![with_columns(vec![column("slug", "string")]), untitled],
            &BOTH,
        );
        for dialect in BOTH {
            let expand = step(&migration, "01_expand", dialect);
            assert!(!expand.up.contains("title"), "{dialect:?}: {}", expand.up);
        }
        let sqlite = step(&migration, "04_contract", Dialect::Sqlite);
        assert!(
            sqlite.up.contains(
                "-- ferro: destructive\n-- ferro: data-dependent\n\n\
                 DROP INDEX IF EXISTS \"idx_post_title\";\n\n\
                 ALTER TABLE \"post\" DROP COLUMN \"title\";\n"
            ),
            "{}",
            sqlite.up
        );
        let pg = step(&migration, "04_contract", Dialect::Postgres);
        assert!(
            pg.up
                .ends_with("ALTER TABLE \"post\" DROP COLUMN \"title\";\n"),
            "{}",
            pg.up
        );
        assert!(
            pg.down
                .contains("CREATE INDEX IF NOT EXISTS \"idx_post_title\""),
            "{}",
            pg.down
        );
    }

    #[test]
    fn f1_a_dropped_foreign_key_column_is_one_held_back_op_its_key_going_with_it() {
        let mut keyless = post();
        keyless.columns.retain(|col| col.name != "author_id");
        keyless.foreign_keys.clear();
        let parent = ir(vec![author(), post()]);
        let shape = ir(vec![
            with_columns(vec![column("slug", "string")]),
            keyless.clone(),
        ]);
        // The phase table holds back the column's drop and nothing else on
        // post: no op of its own drops the key.
        for dialect in BOTH {
            let ops: Vec<PlannedOp> = plan(&parent, &shape, dialect)
                .operations
                .into_iter()
                .filter(|planned| planned.op.table() == Some("post"))
                .collect();
            let drop = MigrationOp::DropColumn {
                table: "post".into(),
                column: "author_id".into(),
            };
            let held: Vec<MigrationOp> = ops.iter().map(|planned| planned.op.clone()).collect();
            assert_eq!(held, std::slice::from_ref(&drop), "{dialect:?}");
            assert_eq!(phase_of(&ops[0], true), Ok(Phase::Contract));
            // What comes back for the data steps is exactly the column and
            // the key it carries.
            let kept = backfill::with_drops_kept(&shape, &parent, &[drop]);
            assert_eq!(kept.payload.models[1], post(), "{dialect:?}");
        }
        let migration = edit(
            vec![author(), post()],
            vec![with_columns(vec![column("slug", "string")]), keyless],
            &BOTH,
        );
        for dialect in BOTH {
            let expand = step(&migration, "01_expand", dialect);
            assert!(!expand.up.contains("post"), "{dialect:?}: {}", expand.up);
        }
        let pg = step(&migration, "04_contract", Dialect::Postgres);
        assert!(
            pg.up
                .ends_with("ALTER TABLE \"post\" DROP COLUMN \"author_id\";\n"),
            "{}",
            pg.up
        );
        assert!(pg.down.contains("FOREIGN KEY"), "{}", pg.down);
        // SQLite drops a foreign-key column by rebuilding its table.
        let sqlite = step(&migration, "04_contract", Dialect::Sqlite);
        assert!(
            sqlite
                .up
                .contains("CREATE TABLE IF NOT EXISTS \"_ferro_new_post\""),
            "{}",
            sqlite.up
        );
        assert!(sqlite.headers.destructive && sqlite.headers.foreign_keys_off);
    }

    #[test]
    fn f1_a_hand_data_step_puts_the_drop_in_a_contract_after_it() {
        let after = with_slug_optional(&slug_for_name());
        let parent = snapshot_of(&ir(vec![author()]), None);
        let options = GenerateOptions {
            data_step: Some("Author".into()),
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &ir(vec![after.clone()]), &BOTH, &options)
            .expect("ok")
            .expect("a change");
        assert_eq!(
            step_names(&migration),
            ["01_schema", "02_backfill_author", "03_contract"]
        );
        let hand = &migration.steps[1];
        assert_eq!(hand.kind, StepKind::Data);
        assert_eq!(hand.hand_model.as_deref(), Some("Author"));
        assert!(hand.data.is_none() && hand.renderings.is_empty());
        for dialect in BOTH {
            assert_eq!(
                step(&migration, "01_schema", dialect).up,
                "ALTER TABLE \"author\" ADD COLUMN \"slug\" varchar;\n"
            );
        }
        let pg = step(&migration, "03_contract", Dialect::Postgres);
        assert_eq!(pg.up, format!("-- ferro: destructive\n\n{DROP_NAME};\n"));
        assert_eq!(
            pg.down,
            format!("-- ferro: data-dependent\n\n{RESTORE_NAME}")
        );
        // Nothing else rebuilds the table on SQLite: the drop is native, and
        // its down the rebuild every dropped NOT NULL column's down is.
        let sqlite = step(&migration, "03_contract", Dialect::Sqlite);
        assert_eq!(
            sqlite.up,
            format!("-- ferro: destructive\n\n{DROP_NAME};\n")
        );
        let kept = keeping_name(&after);
        assert_eq!(
            sqlite.down,
            file(
                &rebuild::render("author", &kept, &after, &[]).expect("rebuild"),
                "-- ferro: foreign-keys-off\n-- ferro: data-dependent\n"
            )
        );
        // With nothing to drop, the hand step is last and there is no
        // contract.
        let added = with_columns(vec![optional("bio", "string")]);
        let migration = generate_with(Some(&parent), &ir(vec![added]), &BOTH, &options)
            .expect("ok")
            .expect("a change");
        assert_eq!(step_names(&migration), ["01_schema", "02_backfill_author"]);
        // A model the snapshot does not hold is refused, naming those it does.
        let unknown = GenerateOptions {
            data_step: Some("Writer".into()),
            ..GenerateOptions::default()
        };
        assert_eq!(
            generate_with(Some(&parent), &ir(vec![after]), &BOTH, &unknown)
                .expect_err("refused")
                .to_string(),
            "--data-step Writer: this migration's snapshot has no model 'Writer'; it has: \
             Author"
        );
    }

    #[test]
    fn f1_a_hand_data_step_beside_a_backfill_runs_before_the_contract() {
        let after = slug_for_name();
        let parent = snapshot_of(&ir(vec![author()]), None);
        let options = GenerateOptions {
            data_step: Some("Author".into()),
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &ir(vec![after]), &BOTH, &options)
            .expect("ok")
            .expect("a change");
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_author",
                "03_add_constraint",
                "04_backfill_author",
                "05_contract"
            ]
        );
        assert!(migration.steps[1].data.is_some());
        assert_eq!(migration.steps[3].hand_model.as_deref(), Some("Author"));
        // A hand SQL step goes right before the hand data step; with none, it
        // is last.
        let both = GenerateOptions {
            sql_step: Some("audit".into()),
            ..options.clone()
        };
        let migration = generate_with(Some(&parent), &ir(vec![slug_for_name()]), &BOTH, &both)
            .expect("ok")
            .expect("a change");
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_author",
                "03_add_constraint",
                "04_audit",
                "05_backfill_author",
                "06_contract"
            ]
        );
        assert_eq!(migration.steps[3].kind, StepKind::PortableSql);
        assert!(migration.steps[3].renderings.is_empty());
        let sql_only = GenerateOptions {
            sql_step: Some("audit".into()),
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &ir(vec![slug_for_name()]), &BOTH, &sql_only)
            .expect("ok")
            .expect("a change");
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_author",
                "03_add_constraint",
                "04_contract",
                "05_audit"
            ]
        );
    }

    fn carried(name: &str, kind: StepKind, body: &str) -> CarriedStep {
        CarriedStep {
            name: name.into(),
            body: body.into(),
            kind,
            down: (kind == StepKind::PortableSql).then(|| "SELECT 1;\n".to_string()),
        }
    }

    #[test]
    fn a_carried_step_wins_over_the_rescaffolded_step_of_its_name_and_kind() {
        let parent = snapshot_of(&ir(vec![author()]), None);
        let filled = "def up(ctx):\n    pass\n";
        let options = GenerateOptions {
            carry: vec![
                carried("backfill_author", StepKind::Data, filled),
                carried(
                    "fix_rows",
                    StepKind::PortableSql,
                    "-- ferro: expand\nSELECT 2;\n",
                ),
            ],
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &ir(vec![slug_for_name()]), &BOTH, &options)
            .expect("ok")
            .expect("a change");
        // With no data step left to place, the SQL step is last.
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_author",
                "03_add_constraint",
                "04_contract",
                "05_fix_rows"
            ]
        );
        let backfill = &migration.steps[1];
        let won = backfill.carried.as_ref().expect("carried");
        assert_eq!((won.carry, won.over_namesake), (0, true));
        // What the Python side reads: which carry entry, and whether it won.
        assert_eq!(
            serde_json::to_value(won).expect("serializes"),
            serde_json::json!({"carry": 0, "over_namesake": true})
        );
        assert!(backfill.data.is_none() && backfill.renderings.is_empty());
        assert_eq!(
            backfill.class.values().copied().collect::<Vec<_>>(),
            [StepClass::Expand, StepClass::Expand]
        );
        let sql = &migration.steps[4];
        assert_eq!(sql.kind, StepKind::PortableSql);
        let last = sql.carried.as_ref().expect("carried");
        assert_eq!((last.carry, last.over_namesake), (1, false));
    }

    #[test]
    fn a_carried_step_without_a_namesake_takes_the_place_of_a_persons_step() {
        let parent = snapshot_of(&ir(vec![author()]), None);
        let options = GenerateOptions {
            carry: vec![
                carried("fix_rows", StepKind::PortableSql, "SELECT 2;\n"),
                carried("backfill_custom", StepKind::Data, "# mine\n"),
            ],
            sql_step: Some("extra".into()),
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &ir(vec![slug_for_name()]), &BOTH, &options)
            .expect("ok")
            .expect("a change");
        // The data step before the contract (ADR-0025), the SQL steps right
        // before it, the carried ones ahead of the new one.
        assert_eq!(
            step_names(&migration),
            [
                "01_expand",
                "02_backfill_author",
                "03_add_constraint",
                "04_fix_rows",
                "05_extra",
                "06_backfill_custom",
                "07_contract"
            ]
        );
        assert!(migration.steps[1].data.is_some(), "rescaffolded");
        assert_eq!(
            migration.steps[3].carried.as_ref().map(|c| c.carry),
            Some(0)
        );
        assert!(migration.steps[4].carried.is_none(), "the new --sql-step");
        assert_eq!(
            migration.steps[5].carried.as_ref().map(|c| c.carry),
            Some(1)
        );
    }

    #[test]
    fn carried_steps_alone_make_a_migration_and_nothing_at_all_makes_none() {
        let parent = snapshot_of(&ir(vec![author()]), None);
        let same = ir(vec![author()]);
        assert_eq!(
            generate_with(Some(&parent), &same, &BOTH, &GenerateOptions::default()),
            Ok(None)
        );
        let options = GenerateOptions {
            carry: vec![carried("fix_rows", StepKind::PortableSql, "SELECT 2;\n")],
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &same, &BOTH, &options)
            .expect("ok")
            .expect("carried");
        assert_eq!(step_names(&migration), ["01_fix_rows"]);
        assert_eq!(migration.snapshot.parent_checksum, Some(parent.checksum));
        // Generated DDL is regenerated, never carried.
        let ddl = GenerateOptions {
            carry: vec![carried("schema", StepKind::Ddl, "SELECT 1;\n")],
            ..GenerateOptions::default()
        };
        assert_eq!(
            generate_with(Some(&parent), &same, &BOTH, &ddl)
                .expect_err("refused")
                .to_string(),
            "a carried step is a data step or a hand-written SQL step; schema is generated \
             DDL, which --replace regenerates"
        );
    }

    #[test]
    fn a_default_factory_and_a_keyless_model_reach_the_data_step() {
        let token = SchemaColumn {
            default_factory: Some("uuid.uuid4".into()),
            ..column("token", "uuid")
        };
        let migration = edit(
            vec![author()],
            vec![with_columns(vec![token])],
            &[Dialect::Postgres],
        );
        let data = data_of(&migration, "02_backfill_author");
        assert_eq!(
            data.columns[0].reason,
            backfill::Reason::DefaultFactory("uuid.uuid4".into())
        );
        assert_eq!(data.driver, backfill::Driver::Chunked);
        let keyless = model("Tag", vec![column("label", "string")]);
        let mut slugged = keyless.clone();
        slugged.columns.push(column("slug", "string"));
        let migration = edit(vec![keyless], vec![slugged], &[Dialect::Postgres]);
        assert_eq!(
            data_of(&migration, "02_backfill_tag").driver,
            backfill::Driver::Atomic
        );
    }

    #[test]
    fn a_primary_key_change_is_refused_with_the_recipe_in_each_of_its_shapes() {
        // B4: the key moved to another column, made composite, or its
        // column's type changed.
        let mut moved = author();
        moved.columns[0].primary_key = false;
        moved.columns[0].autoincrement = false;
        moved.columns[1].primary_key = true;
        let mut composite = author();
        composite.columns[0].autoincrement = false;
        composite.columns[1].primary_key = true;
        let mut retyped = author();
        retyped.columns[0] = SchemaColumn {
            primary_key: true,
            ..column("id", "uuid")
        };
        for after in [moved, composite, retyped] {
            for dialects in [&[Dialect::Postgres][..], &[Dialect::Sqlite][..], &BOTH[..]] {
                assert_eq!(
                    refusal(vec![author()], vec![after.clone()], dialects),
                    "changing the primary key of \"author\" is not generated: write it as a \
                     new table (ferro migrate new --data-step …), a backfill of parent and \
                     children, and a drop; see the Migrations docs § Changing a primary key",
                    "{after:?} {dialects:?}"
                );
            }
        }
    }

    /// `author` with its `status` column declaring `labels`, renamed from
    /// the `(new, old)` pairs of `hints`, under `type_name`.
    fn relabelled(type_name: &str, labels: &[&str], hints: &[(&str, &str)]) -> SchemaModel {
        let mut model = author();
        model.columns[2] = SchemaColumn {
            enum_type_name: Some(type_name.into()),
            enum_renamed_labels: (!hints.is_empty()).then(|| {
                ferro_schema_ir::SchemaRenamedLabels {
                    enum_class: "Status".into(),
                    labels: hints
                        .iter()
                        .map(|(new, old)| (new.to_string(), old.to_string()))
                        .collect(),
                }
            }),
            ..status(labels)
        };
        model
    }

    #[test]
    fn a_label_added_on_a_sqlite_only_project_is_a_not_applicable_labels_step() {
        // SQLite keeps the label as text and has nothing to run, but the
        // models changed: the migration stores the target snapshot, so
        // `check` and the next `new` see the change recorded.
        let added = relabelled("status", &["draft", "live", "gone"], &[]);
        let migration = edit(vec![author()], vec![added.clone()], &[Dialect::Sqlite]);
        assert_eq!(step_names(&migration), ["01_labels"]);
        let sqlite = step(&migration, "01_labels", Dialect::Sqlite);
        assert_eq!(sqlite.up, NOT_APPLICABLE);
        assert_eq!(sqlite.down, NOT_APPLICABLE);
        assert_eq!(migration.snapshot.ir, ir(vec![added.clone()]));
        // Generated again from that snapshot, nothing is left to record.
        let parent = snapshot_of(&ir(vec![added.clone()]), None);
        assert_eq!(
            generate(Some(&parent), &ir(vec![added]), &[Dialect::Sqlite]).expect("ok"),
            None
        );
    }

    #[test]
    fn an_added_label_is_its_own_first_step_with_nothing_to_reverse() {
        let added = relabelled("status", &["draft", "live", "gone"], &[]);
        let migration = edit(vec![author()], vec![added.clone()], &BOTH);
        assert_eq!(step_names(&migration), ["01_labels"]);
        assert_eq!(
            migration.summary.changes,
            [change(
                ChangeVerb::New,
                ChangeKind::EnumLabels,
                &["status.gone"]
            )]
        );
        assert_eq!(migration.summary.text, "new enum labels: status.gone");
        let pg = step(&migration, "01_labels", Dialect::Postgres);
        // The pass's statement, through the one renderer (I-1 item 11).
        let up = pass(&ir(vec![author()]), &ir(vec![added]), Dialect::Postgres);
        assert_eq!(up, ["ALTER TYPE \"status\" ADD VALUE IF NOT EXISTS 'gone'"]);
        assert_eq!(pg.up, file(&up, ""));
        assert_eq!(pg.headers, Headers::default());
        assert_eq!(
            pg.down,
            "-- ferro: nothing-to-reverse Postgres cannot drop an enum label; 'gone' stays\n"
        );
        assert_eq!(
            pg.down_headers.nothing_to_reverse.as_deref(),
            Some("Postgres cannot drop an enum label; 'gone' stays")
        );
        let sqlite = step(&migration, "01_labels", Dialect::Sqlite);
        assert_eq!(sqlite.up, NOT_APPLICABLE);
        assert_eq!(sqlite.down, NOT_APPLICABLE);
    }

    #[test]
    fn a_label_longer_than_every_other_is_the_labels_step_alone() {
        // SQLite created the column `varchar(5)`, its longest label, and
        // does not enforce that length: a longer label changes no schema
        // there (ADR-0034), so nothing follows the labels step.
        let added = relabelled("status", &["draft", "live", "archived"], &[]);
        let migration = edit(vec![author()], vec![added], &BOTH);
        assert_eq!(step_names(&migration), ["01_labels"]);
        assert_eq!(
            step(&migration, "01_labels", Dialect::Postgres).up,
            "ALTER TYPE \"status\" ADD VALUE IF NOT EXISTS 'archived';\n"
        );
        let sqlite = step(&migration, "01_labels", Dialect::Sqlite);
        assert_eq!(sqlite.up, NOT_APPLICABLE);
        assert_eq!(sqlite.down, NOT_APPLICABLE);
    }

    #[test]
    fn an_added_label_and_a_new_column_of_its_type_are_labels_then_schema() {
        let mut after = relabelled("status", &["draft", "live", "gone", "past"], &[]);
        after.columns.push(SchemaColumn {
            nullable: true,
            name: "previous".into(),
            ..after.columns[2].clone()
        });
        let migration = edit(vec![author()], vec![after.clone()], &BOTH);
        assert_eq!(step_names(&migration), ["01_labels", "02_schema"]);
        let labels = step(&migration, "01_labels", Dialect::Postgres);
        assert_eq!(
            labels.up,
            "ALTER TYPE \"status\" ADD VALUE IF NOT EXISTS 'gone';\n\n\
             ALTER TYPE \"status\" ADD VALUE IF NOT EXISTS 'past';\n"
        );
        assert!(
            labels.down.ends_with("'gone' and 'past' stay\n"),
            "{}",
            labels.down
        );
        // The column's statements are the pass's, after its label additions.
        let schema = step(&migration, "02_schema", Dialect::Postgres);
        let pass_up = pass(&ir(vec![author()]), &ir(vec![after]), Dialect::Postgres);
        assert_eq!(schema.up, file(&pass_up[2..], ""));
        assert!(
            schema
                .up
                .ends_with("ALTER TABLE \"author\" ADD COLUMN \"previous\" status;\n"),
            "{}",
            schema.up
        );
        assert_eq!(
            schema.down,
            "ALTER TABLE \"author\" DROP COLUMN \"previous\";\n"
        );
        assert!(
            step(&migration, "02_schema", Dialect::Sqlite)
                .up
                .contains("ADD COLUMN \"previous\"")
        );
    }

    #[test]
    fn a_renamed_label_is_rename_value_on_postgres_and_an_update_on_sqlite_both_ways() {
        let after = relabelled("status", &["draft", "open"], &[("open", "live")]);
        let migration = edit(vec![author()], vec![after.clone()], &BOTH);
        assert_eq!(step_names(&migration), ["01_schema"]);
        assert_eq!(
            migration.summary.changes,
            [change(
                ChangeVerb::Renamed,
                ChangeKind::EnumLabels,
                &["status.live → open"]
            )]
        );
        assert_eq!(
            migration.summary.text,
            "renamed enum labels: status.live → open"
        );
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        assert_eq!(
            pg.up,
            "ALTER TYPE \"status\" RENAME VALUE 'live' TO 'open';\n"
        );
        assert_eq!(
            pg.down,
            "ALTER TYPE \"status\" RENAME VALUE 'open' TO 'live';\n"
        );
        let sqlite = step(&migration, "01_schema", Dialect::Sqlite);
        assert_eq!(
            sqlite.up,
            "-- ferro: data-dependent\n\n\
             UPDATE \"author\" SET \"status\" = 'open' WHERE \"status\" = 'live';\n"
        );
        assert_eq!(
            sqlite.down,
            "-- ferro: data-dependent\n\n\
             UPDATE \"author\" SET \"status\" = 'live' WHERE \"status\" = 'open';\n"
        );
        // After its migration the hint is inert: no schema change.
        let parent = snapshot_of(&ir(vec![after.clone()]), None);
        assert_eq!(generate(Some(&parent), &ir(vec![after]), &BOTH), Ok(None));

        // A longer spelling is the same `UPDATE`: SQLite does not enforce
        // the column's declared length, so no table is rebuilt for it
        // (ADR-0034).
        let longer = relabelled("status", &["draft", "published"], &[("published", "live")]);
        let migration = edit(vec![author()], vec![longer], &[Dialect::Sqlite]);
        let sqlite = step(&migration, "01_schema", Dialect::Sqlite);
        assert_eq!(
            sqlite.up,
            "-- ferro: data-dependent\n\n\
             UPDATE \"author\" SET \"status\" = 'published' WHERE \"status\" = 'live';\n"
        );
        assert_eq!(
            sqlite.down,
            "-- ferro: data-dependent\n\n\
             UPDATE \"author\" SET \"status\" = 'live' WHERE \"status\" = 'published';\n"
        );
    }

    /// `relabelled`, its `status` stored as text, with a `db_check` when
    /// `checked`.
    fn text_stored(labels: &[&str], hints: &[(&str, &str)], checked: bool) -> SchemaModel {
        let mut model = relabelled("status", labels, hints);
        model.columns[2].db_type = Some("text".into());
        model.columns[2].db_type_explicit = Some(true);
        if checked {
            model.checks.push(ferro_schema_ir::SchemaCheck {
                name: "ck_author_status".into(),
                column: "status".into(),
                values: labels.iter().map(|l| format!("'{l}'")).collect(),
            });
        }
        model
    }

    #[test]
    fn a_renamed_label_on_a_text_stored_enum_updates_its_rows_on_both_dialects() {
        let update = |from: &str, to: &str| {
            format!("UPDATE \"author\" SET \"status\" = '{to}' WHERE \"status\" = '{from}'")
        };
        let before = text_stored(&["draft", "live"], &[], false);
        let after = text_stored(&["draft", "open"], &[("open", "live")], false);
        let migration = edit(vec![before], vec![after.clone()], &BOTH);
        assert_eq!(step_names(&migration), ["01_schema"]);
        for dialect in BOTH {
            let r = step(&migration, "01_schema", dialect);
            assert_eq!(
                r.up,
                format!("-- ferro: data-dependent\n\n{};\n", update("live", "open")),
                "{dialect:?}"
            );
            assert_eq!(
                r.down,
                format!("-- ferro: data-dependent\n\n{};\n", update("open", "live")),
                "{dialect:?}"
            );
        }
        let parent = snapshot_of(&ir(vec![after.clone()]), None);
        assert_eq!(generate(Some(&parent), &ir(vec![after]), &BOTH), Ok(None));
    }

    #[test]
    fn a_checked_text_stored_enum_relabels_between_its_check_s_drop_and_add() {
        let before = text_stored(&["draft", "live"], &[], true);
        let after = text_stored(&["draft", "open"], &[("open", "live")], true);
        let migration = edit(vec![before], vec![after.clone()], &BOTH);
        assert_eq!(step_names(&migration), ["01_schema"]);
        // Postgres: the old check allows only the old label, so it goes
        // first, and the new one is added (validated) over the new labels.
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        assert_eq!(
            pg.up,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" DROP CONSTRAINT \"ck_author_status\";\n\n\
             UPDATE \"author\" SET \"status\" = 'open' WHERE \"status\" = 'live';\n\n\
             ALTER TABLE \"author\" ADD CONSTRAINT \"ck_author_status\" \
             CHECK (\"status\" IN ('draft', 'open'));\n"
        );
        assert_eq!(
            pg.down,
            "-- ferro: data-dependent\n\n\
             ALTER TABLE \"author\" DROP CONSTRAINT \"ck_author_status\";\n\n\
             UPDATE \"author\" SET \"status\" = 'live' WHERE \"status\" = 'open';\n\n\
             ALTER TABLE \"author\" ADD CONSTRAINT \"ck_author_status\" \
             CHECK (\"status\" IN ('draft', 'live'));\n"
        );
        // SQLite: the check lives in CREATE TABLE, so the table is rebuilt
        // and its rows relabelled as they are copied under the new check.
        let sqlite = step(&migration, "01_schema", Dialect::Sqlite);
        assert!(!sqlite.up.contains("UPDATE"), "{}", sqlite.up);
        assert!(
            sqlite
                .up
                .contains("CASE \"status\" WHEN 'live' THEN 'open' ELSE \"status\" END"),
            "{}",
            sqlite.up
        );
        assert!(
            sqlite
                .down
                .contains("CASE \"status\" WHEN 'open' THEN 'live' ELSE \"status\" END"),
            "{}",
            sqlite.down
        );
        let parent = snapshot_of(&ir(vec![after.clone()]), None);
        assert_eq!(generate(Some(&parent), &ir(vec![after]), &BOTH), Ok(None));
    }

    #[test]
    fn a_label_renamed_from_one_still_declared_is_refused_naming_it() {
        let still = relabelled(
            "status",
            &["draft", "live", "published"],
            &[("published", "live")],
        );
        assert_eq!(
            refusal(vec![author()], vec![still], &BOTH),
            "rename hint refused: enum Status (type \"status\") declares \
             __ferro_renamed_labels__ {\"published\": \"live\"}, but Status still declares the \
             label \"live\": a label cannot be renamed from one the enum keeps; delete the hint \
             or the old member"
        );
    }

    #[test]
    fn a_type_every_column_of_which_moved_is_renamed_on_postgres_and_nothing_on_sqlite() {
        let after = relabelled("authorstatus", &["draft", "live"], &[]);
        let migration = edit(vec![author()], vec![after], &BOTH);
        assert_eq!(step_names(&migration), ["01_schema"]);
        assert_eq!(
            migration.summary.changes,
            [change(
                ChangeVerb::Renamed,
                ChangeKind::EnumTypes,
                &["status → authorstatus"]
            )]
        );
        assert_eq!(
            migration.summary.text,
            "renamed enum types: status → authorstatus"
        );
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        assert_eq!(pg.up, "ALTER TYPE \"status\" RENAME TO \"authorstatus\";\n");
        assert_eq!(
            pg.down,
            "ALTER TYPE \"authorstatus\" RENAME TO \"status\";\n"
        );
        let sqlite = step(&migration, "01_schema", Dialect::Sqlite);
        assert_eq!(sqlite.up, NOT_APPLICABLE);
        assert_eq!(sqlite.down, NOT_APPLICABLE);
    }

    #[test]
    fn a_new_table_reusing_a_type_neither_creates_nor_drops_it() {
        let editor = model("Editor", vec![pk(), status(&["draft", "live"])]);
        let migration = edit(vec![author()], vec![author(), editor], &[Dialect::Postgres]);
        let pg = rendering(&migration, StepDialect::Postgres);
        assert!(
            pg.up.starts_with("CREATE TABLE IF NOT EXISTS \"editor\""),
            "{}",
            pg.up
        );
        assert!(!pg.up.contains("TYPE"), "{}", pg.up);
        assert_eq!(pg.down, "DROP TABLE \"editor\";\n");
        // A new type is created first and dropped last (B1).
        let mut fresh = author();
        fresh.columns[2].enum_type_name = Some("authorstatus".into());
        let created = generate(None, &ir(vec![fresh]), &[Dialect::Postgres])
            .expect("ok")
            .expect("a change");
        let pg = rendering(&created, StepDialect::Postgres);
        assert!(pg.up.starts_with("DO $$ BEGIN IF NOT EXISTS"), "{}", pg.up);
        assert!(pg.up.contains("CREATE TYPE \"authorstatus\""), "{}", pg.up);
        assert!(
            pg.down.ends_with("DROP TYPE \"authorstatus\";\n"),
            "{}",
            pg.down
        );
    }

    /// `author` (and, when `editor`, an `editor` sharing its `status` type)
    /// with `status` declaring `labels`.
    fn with_status(labels: &[&str], editor: bool) -> Vec<SchemaModel> {
        let mut models = vec![relabelled("status", labels, &[])];
        if editor {
            models.push(model("Editor", vec![pk(), status(labels)]));
        }
        models
    }

    const SWAP: [&str; 5] = [
        "CREATE TYPE \"status_new\" AS ENUM ('draft', 'live')",
        "ALTER TABLE \"author\" ALTER COLUMN \"status\" DROP DEFAULT",
        "ALTER TABLE \"author\" ALTER COLUMN \"status\" TYPE \"status_new\" USING \
         \"status\"::text::\"status_new\"",
        "DROP TYPE \"status\"",
        "ALTER TYPE \"status_new\" RENAME TO \"status\"",
    ];

    #[test]
    fn d2_a_removed_label_is_a_backfill_then_the_swap_type_contract() {
        let before = with_status(&["draft", "gone", "live"], false);
        let after = with_status(&["draft", "live"], false);
        let migration = edit(before, after, &BOTH);
        assert_eq!(
            step_names(&migration),
            ["01_backfill_author", "02_contract"]
        );
        assert_eq!(
            migration.summary.changes,
            [change(
                ChangeVerb::Removed,
                ChangeKind::EnumLabels,
                &["status.gone"]
            )]
        );
        assert_eq!(migration.summary.text, "removed enum labels: status.gone");
        let data = data_of(&migration, "01_backfill_author");
        assert_eq!(
            data.columns,
            [backfill::DemandedColumn {
                name: "status".into(),
                reason: backfill::Reason::LabelRemoved {
                    type_name: "status".into(),
                    label: "gone".into(),
                },
            }]
        );
        assert_eq!(data.driver, backfill::Driver::Chunked);
        assert_eq!(data.reverse, "the contract's down restores the label");
        assert_eq!(
            serde_json::to_value(&data.columns[0].reason).expect("json"),
            serde_json::json!({
                "kind": "label_removed", "type_name": "status", "label": "gone"
            })
        );
        let pg = step(&migration, "02_contract", Dialect::Postgres);
        let expected: String = SWAP.iter().map(|s| format!("\n{s};\n")).collect();
        assert_eq!(pg.up, format!("-- ferro: data-dependent\n{expected}"));
        assert_eq!(
            pg.down,
            // Back where the parent declares it, never appended (ADR-0033).
            "ALTER TYPE \"status\" ADD VALUE IF NOT EXISTS 'gone' AFTER 'draft';\n"
        );
        // A first label goes back before the first one left, and the next
        // removed one after it.
        let firsts = edit(
            with_status(&["draft", "gone", "live"], false),
            with_status(&["live"], false),
            &BOTH,
        );
        assert_eq!(
            step(&firsts, "02_contract", Dialect::Postgres).down,
            "ALTER TYPE \"status\" ADD VALUE IF NOT EXISTS 'draft' BEFORE 'live';\n\n\
             ALTER TYPE \"status\" ADD VALUE IF NOT EXISTS 'gone' AFTER 'draft';\n"
        );
        // SQLite stores the label as text in the rows: nothing beyond the
        // backfill, the longest label included, since the column's declared
        // length is not schema there (ADR-0034).
        for labels in [["draft", "gone", "live"], ["draft", "canceled", "live"]] {
            let migration = edit(
                with_status(&labels, false),
                with_status(&["draft", "live"], false),
                &BOTH,
            );
            assert_eq!(
                step_names(&migration),
                ["01_backfill_author", "02_contract"]
            );
            let sqlite = step(&migration, "02_contract", Dialect::Sqlite);
            assert_eq!(sqlite.up, NOT_APPLICABLE);
            assert_eq!(sqlite.down, NOT_APPLICABLE);
        }
    }

    #[test]
    fn d2_a_type_two_tables_share_is_one_swap_and_one_backfill_per_model() {
        let before = with_status(&["draft", "canceled", "live"], true);
        let after = with_status(&["draft", "live"], true);
        let migration = edit(before, after, &[Dialect::Postgres]);
        assert_eq!(
            step_names(&migration),
            ["01_backfill_author", "02_backfill_editor", "03_contract"]
        );
        let up = statements_of(&step(&migration, "03_contract", Dialect::Postgres).up);
        assert_eq!(
            up,
            [
                SWAP[0],
                SWAP[1],
                SWAP[2],
                "ALTER TABLE \"editor\" ALTER COLUMN \"status\" DROP DEFAULT",
                "ALTER TABLE \"editor\" ALTER COLUMN \"status\" TYPE \"status_new\" USING \
                 \"status\"::text::\"status_new\"",
                SWAP[3],
                SWAP[4],
            ]
        );
    }

    #[test]
    fn d2_a_model_default_is_no_server_default_and_the_swap_sets_none() {
        // `status: Status = Status.draft` is a Python-side default: ferro
        // persists no server DEFAULT (ADR-0027), so the swap drops whatever
        // the column holds and sets nothing after the cast.
        let defaulted = |labels: &[&str]| {
            let mut model = relabelled("status", labels, &[]);
            model.columns[2].default = Some(serde_json::json!("draft"));
            vec![model]
        };
        let migration = edit(
            defaulted(&["draft", "canceled", "live"]),
            defaulted(&["draft", "live"]),
            &[Dialect::Postgres],
        );
        let up = statements_of(&step(&migration, "02_contract", Dialect::Postgres).up);
        assert_eq!(up, SWAP);
    }

    #[test]
    fn d2_no_backfill_writes_the_guard_and_a_label_added_beside_it_is_its_labels_step() {
        let before = with_status(&["draft", "canceled", "live"], false);
        let after = with_status(&["draft", "live", "archived"], false);
        let parent = snapshot_of(&ir(before), None);
        let options = GenerateOptions {
            no_backfill: vec!["author.status".into()],
            ..GenerateOptions::default()
        };
        let migration = generate_with(Some(&parent), &ir(after), &BOTH, &options)
            .expect("ok")
            .expect("a change");
        assert_eq!(
            step_names(&migration),
            ["01_labels", "02_guard_author", "03_contract"]
        );
        assert!(data_of(&migration, "02_guard_author").guard);
        let up = statements_of(&step(&migration, "03_contract", Dialect::Postgres).up);
        assert_eq!(
            up[0],
            "CREATE TYPE \"status_new\" AS ENUM ('draft', 'live', 'archived')"
        );
    }

    #[test]
    fn d2_a_text_enums_check_is_rebuilt_to_the_labels_left() {
        let checked = |labels: &[&str]| {
            let mut model = relabelled("status", labels, &[]);
            model.columns[2].db_type = Some("text".into());
            model.columns[2].db_type_explicit = Some(true);
            model.checks.push(ferro_schema_ir::SchemaCheck {
                name: "ck_author_status".into(),
                column: "status".into(),
                values: labels.iter().map(|l| format!("'{l}'")).collect(),
            });
            vec![model]
        };
        let migration = edit(
            checked(&["draft", "canceled", "live"]),
            checked(&["draft", "live"]),
            &BOTH,
        );
        assert_eq!(
            step_names(&migration),
            ["01_backfill_author", "02_contract"]
        );
        let pg = step(&migration, "02_contract", Dialect::Postgres);
        assert_eq!(
            statements_of(&pg.up),
            [
                "ALTER TABLE \"author\" DROP CONSTRAINT \"ck_author_status\"",
                "ALTER TABLE \"author\" ADD CONSTRAINT \"ck_author_status\" CHECK (\"status\" \
                 IN ('draft', 'live'))",
            ]
        );
        assert!(!pg.up.contains("TYPE"), "{}", pg.up);
        assert!(
            pg.down.contains("IN ('draft', 'canceled', 'live')"),
            "{}",
            pg.down
        );
        // SQLite rebuilds the table into the new check.
        let sqlite = step(&migration, "02_contract", Dialect::Sqlite);
        assert!(sqlite.up.contains("\"_ferro_new_author\""), "{}", sqlite.up);
    }

    #[test]
    fn d2_a_label_added_beside_a_removed_one_widens_the_check_in_the_expand_first() {
        // One plan: the check's one rebuild rides the removal into the
        // contract, and the expand widens it first so the backfill can write
        // the added label.
        let migration = edit(
            vec![text_stored(&["draft", "canceled", "live"], &[], true)],
            vec![text_stored(&["draft", "live", "cancelled"], &[], true)],
            &[Dialect::Postgres],
        );
        assert_eq!(
            step_names(&migration),
            [
                "01_labels",
                "02_expand",
                "03_backfill_author",
                "04_contract"
            ]
        );
        let expand = step(&migration, "02_expand", Dialect::Postgres);
        assert!(
            expand
                .up
                .contains("IN ('draft', 'canceled', 'live', 'cancelled')"),
            "{}",
            expand.up
        );
        assert!(
            expand.down.contains("IN ('draft', 'canceled', 'live'))"),
            "{}",
            expand.down
        );
        let contract = step(&migration, "04_contract", Dialect::Postgres);
        assert!(
            contract.up.contains("IN ('draft', 'live', 'cancelled'))"),
            "{}",
            contract.up
        );
        assert!(
            contract
                .down
                .contains("IN ('draft', 'canceled', 'live', 'cancelled'))"),
            "{}",
            contract.down
        );
    }

    #[test]
    fn a_native_enum_column_made_plain_text_is_refused_with_the_recipe() {
        // The one forward plan names the move; no reverse plan is needed to
        // find it.
        let mut text = author();
        text.columns[2].enum_type_name = None;
        text.columns[2].enum_values = None;
        assert_eq!(
            refusal(vec![author()], vec![text], &BOTH),
            "\"author\".\"status\" moves to or from a native enum type, which no statement \
             converts in place: add a column of the new type, copy the values across in a \
             data step (ferro migrate new --data-step …), then drop the old column"
        );
    }

    #[test]
    fn a_partial_type_move_is_refused_with_the_recipe() {
        // One of two columns of the type moving to a new type is a type
        // change no statement converts in place, never a rename.
        let mut before = author();
        before.columns.push(SchemaColumn {
            name: "previous".into(),
            ..before.columns[2].clone()
        });
        let mut after = before.clone();
        after.columns[3].enum_type_name = Some("authorstatus".into());
        assert_eq!(
            refusal(vec![before], vec![after], &[Dialect::Postgres]),
            "\"author\".\"previous\" moves to or from a native enum type, which no statement \
             converts in place: add a column of the new type, copy the values across in a \
             data step (ferro migrate new --data-step …), then drop the old column"
        );
    }

    /// A step file's statements, headers and blank lines left out.
    fn statements_of(text: &str) -> Vec<String> {
        text.split(";\n")
            .map(|chunk| {
                chunk
                    .lines()
                    .filter(|line| !line.trim().is_empty() && !line.starts_with("-- ferro:"))
                    .collect::<Vec<_>>()
                    .join("\n")
            })
            .filter(|statement| !statement.is_empty())
            .collect()
    }

    #[test]
    fn row_security_on_a_new_table_renders_on_postgres_and_warns_on_sqlite() {
        let guarded = SchemaModel {
            row_security: Some(SchemaRowSecurity {
                force: true,
                policies: vec![SchemaRowPolicy {
                    name: "rls_ledger_owner_id".into(),
                    command: RowPolicyCommand::All,
                    restrictive: false,
                    expr: RowPolicyExpr::Setting {
                        column: "owner_id".into(),
                        setting: "app.owner_id".into(),
                    },
                }],
            }),
            ..model("Ledger", vec![pk(), column("owner_id", "integer")])
        };
        let migration = generate(None, &ir(vec![guarded.clone()]), &BOTH)
            .expect("ok")
            .expect("a change");
        let pg = rendering(&migration, StepDialect::Postgres);
        assert_eq!(pg.up, file(&create_pass(&guarded, Dialect::Postgres), ""));
        assert!(pg.up.contains("ENABLE ROW LEVEL SECURITY"), "{}", pg.up);
        assert!(pg.up.contains("FORCE ROW LEVEL SECURITY"), "{}", pg.up);
        assert!(
            pg.up.contains("CREATE POLICY \"rls_ledger_owner_id\""),
            "{}",
            pg.up
        );
        let sqlite = rendering(&migration, StepDialect::Sqlite);
        assert!(
            !sqlite.headers.not_applicable,
            "SQLite still creates the table"
        );
        assert!(!sqlite.up.contains("POLICY"), "{}", sqlite.up);
        assert_eq!(migration.warnings.len(), 1, "{:?}", migration.warnings);

        // A later migration over the same table is no schema change on either
        // dialect: the SQLite row-security warning is standing, not a change.
        let parent = snapshot_of(&ir(vec![guarded.clone()]), None);
        assert_eq!(generate(Some(&parent), &ir(vec![guarded]), &BOTH), Ok(None));
    }

    /// A tenant policy on `order`, reading `setting`.
    pub(super) fn tenant_policy(setting: &str) -> SchemaRowPolicy {
        SchemaRowPolicy {
            name: "rls_order_tenant_id".into(),
            command: RowPolicyCommand::All,
            restrictive: false,
            expr: RowPolicyExpr::Setting {
                column: "tenant_id".into(),
                setting: setting.into(),
            },
        }
    }

    /// `order` with `policies` under a row-security declaration, or none.
    pub(super) fn order(declared: Option<(bool, Vec<SchemaRowPolicy>)>) -> SchemaModel {
        SchemaModel {
            row_security: declared.map(|(force, policies)| SchemaRowSecurity { force, policies }),
            ..model(
                "Order",
                vec![pk(), column("tenant_id", "uuid"), column("owner", "string")],
            )
        }
    }

    fn owner_policy() -> SchemaRowPolicy {
        SchemaRowPolicy {
            name: "rls_order_owner".into(),
            command: RowPolicyCommand::Select,
            restrictive: true,
            expr: RowPolicyExpr::Setting {
                column: "owner".into(),
                setting: "app.owner".into(),
            },
        }
    }

    fn enable() -> String {
        ferro_ddl_lowering::render_enable_row_security("order")
    }
    fn force() -> String {
        ferro_ddl_lowering::render_force_row_security("order")
    }
    fn no_force() -> String {
        ferro_ddl_lowering::render_no_force_row_security("order")
    }
    fn disable() -> String {
        ferro_ddl_lowering::render_disable_row_security("order")
    }
    fn create_policy(model: &SchemaModel, policy: &SchemaRowPolicy) -> String {
        ferro_ddl_lowering::render_create_row_policy(model, policy).expect("policy")
    }
    fn drop_policy(name: &str) -> String {
        ferro_ddl_lowering::render_drop_row_policy("order", name)
    }

    /// The one schema step of `before → after` on both dialects: the Postgres
    /// up and down equal `up` and `down`, the up is the pass's own statements
    /// for the same change, and SQLite has nothing to do either way.
    fn assert_row_security_step(
        before: SchemaModel,
        after: SchemaModel,
        up: &[String],
        down: &[String],
    ) {
        let migration = edit(vec![before.clone()], vec![after.clone()], &BOTH);
        assert_eq!(step_names(&migration), ["01_schema"]);
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        assert_eq!(pg.up, file(up, ""));
        assert_eq!(pg.down, file(down, ""));
        assert_eq!(pg.headers, Headers::default());
        assert_eq!(pg.down_headers, Headers::default());
        let sqlite = step(&migration, "01_schema", Dialect::Sqlite);
        assert_eq!(sqlite.up, NOT_APPLICABLE);
        assert_eq!(sqlite.down, NOT_APPLICABLE);
        let (from, to) = (ir(vec![before.clone()]), ir(vec![after.clone()]));
        // Applied, the target is no schema change; nor is the parent after
        // its down.
        let parent = snapshot_of(&to, None);
        assert_eq!(generate(Some(&parent), &to, &BOTH), Ok(None));
        // A SQLite-only project has no step to write at all.
        assert_eq!(
            generate(Some(&snapshot_of(&from, None)), &to, &[Dialect::Sqlite]),
            Ok(None)
        );
    }

    #[test]
    fn e1_row_security_added_to_a_table_enables_forces_creates_and_its_down_tears_it_down() {
        let after = order(Some((true, vec![tenant_policy("app.tenant")])));
        let up = [
            enable(),
            force(),
            create_policy(&after, &tenant_policy("app.tenant")),
        ];
        assert!(up[2].contains(
            "USING (\"tenant_id\" = NULLIF(current_setting('app.tenant', true), '')::uuid)"
        ));
        assert_row_security_step(
            order(None),
            after,
            &up,
            &[drop_policy("rls_order_tenant_id"), no_force(), disable()],
        );
        // Without FORCE there is no FORCE to clear.
        let unforced = order(Some((false, vec![tenant_policy("app.tenant")])));
        assert_row_security_step(
            order(None),
            unforced.clone(),
            &[
                enable(),
                create_policy(&unforced, &tenant_policy("app.tenant")),
            ],
            &[drop_policy("rls_order_tenant_id"), disable()],
        );
    }

    #[test]
    fn e2_a_changed_policy_body_is_dropped_and_recreated_and_its_down_restores_the_old_body() {
        let before = order(Some((true, vec![tenant_policy("app.tenant")])));
        let after = order(Some((true, vec![tenant_policy("app.tenant_id")])));
        assert_row_security_step(
            before.clone(),
            after.clone(),
            &[
                drop_policy("rls_order_tenant_id"),
                create_policy(&after, &tenant_policy("app.tenant_id")),
            ],
            &[
                drop_policy("rls_order_tenant_id"),
                create_policy(&before, &tenant_policy("app.tenant")),
            ],
        );
    }

    #[test]
    fn e3_row_security_removed_is_dropped_and_torn_down_and_its_down_recreates_it() {
        let before = order(Some((true, vec![tenant_policy("app.tenant")])));
        assert_row_security_step(
            before.clone(),
            order(None),
            &[drop_policy("rls_order_tenant_id"), no_force(), disable()],
            &[
                enable(),
                force(),
                create_policy(&before, &tenant_policy("app.tenant")),
            ],
        );
    }

    #[test]
    fn a_second_policy_on_a_table_with_row_security_is_its_create_policy_alone() {
        let before = order(Some((true, vec![tenant_policy("app.tenant")])));
        let after = order(Some((
            true,
            vec![tenant_policy("app.tenant"), owner_policy()],
        )));
        assert_row_security_step(
            before,
            after.clone(),
            &[create_policy(&after, &owner_policy())],
            &[drop_policy("rls_order_owner")],
        );
    }

    #[test]
    fn a_declaration_with_no_policy_is_still_torn_down_by_the_migration_that_introduced_it() {
        // No ferro-named policy witnesses the flags, which the pass would
        // leave alone on a live table; between two snapshots the planner reads
        // the parent snapshot as the proof ferro set them (ADR-0033).
        let bare = order(Some((true, Vec::new())));
        assert_row_security_step(
            order(None),
            bare.clone(),
            &[enable(), force()],
            &[no_force(), disable()],
        );
        assert_row_security_step(
            bare,
            order(None),
            &[no_force(), disable()],
            &[enable(), force()],
        );
    }

    #[test]
    fn an_edited_raw_policy_body_is_rebuilt_and_its_down_restores_the_parents() {
        // Unverifiable is a live-only category (ADR-0019): between two
        // snapshots both bodies are the author's declared text, so an edit is
        // a rebuild like a shorthand body's.
        let raw = |body: &str| SchemaRowPolicy {
            name: "rls_order_raw".into(),
            command: RowPolicyCommand::Select,
            restrictive: false,
            expr: RowPolicyExpr::Raw {
                using: Some(body.into()),
                with_check: None,
            },
        };
        let before = order(Some((true, vec![raw("owner = 'a'")])));
        let after = order(Some((true, vec![raw("owner = 'b'")])));
        assert_row_security_step(
            before.clone(),
            after.clone(),
            &[
                drop_policy("rls_order_raw"),
                create_policy(&after, &raw("owner = 'b'")),
            ],
            &[
                drop_policy("rls_order_raw"),
                create_policy(&before, &raw("owner = 'a'")),
            ],
        );
        let migration = edit(vec![before], vec![after], &BOTH);
        assert!(migration.warnings.is_empty(), "{:?}", migration.warnings);
    }

    #[test]
    fn row_security_lands_after_the_tables_column_and_check_changes() {
        // A new column and a check over it: the check is staged `NOT VALID`
        // in the schema step after the column, row security after both, and
        // the validation is its own later step.
        let mut checked = order(None);
        checked.columns.push(optional("note", "string"));
        checked.checks.push(ferro_schema_ir::SchemaCheck {
            name: "ck_order_note".into(),
            column: "note".into(),
            values: vec!["'a'".into(), "'b'".into()],
        });
        let after = SchemaModel {
            row_security: order(Some((true, vec![tenant_policy("app.tenant")]))).row_security,
            ..checked
        };
        let migration = edit(vec![order(None)], vec![after.clone()], &[Dialect::Postgres]);
        assert_eq!(step_names(&migration), ["01_schema", "02_validate"]);
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        let at = |needle: &str| {
            pg.up
                .find(needle)
                .unwrap_or_else(|| panic!("{needle}: {}", pg.up))
        };
        assert!(at("ADD COLUMN \"note\"") < at("ADD CONSTRAINT \"ck_order_note\""));
        assert!(at("ADD CONSTRAINT \"ck_order_note\"") < at("ENABLE ROW LEVEL SECURITY"));
        let down_at = |needle: &str| {
            pg.down
                .find(needle)
                .unwrap_or_else(|| panic!("{needle}: {}", pg.down))
        };
        // The down drops the policy ahead of the column and turns the flags
        // off after it (#995).
        assert!(down_at("DROP POLICY") < down_at("DROP COLUMN \"note\""));
        assert!(down_at("DROP COLUMN \"note\"") < down_at("NO FORCE ROW LEVEL SECURITY"));
    }

    #[test]
    fn row_security_lands_after_the_tables_column_changes_and_its_down_drops_the_policy_first() {
        let mut after = order(Some((true, vec![tenant_policy("app.tenant")])));
        after.columns.push(optional("note", "string"));
        let migration = edit(vec![order(None)], vec![after.clone()], &[Dialect::Postgres]);
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        assert_eq!(
            pg.up,
            file(
                &[
                    "ALTER TABLE \"order\" ADD COLUMN \"note\" varchar".to_string(),
                    enable(),
                    force(),
                    create_policy(&after, &tenant_policy("app.tenant")),
                ],
                ""
            )
        );
        // Its down drops the policy before the column, which the policy may
        // read, and turns the flags off after every column change (#995).
        assert_eq!(
            pg.down,
            file(
                &[
                    drop_policy("rls_order_tenant_id"),
                    "ALTER TABLE \"order\" DROP COLUMN \"note\"".to_string(),
                    no_force(),
                    disable(),
                ],
                ""
            )
        );
    }

    #[test]
    fn b1_a_new_table_with_row_security_creates_it_after_the_table_and_drops_its_policy_first() {
        let after = order(Some((true, vec![tenant_policy("app.tenant")])));
        let migration = edit(vec![], vec![after.clone()], &BOTH);
        let pg = step(&migration, "01_schema", Dialect::Postgres);
        let create = create_pass(&after, Dialect::Postgres);
        assert_eq!(pg.up, file(&create, ""));
        let table_at = create
            .iter()
            .position(|s| s.starts_with("CREATE TABLE"))
            .expect("table");
        assert_eq!(
            create[table_at + 1..],
            [
                enable(),
                force(),
                create_policy(&after, &tenant_policy("app.tenant"))
            ]
        );
        assert_eq!(pg.up.matches("CREATE POLICY").count(), 1, "{}", pg.up);
        // The policy goes ahead of the table (another table's drop could
        // wait on it, #753); the flags go with the table.
        assert_eq!(
            pg.down,
            file(
                &[
                    drop_policy("rls_order_tenant_id"),
                    "DROP TABLE \"order\"".to_string()
                ],
                ""
            )
        );
        let sqlite = step(&migration, "01_schema", Dialect::Sqlite);
        assert!(!sqlite.up.contains("POLICY"), "{}", sqlite.up);
        assert_eq!(sqlite.down, "DROP TABLE \"order\";\n");
        // A new table's row security is part of the new model, and a dropped
        // table's policy part of the dropped one: neither is a changed model.
        assert_eq!(migration.summary.text, "new models: Order");
        let dropping = edit(vec![after.clone()], vec![], &BOTH);
        assert_eq!(dropping.summary.text, "dropped models: Order");
        // Beside a data step the policy waits for the contract with its
        // table: the data step may still read the table, and a forced table
        // with no policy shows it no row.
        let drops = plan(&ir(vec![after]), &ir(vec![]), Dialect::Postgres);
        assert_eq!(
            drops
                .operations
                .iter()
                .map(|op| phase_of(op, true))
                .collect::<Vec<_>>(),
            [Ok(Phase::Contract), Ok(Phase::Contract)]
        );
    }

    #[test]
    fn check_reports_an_ungenerated_change_naming_the_models() {
        let missing =
            std::env::temp_dir().join(format!("ferro-migrate-check-{}-absent", std::process::id()));
        let report = check_migrations(&missing, &ir(vec![author()]), &BOTH);
        assert!(!report.ok);
        assert_eq!(report.head, None);
        assert_eq!(report.problems.len(), 1);
        assert_eq!(report.problems[0].kind, "ungenerated");
        assert_eq!(
            report.problems[0].message,
            "there is no migration yet and no migration records it (new models: Author; new \
             enum types: status); run `ferro migrate new <name>` and commit the migration it \
             writes"
        );
        assert_eq!(
            report.problems[0].changes,
            [
                change(ChangeVerb::New, ChangeKind::Models, &["Author"]),
                change(ChangeVerb::New, ChangeKind::EnumTypes, &["status"]),
            ]
        );
        // The message without the summary it quotes: what a terminal prints
        // above the summary laid out from `changes`.
        assert_eq!(
            report.problems[0].headline.as_deref(),
            Some(
                "there is no migration yet and no migration records it; run `ferro migrate \
                 new <name>` and commit the migration it writes"
            )
        );
        assert_eq!(report.problems[0].notes, Vec::<String>::new());
    }

    #[test]
    fn an_ungenerated_headline_is_its_message_without_the_summary_and_notes() {
        let note = "author: if \"name\" became \"full_name\", declare renamed_from=\"name\"";
        let problem = ungenerated(
            "the models changed since 0001_initial",
            ChangeSummary::new(vec![change(ChangeVerb::New, ChangeKind::Models, &["Team"])]),
            vec![note.to_string()],
        );
        assert_eq!(
            problem.message,
            format!(
                "the models changed since 0001_initial and no migration records it (new \
                 models: Team\n{note}); run `ferro migrate new <name>` and commit the \
                 migration it writes"
            )
        );
        assert_eq!(
            problem.headline.as_deref(),
            Some(
                "the models changed since 0001_initial and no migration records it; run \
                 `ferro migrate new <name>` and commit the migration it writes"
            )
        );
        assert_eq!(problem.notes, [note]);
        assert_eq!(
            problem.changes,
            [change(ChangeVerb::New, ChangeKind::Models, &["Team"])]
        );
    }

    #[test]
    fn a_problem_other_than_ungenerated_carries_no_changes() {
        let missing =
            std::env::temp_dir().join(format!("ferro-migrate-check-{}-a-file", std::process::id()));
        std::fs::write(&missing, "not a directory").expect("write");
        let report = check_migrations(&missing, &ir(vec![]), &BOTH);
        std::fs::remove_file(&missing).expect("remove");
        assert!(!report.problems.is_empty());
        for problem in &report.problems {
            assert_ne!(problem.kind, "ungenerated");
            assert_eq!(problem.changes, []);
            assert_eq!(problem.headline, None);
            assert_eq!(problem.notes, Vec::<String>::new());
        }
    }

    fn change(verb: ChangeVerb, kind: ChangeKind, names: &[&str]) -> Change {
        Change {
            verb,
            kind,
            names: names.iter().map(|name| (*name).to_string()).collect(),
        }
    }

    #[test]
    fn the_summary_serialises_as_its_changes_and_text() {
        let summary = ChangeSummary::new(vec![change(
            ChangeVerb::New,
            ChangeKind::EnumTypes,
            &["kind"],
        )]);
        assert_eq!(
            serde_json::to_value(&summary).expect("json"),
            serde_json::json!({
                "changes": [{"verb": "new", "kind": "enum types", "names": ["kind"]}],
                "text": "new enum types: kind",
            })
        );
    }

    #[test]
    fn the_generator_orders_a_changed_dropped_relabelled_summary_and_renders_it() {
        // `note` gains a column, `tag` is dropped, `status` renames `live` to
        // `open` and removes `gone`: one entry each, in the generator's order.
        let note = || model("Note", vec![pk()]);
        let before = vec![
            relabelled("status", &["draft", "gone", "live"], &[]),
            note(),
            model("Tag", vec![pk()]),
        ];
        let mut changed = note();
        changed.columns.push(optional("body", "string"));
        let after = vec![
            relabelled("status", &["draft", "open"], &[("open", "live")]),
            changed,
        ];
        let migration = edit(before, after, &BOTH);
        assert_eq!(
            migration.summary.changes,
            [
                change(ChangeVerb::Changed, ChangeKind::Models, &["Note"]),
                change(ChangeVerb::Dropped, ChangeKind::Models, &["Tag"]),
                change(
                    ChangeVerb::Renamed,
                    ChangeKind::EnumLabels,
                    &["status.live → open"]
                ),
                change(
                    ChangeVerb::Removed,
                    ChangeKind::EnumLabels,
                    &["status.gone"]
                ),
            ]
        );
        assert_eq!(
            migration.summary.text,
            "changed models: Note; dropped models: Tag; renamed enum labels: \
             status.live → open; removed enum labels: status.gone"
        );
    }

    #[test]
    fn a_rename_hint_is_a_note_beside_the_summary_never_in_it() {
        let mut after = author();
        let name = after
            .columns
            .iter_mut()
            .find(|column| column.name == "name")
            .expect("name");
        name.name = "full_name".into();
        let migration = edit(vec![author()], vec![after], &BOTH);
        assert_eq!(migration.summary.text, "changed models: Author");
        assert_eq!(
            migration.notes,
            ["author: if \"name\" became \"full_name\", declare renamed_from=\"name\""]
        );
    }
    /// `post` whose foreign-key column is `column`, its foreign key hinted
    /// as renamed from `renamed_from` the way an old snapshot records it.
    fn post_keyed(column: &str, renamed_from: Option<&str>) -> SchemaModel {
        let mut post = post();
        post.columns[1].name = column.into();
        post.foreign_keys[0] = SchemaForeignKey {
            renamed_from: renamed_from.map(Into::into),
            column: column.into(),
            name: Some(format!("fk_post_{column}_author")),
            ..post.foreign_keys[0].clone()
        };
        post
    }

    #[test]
    fn a_foreign_keys_old_rename_hint_alone_plans_nothing() {
        let parent = snapshot_of(
            &IrEnvelope {
                // Rename hints are recorded from schema ir_version 2 on.
                ir_version: 2,
                ..ir(vec![author(), post_keyed("author_id", Some("writer"))])
            },
            None,
        );
        let target = ir(vec![author(), post_keyed("author_id", None)]);
        // `None` is a layout with no op: nothing to write.
        assert_eq!(generate(Some(&parent), &target, &BOTH), Ok(None));
    }

    #[test]
    fn a_dropped_and_an_added_key_column_suggest_the_columns_renamed_from() {
        let migration = edit(
            vec![author(), post_keyed("author_id", None)],
            vec![author(), post_keyed("writer_id", None)],
            &BOTH,
        );
        assert_eq!(
            migration.notes,
            ["post: if \"author_id\" became \"writer_id\", declare renamed_from=\"author_id\""]
        );
    }
}
