//! Core database operations for Ferro models.
//!
//! This module implements high-performance CRUD operations, leveraging
//! GIL-free parsing and zero-copy Direct Injection into Python objects.

use crate::backend::{
    EngineBindValue, EngineHandle, EngineRow, EngineValue, NullKind, StorageClass, TableCatalog,
};
use crate::query::{JoinPlan, JoinRender, QueryPlan};
use crate::session_settings::{
    OperationScope, SessionSetting, begin_on_pinned, begin_transaction_with_settings,
    deliver_changed_settings, discard_connection_slot, ensure_postgres_for_settings,
    hold_pinned_connection, merge_setting, pinned_session, release_pinned_connection,
    settings_changed,
};
use crate::sql_log::SecretValues;
use crate::state::{
    ConnectionSlot, Dialect, TRANSACTION_REGISTRY, TransactionConnection, TransactionHandle,
    connection_for_route, engine_for_connection, ensure_session_idle_for_close, register_session,
    session_state, unregister_session,
};
use dashmap::DashMap;
use ferro_schema_ir::{Materialization, QueryIrPayload, QueryJoinHop, QueryValueExpr};
use pyo3::prelude::*;
use sea_query::extension::postgres::PgExpr;
use sea_query::{
    Alias, Condition, Expr, Iden, InsertStatement, JoinType, LockType, NullOrdering, OnConflict,
    Order, PostgresQueryBuilder, Query, SelectStatement, SimpleExpr, SqliteQueryBuilder,
    UpdateStatement, Value as SeaValue,
};
use serde::Deserialize;
use std::collections::{HashMap, HashSet};
use std::sync::Arc;

fn active_connection_for_route(using: Option<String>) -> PyResult<(String, Arc<EngineHandle>)> {
    connection_for_route(using)
}

/// Derive engine + transaction connection from an already-resolved route.
///
/// The only route-consumption site (FF-D D3): a map lookup, never a
/// re-derivation of `using`/session precedence. `route.connection_name` is
/// trusted as authoritative — Python's resolvers already folded transaction /
/// session / explicit-`using` precedence into it.
fn route_engine(
    route: &crate::state::RouteHandle,
) -> PyResult<(
    String,
    Arc<EngineHandle>,
    Option<TransactionConnection>,
    Dialect,
)> {
    let engine = engine_for_connection(Some(route.connection_name.clone()))?;
    let tx_conn = match &route.tx_id {
        Some(tx_id) => Some(
            tx_get(route.session_id.as_deref(), tx_id)?
                .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("Transaction not found"))?
                .conn,
        ),
        None => None,
    };
    let backend = engine.backend();
    Ok((route.connection_name.clone(), engine, tx_conn, backend))
}

/// Sweep the map for dead weakrefs every N tracked operations (FF-D D1).
///
/// Amortized O(1)/op; memory is bounded by live instances plus at most one
/// interval of tombstones. Callback-based eviction is deliberately avoided:
/// a weakref callback fires mid-GC and would re-enter the DashMap, risking a
/// shard-lock deadlock across the FFI boundary (AGENTS.md I-3).
const IDENTITY_SWEEP_INTERVAL: usize = 1024;

fn weakref_is_live(py: Python<'_>, weak: &Py<PyAny>) -> bool {
    weak.bind(py)
        .call0()
        .map(|obj| !obj.is_none())
        .unwrap_or(false)
}

/// Identity-map lock-order guard (FF-G G4c).
///
/// Every access to a session's `identity_map` DashMap must hold the GIL:
/// sweeps and liveness checks call into Python while holding a shard guard,
/// so a GIL-less thread blocking on that shard while the shard-holder waits
/// for the GIL would deadlock. GIL-before-shard is the required lock order;
/// this asserts it in debug builds (free in release). pyo3-ffi hides
/// `PyGILState_Check` behind `#[cfg(not(Py_LIMITED_API))]`, hence the local
/// extern declaration below; the call itself sits under `debug_assert!`, so
/// release abi3 wheels never reference the symbol.
#[inline]
fn debug_assert_gil_held() {
    // PyGILState_Check is a Python C API function that's available at runtime
    // since we're running as a Python extension module. Declaration works via
    // symbol lookup at runtime (Python is already loaded in the address space).
    unsafe {
        unsafe extern "C" {
            fn PyGILState_Check() -> i32;
        }
        debug_assert!(
            PyGILState_Check() == 1,
            "identity-map access without the GIL — GIL-before-shard is the required lock order"
        );
    }
}

fn maybe_sweep(
    py: Python<'_>,
    map: &DashMap<(String, String, String), Py<PyAny>>,
    ops: &std::sync::atomic::AtomicUsize,
) {
    debug_assert_gil_held();
    use std::sync::atomic::Ordering;
    // [DEBUG-1221] P4: sweep once per map-size worth of inserts, so the sweeps
    // of one large fetch cost O(rows), not O(rows^2 / 1024).
    let since = ops.fetch_add(1, Ordering::Relaxed) + 1;
    if since >= IDENTITY_SWEEP_INTERVAL.max(map.len()) {
        ops.store(0, Ordering::Relaxed);
        map.retain(|_, weak| weakref_is_live(py, weak));
    }
}

fn identity_map_get(
    py: Python<'_>,
    session_id: Option<&str>,
    key: &(String, String, String),
) -> PyResult<Option<Py<PyAny>>> {
    debug_assert_gil_held();
    // Sessionless operations have no identity map (FF-D Option B): nothing
    // is cached, so nothing can dedup — and nothing can go stale.
    let Some(session_id) = session_id else {
        return Ok(None);
    };
    let session = session_state(session_id)?;
    // Clone the weakref out of the shard guard before touching Python:
    // GIL-before-shard ordering is the invariant (see maybe_sweep).
    let weak = session
        .identity_map
        .get(key)
        .map(|e| e.value().clone_ref(py));
    let Some(weak) = weak else { return Ok(None) };
    // Upgrade to a strong ref; hit-vs-miss is decided on the upgraded ref so
    // the instance cannot die between the check and use.
    let obj = weak.bind(py).call0()?;
    if obj.is_none() {
        // Dead entry: prune the tombstone, report a miss.
        session.identity_map.remove(key);
        return Ok(None);
    }
    Ok(Some(obj.unbind()))
}

fn identity_map_insert(
    py: Python<'_>,
    session_id: Option<&str>,
    key: (String, String, String),
    value: &Bound<'_, PyAny>,
) -> PyResult<()> {
    debug_assert_gil_held();
    // Sessionless operations have no identity map (FF-D Option B): no-op.
    let Some(session_id) = session_id else {
        return Ok(());
    };
    // Weak by design: the map must never keep an instance alive (FF-D D1).
    // A class that can't be weakly referenced is a loud error, never a
    // silent strong-ref fallback.
    let weak = pyo3::types::PyWeakrefReference::new(value)
        .map_err(|err| {
            pyo3::exceptions::PyTypeError::new_err(format!(
                "Cannot track instance in the identity map: the class does not \
                 support weak references ({err}). Ferro model instances must be \
                 weakly referenceable."
            ))
        })?
        .into_any()
        .unbind();
    let session = session_state(session_id)?;
    session.identity_map.insert(key, weak);
    maybe_sweep(py, &session.identity_map, &session.identity_ops);
    Ok(())
}

fn identity_map_remove(session_id: Option<&str>, key: &(String, String, String)) -> PyResult<()> {
    debug_assert_gil_held();
    let Some(session_id) = session_id else {
        return Ok(());
    };
    let session = session_state(session_id)?;
    session.identity_map.remove(key);
    Ok(())
}

fn identity_map_retain_model(session_id: Option<&str>, model_name: &str) -> PyResult<()> {
    debug_assert_gil_held();
    let Some(session_id) = session_id else {
        return Ok(());
    };
    let session = session_state(session_id)?;
    session
        .identity_map
        .retain(|(_, m_name, _), _| m_name != model_name);
    Ok(())
}

fn identity_map_clear(session_id: Option<&str>) -> PyResult<()> {
    debug_assert_gil_held();
    let Some(session_id) = session_id else {
        return Ok(());
    };
    let session = session_state(session_id)?;
    session.identity_map.clear();
    Ok(())
}

/// Count *live* identity-map entries (test diagnostic for FF-D D1).
#[pyfunction]
#[pyo3(signature = (session_id=None))]
pub fn identity_map_len(py: Python<'_>, session_id: Option<String>) -> PyResult<usize> {
    debug_assert_gil_held();
    // Sessionless operations have no identity map (FF-D Option B): always 0.
    let Some(session_id) = session_id else {
        return Ok(0);
    };
    let map = &session_state(&session_id)?.identity_map;
    Ok(map
        .iter()
        .filter(|e| weakref_is_live(py, e.value()))
        .count())
}

fn tx_get(session_id: Option<&str>, tx_id: &str) -> PyResult<Option<TransactionHandle>> {
    if let Some(session_id) = session_id {
        let session = session_state(session_id)?;
        return Ok(session
            .transaction_registry
            .get(tx_id)
            .map(|entry| entry.value().clone()));
    }
    Ok(TRANSACTION_REGISTRY
        .get(tx_id)
        .map(|entry| entry.value().clone()))
}

fn tx_insert(session_id: Option<&str>, tx_id: String, handle: TransactionHandle) -> PyResult<()> {
    if let Some(session_id) = session_id {
        let session = session_state(session_id)?;
        session.transaction_registry.insert(tx_id, handle);
        return Ok(());
    }
    TRANSACTION_REGISTRY.insert(tx_id, handle);
    Ok(())
}

fn tx_remove(session_id: Option<&str>, tx_id: &str) -> PyResult<Option<TransactionHandle>> {
    if let Some(session_id) = session_id {
        let session = session_state(session_id)?;
        return Ok(session
            .transaction_registry
            .remove(tx_id)
            .map(|(_, handle)| handle));
    }
    Ok(TRANSACTION_REGISTRY.remove(tx_id).map(|(_, handle)| handle))
}

/// The only QueryIR version this build accepts (#269 through #1147).
///
/// Python and Rust ship in one wheel, so there is exactly one supported version at any
/// time — no negotiation, no fallback. A mismatch can only mean a mixed build (a stale
/// `.so` next to a rebuilt Python package, or vice versa).
const SUPPORTED_QUERY_IR_VERSION: u32 = 16;

/// Envelope shell used only to read `ir_kind`/`ir_version` before committing to a strict
/// [`QueryIrPayload`] parse. `payload` is deliberately raw JSON: a real earlier-version
/// payload (a v3 unit `instances` kind, or a v1/v2 payload with no `joins`/`path`/
/// `materialization` at all) must fail on the version check below with an actionable
/// message, not on a generic "missing field" serde error from parsing a payload shape
/// this build no longer understands.
#[derive(Debug, Clone, Deserialize)]
struct QueryIrEnvelope {
    ir_kind: String,
    ir_version: u32,
    payload: serde_json::Value,
}

fn query_plan_from_ir_json(query_ir_json: &str) -> PyResult<QueryPlan> {
    let envelope: QueryIrEnvelope = serde_json::from_str(query_ir_json).map_err(|e| {
        pyo3::exceptions::PyValueError::new_err(format!("Invalid QueryIR JSON: {}", e))
    })?;
    if envelope.ir_kind != "query" {
        return Err(pyo3::exceptions::PyValueError::new_err(format!(
            "Invalid QueryIR envelope kind {:?}; expected \"query\"",
            envelope.ir_kind
        )));
    }
    if envelope.ir_version != SUPPORTED_QUERY_IR_VERSION {
        return Err(pyo3::exceptions::PyValueError::new_err(format!(
            "Unsupported QueryIR version {}: this build of ferro accepts only version {}. \
             Python and Rust ship in one wheel, so a version mismatch means mixed builds — \
             reinstall/rebuild ferro so the Python package and the compiled extension match.",
            envelope.ir_version, SUPPORTED_QUERY_IR_VERSION
        )));
    }
    let payload: QueryIrPayload = serde_json::from_value(envelope.payload).map_err(|e| {
        pyo3::exceptions::PyValueError::new_err(format!("Invalid QueryIR JSON: {}", e))
    })?;
    QueryPlan::from_ir_payload(payload)
        .map_err(|e| pyo3::exceptions::PyValueError::new_err(format!("Invalid QueryIR: {e}")))
}

/// Build a SeaQuery `Condition` from `plan`'s `where_clause`.
///
/// `qualify_with`: `Some(root_table)` qualifies every column as `root_table.column`
/// (see [`crate::query::QueryPlan::to_condition_for_backend`]). All four filtered
/// walkers qualify with the root alias in production — the mutating `UPDATE`/`DELETE
/// ... WHERE` paths pass `Some(root_table)` here, and the SELECT paths use
/// [`query_condition_with_joins`] instead. `None` leaves columns unqualified and is
/// exercised only by unit tests.
fn query_condition_for_backend(
    plan: &QueryPlan,
    backend: Dialect,
    qualify_with: Option<&str>,
) -> PyResult<Condition> {
    plan.to_condition_for_backend(backend, qualify_with)
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Build the relation-JOIN plan for a SELECT walker (#270).
///
/// `reserved` names (the M2M association table, when present) are protected from
/// alias collisions alongside the root table. Errors map planner `String`s to
/// `PyValueError` (unknown `join_type`).
fn query_join_plan(plan: &QueryPlan, root_table: &str, reserved: &[&str]) -> PyResult<JoinPlan> {
    plan.build_join_plan(root_table, reserved)
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Build the WHERE `Condition` with columns qualified by their relation-path
/// JOIN alias (SELECT walkers, #270).
fn query_condition_with_joins(
    plan: &QueryPlan,
    backend: Dialect,
    root_table: &str,
    join_plan: &JoinPlan,
) -> PyResult<Condition> {
    plan.to_condition_with_joins(backend, root_table, join_plan)
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

/// The SQL join a relation edge renders as, from its type, `"inner"` or
/// `"left"`: an unknown type is a loud error, never a mis-render.
fn relation_join_type(edge: &JoinRender) -> PyResult<JoinType> {
    match edge.join_type.as_str() {
        "inner" => Ok(JoinType::InnerJoin),
        "left" => Ok(JoinType::LeftJoin),
        other => Err(pyo3::exceptions::PyValueError::new_err(format!(
            "unsupported join_type {other:?} while rendering relation joins"
        ))),
    }
}

/// Render a [`JoinPlan`]'s edges onto a SELECT as aliased INNER/LEFT joins.
///
/// Each edge emits `<join> <to_table> AS <alias> ON
/// <prev_alias>.<from_column> = <alias>.<to_column>`, its join type read by
/// [`relation_join_type`].
fn apply_relation_joins(select: &mut SelectStatement, join_plan: &JoinPlan) -> PyResult<()> {
    for edge in &join_plan.renders {
        select.join_as(
            relation_join_type(edge)?,
            Alias::new(&edge.to_table),
            Alias::new(&edge.alias),
            Expr::col((Alias::new(&edge.prev_alias), Alias::new(&edge.from_column)))
                .equals((Alias::new(&edge.alias), Alias::new(&edge.to_column))),
        );
    }
    Ok(())
}

/// Resolve, for every table a relation JOIN reaches, the owning model's
/// registration and native-enum catalog so a traversed WHERE leaf binds against
/// its OWN model — not the root's codec plan / enum catalog (#270 critical).
///
/// Both maps are keyed by physical table name (root and joined columns cannot
/// collide on the enum-UDT lookup). Registration resolution is route (a):
/// `MODEL_REGISTRY` is scanned by `table_name` (one model per table, so
/// unambiguous), and a joined table with NO registration is a loud error — never
/// a silent fallback to root/generic binds. The enum catalog reuses the
/// per-table `postgres_table_catalog` cache (one probe per table per schema
/// epoch), so steady-state traversal queries add no extra round-trips.
async fn populate_hop_bind_context(
    plan: &mut QueryPlan,
    join_plan: &JoinPlan,
    engine: &EngineHandle,
    exec: Executor<'_>,
    backend: Dialect,
) -> PyResult<()> {
    // Every table an existence test reaches (#314/#315) — correlation hops
    // plus inner-traversal join hops, at any nesting depth — binds inner
    // leaves against its own model, so it needs the same registration + enum
    // catalog resolution as a rendered join edge. Collected up front (the
    // walk borrows the plan immutably; the inserts below mutate it).
    let mut tables: Vec<String> = join_plan
        .renders
        .iter()
        .map(|edge| edge.to_table.clone())
        .collect();
    for node in &plan.where_clause {
        collect_exists_tables(node, &mut tables);
    }
    for table in &tables {
        if !plan.hop_registrations.contains_key(table) {
            let registration = crate::state::registration_for_table(table)?;
            plan.hop_registrations.insert(table.clone(), registration);
        }
        if !plan.hop_enum_udt.contains_key(table) {
            let catalog = postgres_table_catalog(table, engine, exec, backend).await?;
            plan.hop_enum_udt
                .insert(table.clone(), catalog.enum_udt.clone());
        }
    }
    Ok(())
}

/// Collect every table an existence test in `node`'s subtree touches:
/// correlation `hops`, inner-traversal `joins` hops, and nested tests
/// recursively (#315). Leaves contribute nothing — their tables are the
/// scope tables these very entries establish.
fn collect_exists_tables(node: &ferro_schema_ir::QueryNode, tables: &mut Vec<String>) {
    use ferro_schema_ir::QueryNode;
    match node {
        QueryNode::Leaf { .. } => {}
        QueryNode::Compound { left, right, .. } => {
            collect_exists_tables(left, tables);
            collect_exists_tables(right, tables);
        }
        QueryNode::Not { child } => collect_exists_tables(child, tables),
        QueryNode::Exists {
            hops,
            where_clause,
            joins,
        } => {
            for hop in hops {
                tables.push(hop.to_table.clone());
            }
            for join in joins {
                for hop in &join.path {
                    tables.push(hop.to_table.clone());
                }
            }
            for inner in where_clause {
                collect_exists_tables(inner, tables);
            }
        }
    }
}

/// Reject relation traversal on a mutating operation (#270 renders joins in SELECT
/// only). The Python builder never emits joins on a mutating payload, so a `joins`
/// list or a path-carrying WHERE leaf here is misuse — fail loud.
fn reject_traversal_on_mutation(plan: &QueryPlan, operation: &str) -> PyResult<()> {
    plan.ensure_no_traversal().map_err(|detail| {
        pyo3::exceptions::PyValueError::new_err(format!(
            "{operation}() does not support relation traversal: {detail}. \
             Filter by a column on the target model, or resolve the related \
             primary keys first and {operation} by primary-key set."
        ))
    })
}

/// Reject a materialization plan this walker does not implement (#278).
///
/// Every query carries exactly one plan (ADR-0007). `root_instances` is the
/// only kind the non-projecting walkers accept: `record` is the partial-select
/// plan (built by the projecting fetch path, #279) and `instances` is the
/// joined-row hydration plan (built by the instance-graph fetch path, #286) —
/// `count()`/`exists()` are unaffected by projection AND include (their
/// payloads emit `root_instances`), and mutations reject both at build time,
/// so the Python builder never emits either kind to any other walker. A
/// disallowed kind here is a loud error, never a silent fallback to full
/// hydration (I-6).
fn reject_unsupported_materialization(plan: &QueryPlan, operation: &str) -> PyResult<()> {
    let kind = match &plan.materialization {
        Materialization::RootInstances => return Ok(()),
        Materialization::Record { .. } => "record",
        Materialization::Instances { .. } => "instances",
    };
    Err(pyo3::exceptions::PyValueError::new_err(format!(
        "{operation}() does not support materialization kind {kind:?}: this \
         walker materializes complete root instances only (\"root_instances\"). \
         \"record\" is the partial-select plan and applies to projecting \
         fetches only; \"instances\" is the joined-row hydration plan and \
         applies to instance-graph fetches only."
    )))
}

/// The source one projected record field reads from (#279/#293/#294).
#[derive(Debug, Clone)]
enum ProjectedSource {
    /// A plain column: source `column` on the table `path` reaches
    /// (`[]` = root model).
    Column { column: String, path: Vec<String> },
    /// An aggregate over a column (#294): `func` applied to `column` on the
    /// table `path` reaches. `path` holds relation NAMES (derived from the
    /// wire expression's hop facts) so it keys into the join plan exactly
    /// like a plain field's path.
    Aggregate {
        func: ferro_schema_ir::AggregateFn,
        column: String,
        path: Vec<String>,
    },
    /// Whether the row `path` reaches exists: `column IS NOT NULL`, so the
    /// key's value is never selected (a nested reader's joined row, #1099).
    Present { column: String, path: Vec<String> },
}

/// One projected record field resolved for rendering and decode: the output
/// `name` plus its [`ProjectedSource`].
#[derive(Debug, Clone)]
struct ProjectedField {
    name: String,
    source: ProjectedSource,
}

/// Resolve the fetch walker's record plan from the query's materialization
/// (#279/#293/#294/#295).
///
/// `root_instances` → `None` (render the root-table asterisk, full
/// hydration). `record` → the ordered projected fields: plain, aliased
/// (`name != column`), traversed (non-empty `path`), and aggregate (`expr`)
/// fields all render. A plan mixing aggregate and plain fields is a GROUPED
/// query (#295, ADR-0009): every plain field is a group key, and the
/// renderer derives GROUP BY from this resolution — grouping never travels
/// on the wire.
///
/// # Errors
/// `PyValueError` for `instances` (the joined-row hydration plan resolves no
/// projected SELECT list — the instances fetch path widens the SELECT itself,
/// #286, and dispatches before calling this), an empty `record` field list,
/// or a duplicate output name.
fn projected_record_fields(plan: &QueryPlan) -> PyResult<Option<Vec<ProjectedField>>> {
    let fields = match &plan.materialization {
        Materialization::RootInstances => return Ok(None),
        Materialization::Instances { .. } => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "materialization kind \"instances\" resolves no projected \
                 SELECT list; the joined-row hydration fetch path widens the \
                 SELECT itself and must dispatch before the record resolver.",
            ));
        }
        Materialization::Record { fields } => fields,
    };
    if fields.is_empty() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "record materialization plan carries no fields; a projection must \
             select at least one column.",
        ));
    }
    let mut resolved = Vec::with_capacity(fields.len());
    let mut names: HashSet<&str> = HashSet::with_capacity(fields.len());
    for field in fields {
        // Output names key the record's decode map and result columns; the
        // Python builder rejects collisions at build time, so a duplicate
        // here is boundary defense (I-6) — loud, never a silent collapse.
        if !names.insert(field.name.as_str()) {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "record plan declares two fields named {:?}; output names \
                 must be unique.",
                field.name
            )));
        }
        let source = if let Some(expr) = &field.expr {
            ProjectedSource::Aggregate {
                func: expr.r#fn,
                column: expr.column.clone(),
                path: expr.path.iter().map(|hop| hop.relation.clone()).collect(),
            }
        } else {
            // Deserialization enforces exactly-one-of, so a field without an
            // `expr` always carries a column; `None` here is a mixed-build
            // shape that cannot reach this walker.
            let Some(column) = field.column.as_deref() else {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "record field {:?} carries neither a column nor an expression.",
                    field.name
                )));
            };
            if field.present {
                ProjectedSource::Present {
                    column: column.to_string(),
                    path: field.path.clone(),
                }
            } else {
                ProjectedSource::Column {
                    column: column.to_string(),
                    path: field.path.clone(),
                }
            }
        };
        resolved.push(ProjectedField {
            name: field.name.clone(),
            source,
        });
    }
    Ok(Some(resolved))
}

/// True when a record plan contains at least one aggregate field — the plan
/// is then an AGGREGATE PROJECTION (GLOSSARY.md): every plain field is a
/// group key and the renderer derives GROUP BY from the plan (#295).
fn record_plan_has_aggregate(fields: &[ProjectedField]) -> bool {
    fields
        .iter()
        .any(|f| matches!(f.source, ProjectedSource::Aggregate { .. }))
}

/// Resolve a record field's SELECT qualifier: the root table for an empty
/// `path`, the path's JOIN alias otherwise (#293).
///
/// # Errors
/// `Err` when the path has no join-plan entry — the Python builder always
/// registers a projection path's join and [`QueryPlan::build_join_plan`]
/// unions aggregate-source paths, so this is defense-in-depth, never a
/// silently unqualified column.
fn record_field_qualifier<'a>(
    table_name: &'a str,
    join_plan: &'a JoinPlan,
    name: &str,
    path: &[String],
) -> PyResult<&'a str> {
    if path.is_empty() {
        return Ok(table_name);
    }
    join_plan
        .prefix_alias
        .get(path)
        .map(String::as_str)
        .ok_or_else(|| {
            pyo3::exceptions::PyValueError::new_err(format!(
                "record field {name:?} traverses relation path {path:?} but \
                 the query renders no join for that path; the Python builder \
                 always registers projection joins.",
            ))
        })
}

/// The root fetch's SELECT list: the registration's mapped columns, each
/// qualified by the root table, in declaration order, never `*`.
///
/// A hydrated instance holds exactly the row the model owns (the
/// complete-instance invariant, ADR-0008): a column the live table has beyond
/// the model's, such as a retired one (ADR-0053), never reaches the instance,
/// and the statement works whether that column is still there or already
/// dropped.
fn select_root_columns(select: &mut SelectStatement, table_name: &str, columns: &[String]) {
    for column in columns {
        select.column((Alias::new(table_name), Alias::new(column.as_str())));
    }
}

/// Apply a fetch SELECT list: the projected fields of a `record` plan (in
/// selection order) or, for full hydration (#279), the root registration's
/// mapped columns by name, `root_columns` ([`select_root_columns`]).
///
/// Every record field renders under its output name (#293): a plain field as
/// `<qualifier>.<column> AS "<name>"`, an aggregate as
/// `<FN>(<qualifier>.<column>) AS "<name>"` (#294) — the qualifier is the
/// root table for an empty path and the path's JOIN alias otherwise, so a
/// traversed source reads through the same join its path renders for
/// `where()`/`order_by()` (shared join identity, ADR-0006).
///
/// An AGGREGATE PROJECTION derives its GROUP BY here (#295, ADR-0009): when
/// any field is an aggregate, every plain field's qualified source column
/// becomes a group key, in selection order. Grouping never travels on the
/// wire — the record plan determines it, exactly as joins render from paths.
/// With no plain fields there is no GROUP BY: the whole result collapses to
/// one record (the global aggregate, #294).
///
/// # Errors
/// `PyValueError` when a field's path has no join-plan entry
/// ([`record_field_qualifier`]).
fn apply_select_list(
    select: &mut SelectStatement,
    table_name: &str,
    root_columns: &[String],
    projected: Option<&[ProjectedField]>,
    join_plan: &JoinPlan,
) -> PyResult<()> {
    let Some(fields) = projected else {
        select_root_columns(select, table_name, root_columns);
        return Ok(());
    };
    let derive_group_by = record_plan_has_aggregate(fields);
    for field in fields {
        match &field.source {
            ProjectedSource::Column { column, path } => {
                let qualifier = record_field_qualifier(table_name, join_plan, &field.name, path)?;
                let source = Expr::col((Alias::new(qualifier), Alias::new(column.as_str())));
                if derive_group_by {
                    select.add_group_by([source.clone().into()]);
                }
                select.expr_as(source, Alias::new(field.name.as_str()));
            }
            ProjectedSource::Present { column, path } => {
                let qualifier = record_field_qualifier(table_name, join_plan, &field.name, path)?;
                let source = Expr::col((Alias::new(qualifier), Alias::new(column.as_str())));
                if derive_group_by {
                    select.add_group_by([source.clone().into()]);
                }
                select.expr_as(source.is_not_null(), Alias::new(field.name.as_str()));
            }
            ProjectedSource::Aggregate { func, column, path } => {
                let qualifier = record_field_qualifier(table_name, join_plan, &field.name, path)?;
                let source = Expr::col((Alias::new(qualifier), Alias::new(column.as_str())));
                let call = match func {
                    ferro_schema_ir::AggregateFn::Count => sea_query::Func::count(source),
                    ferro_schema_ir::AggregateFn::Sum => sea_query::Func::sum(source),
                    ferro_schema_ir::AggregateFn::Avg => sea_query::Func::avg(source),
                    ferro_schema_ir::AggregateFn::Min => sea_query::Func::min(source),
                    ferro_schema_ir::AggregateFn::Max => sea_query::Func::max(source),
                };
                select.expr_as(call, Alias::new(field.name.as_str()));
            }
        }
    }
    Ok(())
}

/// Apply one `ORDER BY` term's direction and required NULLS placement (#392).
///
/// `nulls` is case-insensitive `"first"` / `"last"` / `"native"` (same
/// lowering as `direction`). `"native"` emits plain ASC/DESC — each backend's
/// dialect default. Junk tokens fail loudly as `PyValueError` (I-6).
fn apply_order_by_term(
    select: &mut SelectStatement,
    col: SimpleExpr,
    order: &ferro_schema_ir::QueryOrderBy,
) -> PyResult<()> {
    let dir = if order.direction.to_lowercase() == "desc" {
        Order::Desc
    } else {
        Order::Asc
    };
    match order.nulls.to_lowercase().as_str() {
        "native" => {
            select.order_by_expr(col, dir);
            Ok(())
        }
        "first" => {
            select.order_by_expr_with_nulls(col, dir, NullOrdering::First);
            Ok(())
        }
        "last" => {
            select.order_by_expr_with_nulls(col, dir, NullOrdering::Last);
            Ok(())
        }
        other => Err(pyo3::exceptions::PyValueError::new_err(format!(
            "invalid order_by nulls {other:?}: expected \"first\", \"last\", or \"native\""
        ))),
    }
}

/// Resolve one `ORDER BY` term against a record plan (#295): SQL's own
/// ORDER BY scoping, made deterministic in the renderer.
///
/// An empty-path term whose column matches an OUTPUT field name renders as
/// the bare result-column alias (output names resolve first — group keys and
/// aggregates both sort this way); anything else falls back to a qualified
/// source column. On an aggregate projection the fallback must be a group
/// key's source `(column, path)` — an ungrouped bare column is rejected
/// loudly (the SQLite arbitrary-row trap made unwritable; the Python builder
/// rejects it at build time, so this is boundary defense, I-6).
fn record_order_by_expr(
    order: &ferro_schema_ir::QueryOrderBy,
    fields: &[ProjectedField],
    table_name: &str,
    join_plan: &JoinPlan,
) -> PyResult<Expr> {
    if order.path.is_empty() && fields.iter().any(|f| f.name == order.column) {
        return Ok(Expr::col(Alias::new(order.column.as_str())));
    }
    if record_plan_has_aggregate(fields) {
        let is_group_key_source = fields.iter().any(|f| {
            matches!(&f.source, ProjectedSource::Column { column, path }
                if *column == order.column && *path == order.path)
        });
        if !is_group_key_source {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "ORDER BY {:?} on an aggregate projection must name a group \
                 key or an aggregate: it is neither an output field nor a \
                 group key's source column, so each group would answer with \
                 an arbitrary row's value.",
                order.column
            )));
        }
    }
    crate::query::qualify_column_with_joins(table_name, join_plan, &order.column, &order.path)
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

/// How one record result column decodes (#293/#294): through its source
/// column's owning codec plan, with an optional aggregate contract on top.
struct RecordFieldDecode<'a> {
    plan: &'a crate::codec_plan::ModelCodecPlan,
    column: &'a str,
    agg: Option<ferro_schema_ir::AggregateFn>,
    /// The field is a presence flag ([`ProjectedSource::Present`]).
    present: bool,
}

/// Decode a presence flag: Postgres sends `IS NOT NULL` as a boolean,
/// SQLite as the integer 0 or 1.
///
/// # Errors
/// `PyValueError` for any other value, which no `IS NOT NULL` produces.
fn decode_presence(name: &str, value: EngineValue) -> PyResult<crate::state::RustValue> {
    match value {
        EngineValue::Bool(present) => Ok(crate::state::RustValue::Bool(present)),
        EngineValue::I64(present) => Ok(crate::state::RustValue::Bool(present != 0)),
        other => Err(pyo3::exceptions::PyValueError::new_err(format!(
            "record field {name:?} reads whether a joined row exists, but the \
             database sent {other:?} for it."
        ))),
    }
}

/// Coerce an aggregate result to a plain Python int (`count`, and `sum` over
/// int sources). Postgres widens `SUM(bigint)`/`COUNT` results to `numeric`/
/// `int8`, so the wire may carry a decimal string for an integral value; a
/// value that does not parse integrally passes through as a Decimal — the
/// truthful value in a degraded type, never a wrong number.
fn coerce_aggregate_int(value: EngineValue) -> crate::state::RustValue {
    use crate::state::RustValue;
    match value {
        EngineValue::I64(v) => RustValue::BigInt(v),
        EngineValue::F64(v) if v.fract() == 0.0 => RustValue::BigInt(v as i64),
        EngineValue::Decimal(s) | EngineValue::String(s) => match s.parse::<i64>() {
            Ok(v) => RustValue::BigInt(v),
            Err(_) => RustValue::Decimal(s),
        },
        _ => RustValue::None,
    }
}

/// Coerce an aggregate result to a plain Python float (`avg` over int/float
/// sources, `sum` over float sources). Postgres `AVG(int)` arrives as a
/// numeric string; SQLite arrives as a float already.
fn coerce_aggregate_float(value: EngineValue) -> crate::state::RustValue {
    use crate::state::RustValue;
    match value {
        EngineValue::F64(v) => RustValue::Double(v),
        EngineValue::I64(v) => RustValue::Double(v as f64),
        EngineValue::Decimal(s) | EngineValue::String(s) => match s.parse::<f64>() {
            Ok(v) => RustValue::Double(v),
            Err(_) => RustValue::None,
        },
        _ => RustValue::None,
    }
}

/// Decode one aggregate result value per the pinned cross-backend contract
/// (#294, ADR-0009), derived from the SOURCE column's codec:
///
/// - `count` → int (never NULL in SQL);
/// - `min`/`max` → the source type, via the source column's own codec;
/// - `sum` → the source numeric type (int → int, float → float,
///   Decimal → Decimal);
/// - `avg` → float for int/float sources, Decimal for Decimal sources.
///
/// SQL's empty-input NULL passes through as `None` verbatim — no hidden
/// COALESCE (`count` returns 0 from SQL itself).
fn decode_aggregate_value(
    func: ferro_schema_ir::AggregateFn,
    value: EngineValue,
    plan: &crate::codec_plan::ModelCodecPlan,
    source_column: &str,
) -> crate::state::RustValue {
    use crate::codec_plan::ColumnCodec;
    use ferro_schema_ir::AggregateFn;
    if matches!(value, EngineValue::Null) {
        return crate::state::RustValue::None;
    }
    let source_is_decimal = matches!(plan.codec(source_column), Some(ColumnCodec::Decimal));
    match func {
        AggregateFn::Count => coerce_aggregate_int(value),
        AggregateFn::Min | AggregateFn::Max => {
            crate::codec::decode_engine_value(value, plan, source_column)
        }
        AggregateFn::Sum => {
            if source_is_decimal {
                crate::codec::decode_engine_value(value, plan, source_column)
            } else if matches!(plan.codec(source_column), Some(ColumnCodec::Float)) {
                coerce_aggregate_float(value)
            } else {
                coerce_aggregate_int(value)
            }
        }
        AggregateFn::Avg => {
            if source_is_decimal {
                crate::codec::decode_engine_value(value, plan, source_column)
            } else {
                coerce_aggregate_float(value)
            }
        }
    }
}

/// Decode record-plan rows: each result column arrives under its OUTPUT name
/// (the rendered `AS` alias, #293) and decodes against its SOURCE column's
/// owning model — the root's codec plan for an empty path, the hop table's
/// registration plan otherwise (the root-vs-hop codec lesson, #270) — with
/// aggregate fields decoding per the pinned contract
/// ([`decode_aggregate_value`], #294). NULL decodes to `None`
/// unconditionally: a `left_join` keeps relation-less rows, and their
/// traversed fields are `None` even when the source column is non-nullable
/// (a projected record is not the related model); an empty-input aggregate
/// passes its SQL NULL through the same way.
///
/// # Errors
/// `PyValueError` when a traversed field's hop table has no resolved
/// registration ([`populate_hop_bind_context`] resolves every join-plan
/// table first, so this is defense-in-depth), or a result column matches no
/// projected field (render and decode cannot drift — the SELECT list is
/// built from the same fields).
fn record_rows_to_parsed_data(
    rows: Vec<EngineRow>,
    fields: &[ProjectedField],
    root: &crate::state::RegisteredModel,
    plan: &QueryPlan,
    join_plan: &JoinPlan,
) -> PyResult<Vec<ParsedRow>> {
    // Output name -> how that result column decodes.
    let mut decode: HashMap<&str, RecordFieldDecode<'_>> = HashMap::new();
    for field in fields {
        let (column, path, agg, present) = match &field.source {
            ProjectedSource::Column { column, path } => (column, path, None, false),
            ProjectedSource::Aggregate { func, column, path } => (column, path, Some(*func), false),
            ProjectedSource::Present { column, path } => (column, path, None, true),
        };
        let codec_plan = if path.is_empty() {
            &root.codec_plan
        } else {
            let table = join_plan.prefix_table.get(path).ok_or_else(|| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "record field {:?} traverses relation path {:?} with no \
                     join-plan table entry.",
                    field.name, path
                ))
            })?;
            let registration = plan.hop_registrations.get(table).ok_or_else(|| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "record field {:?} decodes through table {table:?} but its \
                     registration was not resolved before decode.",
                    field.name
                ))
            })?;
            &registration.codec_plan
        };
        decode.insert(
            field.name.as_str(),
            RecordFieldDecode {
                plan: codec_plan,
                column: column.as_str(),
                agg,
                present,
            },
        );
    }
    let mut parsed = Vec::with_capacity(rows.len());
    for row in rows {
        let mut decoded_fields = Vec::with_capacity(row.values.len());
        for (name, value) in row.values {
            let Some(field_decode) = decode.get(name.as_str()) else {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "record decode received result column {name:?} that \
                     matches no projected field.",
                )));
            };
            let value = match field_decode.agg {
                _ if field_decode.present => decode_presence(&name, value)?,
                Some(func) => {
                    decode_aggregate_value(func, value, field_decode.plan, field_decode.column)
                }
                None => {
                    crate::codec::decode_engine_value(value, field_decode.plan, field_decode.column)
                }
            };
            decoded_fields.push((name, value));
        }
        // Projected records carry no persistence identity: no PK extraction.
        parsed.push((None, decoded_fields));
    }
    Ok(parsed)
}

/// Build a record plan's hydration converters, keyed by OUTPUT field name
/// (#293).
///
/// Each plain field's converter (the enum class of an enum-typed source
/// column, the secret wrapper of a secret one) resolves through the source's
/// OWNING model — the root class for root fields, the hop table's class (from
/// `hop_classes`) for traversed ones — so hydration converts exactly the
/// values full hydration of that model would, under the record's output
/// names. Aggregate fields never carry one: enum sources are rejected at
/// build time and `count` decodes to a plain int (#294), so no aggregate
/// output is converted.
///
/// # Errors
/// `PyValueError` when a traversed field's path has no join-plan table or its
/// table is missing from `hop_classes` (the Python builder always passes
/// every traversed path's hop classes — defense-in-depth).
fn record_field_converters_for<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
    fields: &[ProjectedField],
    hop_classes: Option<&Py<pyo3::types::PyDict>>,
    join_plan: &JoinPlan,
) -> PyResult<crate::hydration::FieldConverters<'py>> {
    let root_converters = crate::hydration::field_converters_for(py, cls)?;
    let mut hop_converters: HashMap<String, crate::hydration::FieldConverters<'py>> =
        HashMap::new();
    let mut out = crate::hydration::FieldConverters::new();
    for field in fields {
        let ProjectedSource::Column { column, path } = &field.source else {
            continue;
        };
        let source_converters = if path.is_empty() {
            &root_converters
        } else {
            let table = join_plan.prefix_table.get(path).ok_or_else(|| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "record field {:?} traverses relation path {:?} with no \
                     join-plan table entry.",
                    field.name, path
                ))
            })?;
            if !hop_converters.contains_key(table) {
                let hop_cls = hop_classes
                    .and_then(|classes| classes.bind(py).get_item(table.as_str()).ok().flatten())
                    .ok_or_else(|| {
                        pyo3::exceptions::PyValueError::new_err(format!(
                            "record field {:?} decodes through table {table:?} \
                             but hop_classes has no model class for it.",
                            field.name
                        ))
                    })?;
                hop_converters.insert(
                    table.clone(),
                    crate::hydration::field_converters_for(py, &hop_cls)?,
                );
            }
            &hop_converters[table]
        };
        if let Some(converter) = source_converters.get(column) {
            out.insert(field.name.clone(), converter.clone());
        }
    }
    Ok(out)
}

/// One included hop of an `instances` plan, resolved against the query's
/// [`JoinPlan`] and the hop table's registration (#286).
///
/// Hops are ordered parent-before-child (each path's prefixes are walked in
/// order and deduped across paths), so the graph hydrator can attach every
/// hop to an already-materialized parent in one forward pass.
struct IncludeHop {
    /// Full relation path from the root model to this hop.
    path: Vec<String>,
    /// The relation field name loaded on the parent (the path's last hop).
    relation: String,
    /// The parent's relation path (`[]` = the root instance).
    parent_path: Vec<String>,
    /// The hop's JOIN alias; its SELECT columns are aliased `{alias}__{col}`.
    alias: String,
    /// The hop's physical table.
    table: String,
    /// The hop model's registration: codec plan (per-hop decode uses the hop
    /// model's own plan, never the root's), ordered column list, PK metadata.
    registration: Arc<crate::state::RegisteredModel>,
}

/// The aliased output-column name of one hop column in the widened SELECT.
///
/// `__` cannot collide with the root's unaliased columns in practice (join
/// aliases are internal `j{i}_{relation}` names); the decode side partitions
/// result columns by these exact strings, so render and decode cannot drift.
fn include_column_alias(hop_alias: &str, column: &str) -> String {
    format!("{hop_alias}__{column}")
}

/// Resolve an `instances` plan's paths into ordered [`IncludeHop`]s (#286).
///
/// # Errors
/// `PyValueError` when a path's prefix has no join-plan entry (cannot happen
/// with a [`QueryPlan::build_join_plan`]-built plan — defense in depth), no
/// registration (resolve each rendered join's table registration first), or
/// the hop model has no primary key (loading runs the identity protocol
/// per hop, which needs one; Python validates this at build time too).
fn resolve_include_hops(
    paths: &[Vec<QueryJoinHop>],
    join_plan: &JoinPlan,
    plan: &QueryPlan,
) -> PyResult<Vec<IncludeHop>> {
    let mut hops: Vec<IncludeHop> = Vec::new();
    let mut seen: HashSet<Vec<String>> = HashSet::new();
    for path in paths {
        let mut prefix: Vec<String> = Vec::new();
        for hop in path {
            let parent_path = prefix.clone();
            prefix.push(hop.relation.clone());
            if !seen.insert(prefix.clone()) {
                continue;
            }
            let alias = join_plan.prefix_alias.get(&prefix).ok_or_else(|| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "include path {prefix:?} has no join-plan entry; the \
                     instances edge union must render every included edge"
                ))
            })?;
            let table = join_plan.prefix_table.get(&prefix).ok_or_else(|| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "include path {prefix:?} has no join-plan table; the \
                     instances edge union must render every included edge"
                ))
            })?;
            let registration = plan.hop_registrations.get(table).cloned().ok_or_else(|| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "included table {table:?} (path {prefix:?}) has no \
                     registration; resolve every hop's bind context before \
                     hydrating the graph"
                ))
            })?;
            if registration.meta.pk_col.is_none() {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "included table {table:?} (path {prefix:?}) has no primary \
                     key; loading runs the identity protocol per hop and \
                     requires one"
                )));
            }
            hops.push(IncludeHop {
                path: prefix.clone(),
                relation: hop.relation.clone(),
                parent_path,
                alias: alias.clone(),
                table: table.clone(),
                registration,
            });
        }
    }
    Ok(hops)
}

/// Widen an instances SELECT with every included hop's complete, aliased
/// column list (#286): `<alias>.<col> AS "<alias>__<col>"` per column, in the
/// hop's declaration order. Aliasing is what keeps a hop column from
/// colliding with a same-named root (or sibling-hop) column in the result
/// set — the reason `SELECT root.*, hop.*` cannot work here.
fn apply_include_select_list(select: &mut SelectStatement, hops: &[IncludeHop]) {
    for hop in hops {
        for column in &hop.registration.column_names {
            select.expr_as(
                Expr::col((Alias::new(&hop.alias), Alias::new(column.as_str()))),
                Alias::new(include_column_alias(&hop.alias, column)),
            );
        }
    }
}

/// Decode instances-plan rows: each [`EngineRow`] is partitioned into the
/// root's columns (unaliased) and one column slice per included hop (by the
/// exact `{alias}__{col}` names the widened SELECT rendered), then every
/// slice is decoded against its OWN model's codec plan — root via the root
/// plan, each hop via the hop registration's plan (#286).
///
/// Returns one `(root, hop_rows)` pair per input row; `hop_rows` aligns with
/// `hops` by index. A hop whose row the LEFT join did not match decodes to a
/// `(None, all-NULL fields)` parsed row — the graph hydrator turns that into
/// a loaded `None` when the FK is NULL, and an unloaded instance holding
/// the key when it is not (the row is gone or row security hides it).
fn instances_rows_to_parsed_data(
    rows: Vec<EngineRow>,
    root: &crate::state::RegisteredModel,
    root_pk: Option<&str>,
    hops: &[IncludeHop],
) -> Vec<(ParsedRow, Vec<ParsedRow>)> {
    let mut aliased: HashMap<String, (usize, String)> = HashMap::new();
    for (i, hop) in hops.iter().enumerate() {
        for column in &hop.registration.column_names {
            aliased.insert(
                include_column_alias(&hop.alias, column),
                (i, column.clone()),
            );
        }
    }
    rows.into_iter()
        .map(|row| {
            let mut root_values: Vec<(String, EngineValue)> = Vec::new();
            let mut hop_values: Vec<Vec<(String, EngineValue)>> =
                (0..hops.len()).map(|_| Vec::new()).collect();
            for (name, value) in row.values {
                match aliased.get(&name) {
                    Some((i, column)) => hop_values[*i].push((column.clone(), value)),
                    None => root_values.push((name, value)),
                }
            }
            let root_parsed =
                crate::codec::typed_row_values_to_parsed(root_values, &root.codec_plan, root_pk);
            let hop_parsed = hops
                .iter()
                .zip(hop_values)
                .map(|(hop, values)| {
                    crate::codec::typed_row_values_to_parsed(
                        values,
                        &hop.registration.codec_plan,
                        hop.registration.meta.pk_col.as_deref(),
                    )
                })
                .collect();
            (root_parsed, hop_parsed)
        })
        .collect()
}

/// Materialize one model row through the full identity-map protocol (FF-D):
/// map hit → refresh in place + reuse; miss → hydrate + insert. Sessionless
/// (or identity map disabled) always hydrates a fresh instance — no
/// query-local dedup (ADR-0008). The factored seam behind both the root
/// result loop and the per-hop graph hydration (#286); `fields` must be a
/// FULL row decode (the `refresh_model_instance` precondition — every caller
/// here selects complete rows).
#[allow(clippy::too_many_arguments)]
fn materialize_model_row<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
    connection_name: &str,
    model_identity: &str,
    session_id: Option<&str>,
    use_identity_map: bool,
    row_pk_val: Option<String>,
    fields: Vec<(String, crate::state::RustValue)>,
    py_col_names: &HashMap<String, Py<pyo3::types::PyString>>,
    converters: &crate::hydration::FieldConverters<'py>,
    row_plan: Option<&crate::hydration::RowPlan<'py>>, // [DEBUG-1221] idea b
) -> PyResult<Bound<'py, PyAny>> {
    if use_identity_map
        && let Some(ref pk_val) = row_pk_val
        && let Some(existing_obj) = identity_map_get(
            py,
            session_id,
            &(
                connection_name.to_string(),
                model_identity.to_string(),
                pk_val.clone(),
            ),
        )?
    {
        let existing = existing_obj.bind(py).clone();
        crate::hydration::refresh_model_instance(
            py,
            cls,
            &existing,
            fields,
            py_col_names,
            converters,
        )?;
        return Ok(existing);
    }

    let instance = match row_plan {
        Some(plan) => crate::hydration::hydrate_model_instance_planned(py, cls, connection_name, fields, plan)?,
        None => crate::hydration::hydrate_model_instance(
            py,
            cls,
            connection_name,
            fields,
            py_col_names,
            converters,
        )?,
    };

    if use_identity_map && let Some(pk_val) = row_pk_val {
        identity_map_insert(
            py,
            session_id,
            (
                connection_name.to_string(),
                model_identity.to_string(),
                pk_val,
            ),
            &instance,
        )?;
    }

    Ok(instance)
}

/// Enforce the v14 verb contract for paging-key presence (#393/#395).
fn validate_paging_shape(plan: &QueryPlan, operation: &str) -> PyResult<()> {
    match operation {
        "update" | "delete"
            if plan.limit.is_some()
                || plan.offset.is_some()
                || plan.after.is_some()
                || plan.before.is_some() =>
        {
            Err(pyo3::exceptions::PyValueError::new_err(format!(
                "{operation} QueryIR must omit limit/offset/after/before keys"
            )))
        }
        "fetch" | "count" if plan.limit.is_none() || plan.offset.is_none() => {
            Err(pyo3::exceptions::PyValueError::new_err(format!(
                "{operation} QueryIR must carry limit/offset keys (null when unset)"
            )))
        }
        "count" if plan.after.is_some() || plan.before.is_some() => {
            Err(pyo3::exceptions::PyValueError::new_err(
                "count QueryIR must omit after/before keys (paging is dropped)".to_string(),
            ))
        }
        "fetch" if plan.after.is_some() && plan.before.is_some() => {
            Err(pyo3::exceptions::PyValueError::new_err(
                "after cannot be combined with before: a query has one start".to_string(),
            ))
        }
        "fetch"
            if (plan.after.is_some() || plan.before.is_some())
                && plan.offset.flatten().is_some() =>
        {
            Err(pyo3::exceptions::PyValueError::new_err(
                "after/before cannot be combined with offset: a query has one start".to_string(),
            ))
        }
        "update" | "delete" | "fetch" | "count" => Ok(()),
        _ => Err(pyo3::exceptions::PyValueError::new_err(format!(
            "unknown QueryIR operation {operation:?}"
        ))),
    }
}

/// Enforce the verb-specific QueryIR SET shape at the Rust trust boundary.
fn validate_set_shape(plan: &QueryPlan, operation: &str) -> PyResult<()> {
    if operation != "update" {
        if !plan.set_assignments.is_empty() {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "{operation} QueryIR must carry an empty SET section"
            )));
        }
        return Ok(());
    }

    if plan.set_assignments.is_empty() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "update QueryIR must carry at least one SET assignment",
        ));
    }

    let mut columns = HashSet::with_capacity(plan.set_assignments.len());
    for assignment in &plan.set_assignments {
        if !columns.insert(assignment.column.as_str()) {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "update QueryIR carries duplicate SET assignment for column {:?}",
                assignment.column
            )));
        }
    }
    Ok(())
}

/// Persistence strategy for `save_record` (FF-A A3/A4).
///
/// `Insert` renders a plain INSERT — a duplicate primary key or unique value
/// surfaces as a database error (mapped to `UniqueViolationError`). `Upsert`
/// renders `INSERT ... ON CONFLICT (pk) DO UPDATE` and is only reachable from
/// the explicit upsert surface (`Model.upsert()` / `save(on_conflict="update")`).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum SaveMode {
    Insert,
    Upsert,
}

fn parse_save_mode(mode: &str) -> PyResult<SaveMode> {
    match mode {
        "insert" => Ok(SaveMode::Insert),
        "upsert" => Ok(SaveMode::Upsert),
        other => Err(pyo3::exceptions::PyValueError::new_err(format!(
            "save_record mode must be 'insert' or 'upsert', got {other:?}"
        ))),
    }
}

/// Map SeaQuery `Value` variants to `EngineBindValue`.
///
/// Typed `None` variants are preserved as `Null(NullKind::T)` so the bind
/// layer can emit a parameter with the correct OID on backends that perform
/// strict type validation (notably PostgreSQL). Any unmapped variant -- new
/// SeaQuery variants, feature-gated types we don't yet handle -- falls
/// through to `Null(NullKind::Untyped)`. The fallback is locked in by
/// `engine_bind_tests::falls_back_to_untyped_for_unmapped_variant`.
fn engine_bind_values_from_sea(values: &[SeaValue]) -> Vec<EngineBindValue> {
    values
        .iter()
        .map(|val| match val {
            SeaValue::Bool(Some(b)) => EngineBindValue::Bool(*b),
            SeaValue::TinyInt(Some(i)) => EngineBindValue::I64(*i as i64),
            SeaValue::SmallInt(Some(i)) => EngineBindValue::I64(*i as i64),
            SeaValue::Int(Some(i)) => EngineBindValue::I64(*i as i64),
            SeaValue::BigInt(Some(i)) => EngineBindValue::I64(*i),
            SeaValue::BigUnsigned(Some(i)) => EngineBindValue::I64(*i as i64),
            SeaValue::Float(Some(f)) => EngineBindValue::F64(*f as f64),
            SeaValue::Double(Some(f)) => EngineBindValue::F64(*f),
            SeaValue::String(Some(s)) => EngineBindValue::String(s.as_ref().clone()),
            SeaValue::Char(Some(c)) => EngineBindValue::String(c.to_string()),
            SeaValue::Bytes(Some(b)) => EngineBindValue::Bytes(b.as_ref().clone()),
            // Critical: without this arm, `Value::Uuid(Some(_))` falls through
            // to the `_ => Null(Untyped)` catch-all and silently becomes a
            // text-typed null bind on the wire. PG then rejects with
            // "column ... is of type uuid but expression is of type text".
            SeaValue::Uuid(Some(u)) => EngineBindValue::Uuid(**u),
            SeaValue::Bool(None) => EngineBindValue::Null(NullKind::Bool),
            SeaValue::TinyInt(None)
            | SeaValue::SmallInt(None)
            | SeaValue::Int(None)
            | SeaValue::BigInt(None)
            | SeaValue::BigUnsigned(None) => EngineBindValue::Null(NullKind::I64),
            SeaValue::Float(None) | SeaValue::Double(None) => EngineBindValue::Null(NullKind::F64),
            SeaValue::String(None) | SeaValue::Char(None) => {
                EngineBindValue::Null(NullKind::String)
            }
            SeaValue::Bytes(None) => EngineBindValue::Null(NullKind::Bytes),
            SeaValue::Uuid(None) => EngineBindValue::Null(NullKind::Uuid),
            _ => EngineBindValue::Null(NullKind::Untyped),
        })
        .collect()
}

/// One statement as an operation builds it: the SQL and its binds in
/// placeholder order. What an executing entry sends and its rendering twin
/// returns, from the same `build_*` function.
#[derive(Debug, Clone, PartialEq)]
struct BuiltStatement {
    sql: String,
    binds: Vec<EngineBindValue>,
}

impl BuiltStatement {
    fn from_sea(sql: String, values: &sea_query::Values) -> Self {
        Self {
            sql,
            binds: engine_bind_values_from_sea(&values.0),
        }
    }
}

/// The statement-log context an operation entry opens (ADR-0057), or `None`
/// when `ferro.sql` is not enabled for `DEBUG`. This is the operation's one
/// read of the switch, made while the entry holds the GIL; `secret_values`
/// is called only when the log is on, so an operation with the log off
/// builds no secret-value set and, when Python hands its values over as a
/// lazy iterable, collects none.
///
/// # Errors
/// The `PyErr` from asking the logger, or from `secret_values`.
fn operation_log<F>(
    py: Python<'_>,
    operation: &'static str,
    connection: &str,
    secret_values: F,
) -> PyResult<Option<crate::sql_log::StatementContext>>
where
    F: FnOnce(Python<'_>) -> PyResult<SecretValues>,
{
    if !crate::sql_log::enabled(py)? {
        return Ok(None);
    }
    let mut context = crate::sql_log::StatementContext::new(operation, connection);
    context.secret_values = std::sync::Arc::new(secret_values(py)?);
    Ok(Some(context))
}

/// No secret values: an operation that binds none (a primary key, link ids,
/// transaction control).
fn no_secrets(_py: Python<'_>) -> PyResult<SecretValues> {
    Ok(SecretValues::default())
}

/// Add to `out` the secret values Python collected (any iterable, `None` for
/// none), each through the conversion a raw bind takes (a secret is a `str`
/// or `bytes`). Iterating is what runs a lazy Python collector.
fn secret_binds_from_py(values: Option<&Bound<'_, PyAny>>, out: &mut SecretValues) -> PyResult<()> {
    if let Some(values) = values {
        for value in values.try_iter()? {
            out.insert(python_to_engine_bind_value(&value?)?);
        }
    }
    Ok(())
}

/// The secret-value set Python handed over, and nothing else: a raw
/// statement, whose binds no column names.
fn python_secret_values(values: Option<&Bound<'_, PyAny>>) -> PyResult<SecretValues> {
    let mut out = SecretValues::default();
    secret_binds_from_py(values, &mut out)?;
    Ok(out)
}

/// The model classes the Python registry holds, keyed by identity.
fn registered_model_classes(py: Python<'_>) -> PyResult<Bound<'_, pyo3::types::PyDict>> {
    Ok(py
        .import("ferro.registry")?
        .getattr("REGISTRY")?
        .call_method0("models")?
        .cast_into::<pyo3::types::PyDict>()?)
}

/// The model class registered under `identity`.
///
/// # Errors
/// `PyRuntimeError` when no model is registered under `identity`.
fn model_class_for<'py>(py: Python<'py>, identity: &str) -> PyResult<Bound<'py, PyAny>> {
    registered_model_classes(py)?
        .get_item(identity)?
        .ok_or_else(|| {
            pyo3::exceptions::PyRuntimeError::new_err(format!(
                "No model class is registered as '{identity}'"
            ))
        })
}

/// The model class whose table is `table`.
///
/// # Errors
/// `PyRuntimeError` when no registered model owns the table.
fn model_class_for_table<'py>(py: Python<'py>, table: &str) -> PyResult<Bound<'py, PyAny>> {
    for (identity, cls) in registered_model_classes(py)?.iter() {
        let identity = identity.extract::<String>()?;
        if crate::state::registered_model(&identity).is_ok_and(|model| model.table_name == table) {
            return Ok(cls);
        }
    }
    Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
        "No registered model owns table '{table}'"
    )))
}

/// The secret columns of each table a query touches, read once per table
/// from its model class's converter registry.
struct SecretColumns<'py> {
    py: Python<'py>,
    by_table: HashMap<String, HashSet<String>>,
}

impl<'py> SecretColumns<'py> {
    fn new(py: Python<'py>, root_table: &str, root_cls: &Bound<'py, PyAny>) -> PyResult<Self> {
        let mut by_table = HashMap::new();
        by_table.insert(
            root_table.to_string(),
            crate::sql_log::secret_columns_for(py, root_cls)?,
        );
        Ok(Self { py, by_table })
    }

    fn contains(&mut self, table: &str, column: &str) -> PyResult<bool> {
        if let Some(columns) = self.by_table.get(table) {
            return Ok(columns.contains(column));
        }
        let cls = model_class_for_table(self.py, table)?;
        let columns = crate::sql_log::secret_columns_for(self.py, &cls)?;
        let found = columns.contains(column);
        self.by_table.insert(table.to_string(), columns);
        Ok(found)
    }
}

/// The table a leaf's relation `path` reaches from `scope_table` through
/// `joins`: the path's last hop's table.
///
/// # Errors
/// `PyValueError` when no join carries the path.
fn table_for_path(
    scope_table: &str,
    joins: &[ferro_schema_ir::QueryJoin],
    path: &[String],
) -> PyResult<String> {
    let Some(last) = path.len().checked_sub(1) else {
        return Ok(scope_table.to_string());
    };
    joins
        .iter()
        .find(|join| {
            join.path.len() > last
                && join
                    .path
                    .iter()
                    .zip(path)
                    .all(|(hop, name)| &hop.relation == name)
        })
        .and_then(|join| join.path.get(last))
        .map(|hop| hop.to_table.clone())
        .ok_or_else(|| {
            pyo3::exceptions::PyValueError::new_err(format!(
                "relation path {path:?} has no matching join entry"
            ))
        })
}

fn collect_secret_leaf_binds(
    node: &ferro_schema_ir::QueryNode,
    scope_table: &str,
    joins: &[ferro_schema_ir::QueryJoin],
    secret: &mut SecretColumns<'_>,
    out: &mut SecretValues,
) -> PyResult<()> {
    use ferro_schema_ir::QueryNode;
    match node {
        QueryNode::Leaf {
            column,
            value,
            path,
            ..
        } => {
            let table = table_for_path(scope_table, joins, path)?;
            if secret.contains(&table, column)? {
                crate::sql_log::literal_secret_binds(&value.kind, &value.value, out);
            }
        }
        QueryNode::Compound { left, right, .. } => {
            collect_secret_leaf_binds(left, scope_table, joins, secret, out)?;
            collect_secret_leaf_binds(right, scope_table, joins, secret, out)?;
        }
        QueryNode::Not { child } => {
            collect_secret_leaf_binds(child, scope_table, joins, secret, out)?;
        }
        QueryNode::Exists {
            hops,
            where_clause,
            joins: inner_joins,
        } => {
            if let Some(target) = hops.last() {
                for inner in where_clause {
                    collect_secret_leaf_binds(inner, &target.to_table, inner_joins, secret, out)?;
                }
            }
        }
    }
    Ok(())
}

/// Add to `out` the values a query binds to secret columns: every
/// predicate literal compared against a column whose field the model (or a
/// traversed hop's model) declares `SecretStr` / `SecretBytes`, every
/// literal `SET` of one, and every keyset position (`after` / `before`)
/// value bound against a secret order key, root or traversed. A `SET`
/// expression (`+`, `-`, `merge`) never targets a secret column: it takes a
/// numeric or JSON column only.
///
/// # Errors
/// The `PyErr` from resolving a hop's model class or reading its converter
/// registry; `PyValueError` for a relation path with no join entry.
fn plan_secret_values(
    py: Python<'_>,
    root_cls: &Bound<'_, PyAny>,
    plan: &QueryPlan,
    out: &mut SecretValues,
) -> PyResult<()> {
    let identity = crate::state::model_identity(root_cls)?;
    let root_table = crate::state::registered_model(&identity)?
        .table_name
        .clone();
    let mut secret = SecretColumns::new(py, &root_table, root_cls)?;
    for node in &plan.where_clause {
        collect_secret_leaf_binds(node, &root_table, &plan.joins, &mut secret, out)?;
    }
    for assignment in &plan.set_assignments {
        if let QueryValueExpr::Literal { value } = &assignment.value
            && secret.contains(&root_table, &assignment.column)?
        {
            crate::sql_log::literal_secret_binds(&value.kind, &value.value, out);
        }
    }
    for position in [&plan.after, &plan.before].into_iter().flatten() {
        for (order, value) in plan.order_by.iter().zip(position) {
            let table = table_for_path(&root_table, &plan.joins, &order.path)?;
            if secret.contains(&table, &order.column)? {
                crate::sql_log::literal_secret_binds(&value.kind, &value.value, out);
            }
        }
    }
    Ok(())
}

/// The secret-value set of one query terminal, the same for the call and
/// its `.sql()`: the secret-typed literals Python collected as it compiled
/// (`python_collected`), and every value the plan binds to a secret column.
///
/// # Errors
/// As [`plan_secret_values`], and the `PyErr` from converting a value Python
/// collected.
fn query_secret_values(
    py: Python<'_>,
    name: &str,
    plan: &QueryPlan,
    python_collected: Option<&Bound<'_, PyAny>>,
) -> PyResult<SecretValues> {
    let mut out = SecretValues::default();
    secret_binds_from_py(python_collected, &mut out)?;
    plan_secret_values(py, &model_class_for(py, name)?, plan, &mut out)?;
    Ok(out)
}

/// The secret-value set of a write of `rows` to `identity`'s model: the
/// secret values Python collected from the instances (`python_collected`),
/// and every value a row binds to a secret column. Both name the same
/// values for a declared secret field; the set holds each once.
///
/// # Errors
/// The `PyErr` from resolving the model class, reading its converter
/// registry, or converting a value.
fn payload_secret_values(
    py: Python<'_>,
    identity: &str,
    rows: &[Bound<'_, pyo3::types::PyDict>],
    python_collected: Option<&Bound<'_, PyAny>>,
) -> PyResult<SecretValues> {
    let mut out = SecretValues::default();
    secret_binds_from_py(python_collected, &mut out)?;
    let cls = model_class_for(py, identity)?;
    let columns = crate::sql_log::secret_columns_for(py, &cls)?;
    for row in rows {
        for column in &columns {
            if let Some(value) = row.get_item(column)?
                && !value.is_none()
            {
                out.insert(python_to_engine_bind_value(&value)?);
            }
        }
    }
    Ok(out)
}

/// One execution route for an operation: a transaction's dedicated
/// connection, or the routed engine's pool (FF-G G2).
///
/// Replaces the per-site `match tx_conn { Some(..) => .., None => .. }`
/// mirror arms. Each method holds the transaction mutex for exactly one
/// engine call — the same guard scope as the arms it replaces — so a query
/// can never migrate off its transaction. Methods return raw `sqlx::Error`;
/// call sites keep their own `map_db_error` context labels.
///
/// The connection comes from the operation's [`OperationScope`], which is the
/// one place that decides whether it belongs to the user's `transaction()`
/// block, to an implicit transaction opened for a settings-bearing session, or
/// to nobody (the pool).
#[derive(Clone, Copy)]
enum Executor<'a> {
    /// A live transaction's dedicated connection — the ambient
    /// `transaction()`'s, or the one the operation opened for itself.
    Tx(&'a ConnectionSlot),
    /// The routed engine's pool.
    Pool(&'a EngineHandle),
}

impl<'a> Executor<'a> {
    fn new(tx_conn: Option<&'a ConnectionSlot>, engine: &'a EngineHandle) -> Self {
        match tx_conn {
            Some(tx) => Executor::Tx(tx),
            None => Executor::Pool(engine),
        }
    }

    async fn fetch_all(
        &self,
        sql: &str,
        binds: &[EngineBindValue],
    ) -> Result<Vec<EngineRow>, sqlx::Error> {
        match self {
            Executor::Tx(tx) => {
                let mut guard = tx.lock().await;
                guard.live()?.fetch_all_sql_with_binds(sql, binds).await
            }
            Executor::Pool(engine) => engine.fetch_all_sql_with_binds(sql, binds).await,
        }
    }

    async fn execute(&self, sql: &str, binds: &[EngineBindValue]) -> Result<u64, sqlx::Error> {
        match self {
            Executor::Tx(tx) => {
                let mut guard = tx.lock().await;
                guard.live()?.execute_sql_with_binds(sql, binds).await
            }
            Executor::Pool(engine) => engine.execute_sql_with_binds(sql, binds).await,
        }
    }

    #[cfg(test)]
    async fn execute_result(
        &self,
        sql: &str,
        binds: &[EngineBindValue],
    ) -> Result<crate::backend::EngineExecuteResult, sqlx::Error> {
        match self {
            Executor::Tx(tx) => {
                let mut guard = tx.lock().await;
                guard
                    .live()?
                    .execute_sql_with_binds_result(sql, binds)
                    .await
            }
            Executor::Pool(engine) => engine.execute_sql_with_binds_result(sql, binds).await,
        }
    }
}

async fn execute_statement_with_optional_tx(
    engine: &EngineHandle,
    tx_conn: Option<&ConnectionSlot>,
    sql: &str,
    bind_values: &[SeaValue],
) -> Result<u64, sqlx::Error> {
    let engine_bind_values = engine_bind_values_from_sea(bind_values);
    Executor::new(tx_conn, engine)
        .execute(sql, &engine_bind_values)
        .await
}

async fn execute_transaction_sql(
    tx_conn: &TransactionConnection,
    sql: &str,
) -> Result<u64, sqlx::Error> {
    let mut guard = tx_conn.lock().await;
    guard.live()?.execute_sql(sql).await
}

#[cfg(test)]
fn engine_value_to_rust_value(
    value: EngineValue,
    schema: &serde_json::Value,
    col_name: &str,
) -> crate::state::RustValue {
    let columns = crate::schema::infer_test_schema_columns(schema);
    let plan = crate::codec_plan::ModelCodecPlan::compile_from_columns(&columns)
        .expect("test schema columns should compile");
    crate::codec::decode_engine_value(value, &plan, col_name)
}

/// One parsed row: the primary-key value (when present) plus all column values.
type ParsedRow = crate::codec::ParsedRow;

fn typed_rows_to_parsed_data(
    rows: Vec<EngineRow>,
    model: &crate::state::RegisteredModel,
    pk_col: Option<&str>,
) -> Vec<ParsedRow> {
    crate::codec::typed_rows_to_parsed_data(rows, &model.codec_plan, pk_col)
}

fn engine_row_string(row: &EngineRow, column_name: &str) -> Option<String> {
    row.values
        .iter()
        .find(|(name, _)| name == column_name)
        .and_then(|(_, value)| match value {
            EngineValue::String(value) => Some(value.clone()),
            EngineValue::I64(value) => Some(value.to_string()),
            EngineValue::Uuid(value) => Some(value.hyphenated().to_string()),
            _ => None,
        })
}

/// Convert an [`EngineRow`] into a Python `dict[str, Any]` of wire-close primitives.
///
/// Used by the raw-SQL `fetch_all` / `fetch_one` paths. UUIDs, datetimes, JSON,
/// and decimals come out as **strings** — there is no schema-driven decoding here.
/// If callers want typed rows, they should use the ORM.
fn engine_row_to_pydict<'py>(
    py: Python<'py>,
    row: EngineRow,
) -> PyResult<Bound<'py, pyo3::types::PyDict>> {
    use pyo3::IntoPyObjectExt;
    use pyo3::types::{PyBytes, PyDict};

    let dict = PyDict::new(py);
    for (col_name, value) in row.values {
        let py_val: Bound<'py, PyAny> = match value {
            EngineValue::Null => py.None().into_bound(py),
            EngineValue::Bool(b) => b.into_py_any(py)?.into_bound(py),
            EngineValue::I64(i) => i.into_py_any(py)?.into_bound(py),
            EngineValue::F64(f) => f.into_py_any(py)?.into_bound(py),
            EngineValue::String(s) => s.into_py_any(py)?.into_bound(py),
            EngineValue::Bytes(b) => PyBytes::new(py, &b).into_any(),
            // Typed Postgres wire values keep the documented raw contract:
            // rich types come out as their canonical strings. (Before FF-C C3
            // these decoded as None on Postgres — the generic ladder had no
            // arm for them.)
            EngineValue::Uuid(u) => u.hyphenated().to_string().into_py_any(py)?.into_bound(py),
            EngineValue::TimestampTz(dt) => dt
                .to_rfc3339_opts(chrono::SecondsFormat::Micros, false)
                .into_py_any(py)?
                .into_bound(py),
            EngineValue::Timestamp(dt) => dt
                .format("%Y-%m-%dT%H:%M:%S%.6f")
                .to_string()
                .into_py_any(py)?
                .into_bound(py),
            EngineValue::Date(d) => d.to_string().into_py_any(py)?.into_bound(py),
            EngineValue::Time(t) => t
                .format("%H:%M:%S%.6f")
                .to_string()
                .into_py_any(py)?
                .into_bound(py),
            EngineValue::Decimal(s) => s.into_py_any(py)?.into_bound(py),
            EngineValue::Json(v) => v.to_string().into_py_any(py)?.into_bound(py),
            // [DEBUG-1221] idea a: keep the raw-SQL text as serde printed it.
            EngineValue::JsonRaw(b) => serde_json::from_slice::<serde_json::Value>(&b)
                .map(|v| v.to_string())
                .unwrap_or_else(|_| String::from_utf8_lossy(&b).into_owned())
                .into_py_any(py)?
                .into_bound(py),
        };
        dict.set_item(col_name, py_val)?;
    }
    Ok(dict)
}

async fn postgres_catalog_rows(
    engine: &EngineHandle,
    exec: Executor<'_>,
    sql: &str,
    table_name: &str,
    label: &str,
) -> PyResult<Vec<EngineRow>> {
    engine.record_catalog_query();
    let values = [EngineBindValue::String(table_name.to_string())];
    crate::sql_log::with_operation(crate::sql_log::CATALOG, exec.fetch_all(sql, &values))
        .await
        .map_err(|e| {
            crate::errors::map_db_error(
                &format!("Failed to inspect {} for '{}'", label, table_name),
                e,
            )
        })
}

macro_rules! sea_query_build_for_backend {
    ($stmt:expr, $backend:expr) => {{
        match $backend {
            crate::state::Dialect::Sqlite => $stmt.build(SqliteQueryBuilder),
            crate::state::Dialect::Postgres => $stmt.build(PostgresQueryBuilder),
        }
    }};
}

/// On Postgres, cast text-like special columns in SELECT output so Python hydration
/// sees the same string representation as SQLite.
/// One combined catalog probe per table per schema epoch.
///
/// Returns the table's [`TableCatalog`] — native enum UDTs, `uuid` columns,
/// and temporal `CAST` targets — from the engine's schema-epoch cache,
/// introspecting `pg_catalog` once on the first operation against the table.
/// `refresh_pool()` (the engine's only epoch boundary; auto-migrate calls it
/// after DDL) invalidates the cache, so steady-state CRUD issues zero
/// catalog round-trips.
///
/// Bind casts must follow DB truth rather than model-declared storage —
/// Postgres has no assignment coercion for typed parameters, so e.g. an
/// Alembic-created native enum on a column the model declares as `str` still
/// needs the `::udt` cast (and an auto-migrate TEXT enum column must not be
/// cast). See the C2 design doc for the probe evidence.
///
/// `typname` doubles as the temporal cast token: `timestamp`, `timestamptz`,
/// and `date` are exactly the strings the bind layer casts to.
async fn postgres_table_catalog(
    table_name: &str,
    engine: &EngineHandle,
    exec: Executor<'_>,
    backend: Dialect,
) -> PyResult<Arc<TableCatalog>> {
    if backend != Dialect::Postgres {
        static EMPTY: std::sync::OnceLock<Arc<TableCatalog>> = std::sync::OnceLock::new();
        return Ok(EMPTY
            .get_or_init(|| Arc::new(TableCatalog::default()))
            .clone());
    }

    if let Some(cached) = engine.cached_table_catalog(table_name) {
        return Ok(cached);
    }

    let sql = r#"
        SELECT a.attname::text AS column_name,
               t.typname::text AS udt_name,
               t.typtype::text AS typtype,
               t.typcategory::text AS typcategory
        FROM pg_attribute a
        JOIN pg_class c ON a.attrelid = c.oid
        JOIN pg_namespace n ON c.relnamespace = n.oid
        JOIN pg_type t ON a.atttypid = t.oid
        WHERE n.nspname = current_schema()
          AND c.relname = $1
          AND a.attnum > 0
          AND NOT a.attisdropped
        "#;

    let mut catalog = TableCatalog::default();
    for row in postgres_catalog_rows(engine, exec, sql, table_name, "table catalog").await? {
        let column_name = engine_row_string(&row, "column_name").unwrap_or_default();
        let udt_name = engine_row_string(&row, "udt_name").unwrap_or_default();
        let typtype = engine_row_string(&row, "typtype").unwrap_or_default();
        let typcategory = engine_row_string(&row, "typcategory").unwrap_or_default();
        if column_name.is_empty() || udt_name.is_empty() {
            continue;
        }
        let class = if udt_name == "bytea" {
            StorageClass::Binary
        } else if typcategory == "S" {
            StorageClass::Text
        } else {
            StorageClass::Other
        };
        if class != StorageClass::Other {
            catalog.storage_class.insert(column_name.clone(), class);
            catalog
                .storage_type
                .insert(column_name.clone(), udt_name.clone());
        }
        if typtype == "e" {
            catalog.enum_udt.insert(column_name, udt_name);
        } else if udt_name == "uuid" {
            catalog.uuid_columns.insert(column_name);
        } else if matches!(udt_name.as_str(), "timestamp" | "timestamptz" | "date") {
            catalog.ts_cast.insert(column_name, udt_name);
        }
    }

    let catalog = Arc::new(catalog);
    engine.store_table_catalog(table_name, catalog.clone());
    Ok(catalog)
}

/// The live storage class (text or bytes) a declared codec cannot cross.
///
/// Postgres coerces a `bytea` bind into a `varchar` column through the type's
/// I/O functions and stores its hex text, so a column the model declares
/// binary over a live text column (a 0.25 `SecretBytes` column), or the
/// reverse, would corrupt the value with no error. The operation refuses
/// instead, naming the migration that fixes the column.
///
/// # Errors
/// `DataError` for the first of `columns` whose declared and live classes
/// are the text/bytes pair.
fn refuse_storage_mismatch<'a>(
    model: &crate::state::RegisteredModel,
    catalog: &TableCatalog,
    columns: impl IntoIterator<Item = &'a str>,
) -> PyResult<()> {
    use crate::codec_plan::ColumnCodec;
    for column in columns {
        let Some(&live) = catalog.storage_class.get(column) else {
            continue;
        };
        let declared = match model.codec_plan.codec(column) {
            Some(ColumnCodec::Bytes) => StorageClass::Binary,
            Some(ColumnCodec::Str) => StorageClass::Text,
            _ => continue,
        };
        if declared == live {
            continue;
        }
        let declared_type = model
            .codec_plan
            .entry(column)
            .map_or("", |entry| entry.db_type.as_str());
        let live_type = catalog.storage_type.get(column).map_or("", String::as_str);
        let label = crate::state::model_label_for_table(&model.table_name);
        return Err(crate::errors::data_error(&format!(
            "{label}.{column} is declared {declared_type} but the live column is {live_type}; \
             Ferro will not write bytes into a text column (or read text as bytes). \
             Change the column's type with a migration (ferro migrate new) or connect with \
             migrate_updates=True."
        )));
    }
    Ok(())
}

/// Build a SeaQuery expression for a column value, preserving type information
/// across NULL and primitive binds so the SQLx layer can emit a parameter with
/// the correct OID on strict-typing backends (notably PostgreSQL).
///
/// `table_name` is used only for error diagnostics (e.g. UUID parse failures).
///
/// Schema-driven null handling: the JSON-`null` arm picks a typed SeaQuery
/// `None` variant from column metadata (JSON type / format /
/// `uuid_columns` / `ts_cast`). Non-null UUID values on Postgres are parsed
/// to `uuid::Uuid` and emitted as `Value::Uuid(Some(...))` -- no
/// `cast_as("uuid")` wrapping. See `docs/solutions/patterns/typed-null-binds.md`.
#[allow(clippy::too_many_arguments)]
fn schema_value_expr(
    model: &crate::state::RegisteredModel,
    table_name: &str,
    col_name: &str,
    value: &serde_json::Value,
    enum_udt: &HashMap<String, String>,
    uuid_columns: &HashSet<String>,
    ts_cast: &HashMap<String, String>,
    backend: Dialect,
) -> PyResult<SimpleExpr> {
    crate::codec::schema_bind_expr(
        &model.codec_plan,
        table_name,
        col_name,
        value,
        enum_udt,
        uuid_columns,
        ts_cast,
        backend,
    )
}

/// A key written to or compared with a join-table column, bound by that
/// column's own storage: the bind `save()` gives a value of the key it
/// references (I-13). `key` is the JSON `canonicalize_wire_scalar` produced.
/// A null key, an owner not saved yet, binds as the column's typed NULL,
/// which no link equals.
fn join_key_expr(
    join: &crate::state::RegisteredModel,
    catalog: &TableCatalog,
    col_name: &str,
    key: &serde_json::Value,
    backend: Dialect,
) -> PyResult<SimpleExpr> {
    schema_value_expr(
        join,
        &join.table_name,
        col_name,
        key,
        &catalog.enum_udt,
        &catalog.uuid_columns,
        &catalog.ts_cast,
        backend,
    )
}

/// The join table's registration and live catalog, which type its key binds.
async fn join_bind_context(
    join_table: &str,
    engine: &EngineHandle,
    exec: Executor<'_>,
    backend: Dialect,
) -> PyResult<(Arc<crate::state::RegisteredModel>, Arc<TableCatalog>)> {
    Ok((
        crate::state::registration_for_table(join_table)?,
        postgres_table_catalog(join_table, engine, exec, backend).await?,
    ))
}

/// Begin a root database transaction or a nested savepoint.
///
/// Root transactions call `BEGIN` on a fresh pool connection. Nested transactions require
/// `parent_tx_id` and issue `SAVEPOINT` on the parent's connection.
///
/// When the route's session carries session settings, the root `BEGIN` is
/// immediately followed by one parameter-bound `set_config` batch (see
/// [`crate::session_settings`]) so every statement in the transaction — nested
/// savepoints included — runs with the session's settings applied.
///
/// Args:
///     route (RouteHandle): Resolved route (FF-D D3); `route.tx_id` is the
///         *parent* transaction for nested savepoints, or `None` to open a
///         root transaction on `route.connection_name`.
///     immediate (bool): A root SQLite transaction opens with `BEGIN
///         IMMEDIATE`, holding the write lock from its first statement (see
///         [`crate::backend::EngineHandle::begin_transaction_connection_with`]).
///         A plain `BEGIN` on Postgres, where it changes nothing; ignored by
///         a nested savepoint, which shares its parent's lock.
///
/// Returns:
///     str: Opaque transaction id for `commit_transaction` / `rollback_transaction`.
///
/// # Errors
/// `PyRuntimeError` when the parent transaction id is unknown, when a
/// settings-bearing session routes a root transaction to a non-Postgres
/// connection, or on BEGIN/SAVEPOINT/settings-batch failure.
#[pyfunction]
#[pyo3(signature = (route, immediate=false))]
pub fn begin_transaction(
    py: Python<'_>,
    route: Py<crate::state::RouteHandle>,
    immediate: bool,
) -> PyResult<Bound<'_, PyAny>> {
    let log = operation_log(
        py,
        crate::sql_log::TRANSACTION,
        &route.get().connection_name,
        no_secrets,
    )?;
    let operation = async move {
        let r = route.get();
        let tx_id = uuid::Uuid::new_v4().to_string();
        // Read before `BEGIN`/`SAVEPOINT`: the block's end, and its
        // registration below, deliver the settings again when they moved
        // after this.
        let mut opened_version =
            crate::session_settings::settings_version_of(r.session_id.as_deref());
        if let Some(parent_tx_id) = r.tx_id.clone() {
            let parent = tx_get(r.session_id.as_deref(), &parent_tx_id)?.ok_or_else(|| {
                pyo3::exceptions::PyRuntimeError::new_err("Parent transaction not found")
            })?;
            let conn = parent.conn.clone();
            let connection_name = parent.connection_name.clone();

            let savepoint_name = format!("sp_{}", tx_id.replace('-', "_"));
            execute_transaction_sql(&conn, &format!("SAVEPOINT {savepoint_name}"))
                .await
                .map_err(|e| crate::errors::map_db_error("Failed to create SAVEPOINT", e))?;

            let mut handle = TransactionHandle::nested(conn, savepoint_name, connection_name);
            handle.settings_version = opened_version;
            handle.immediate = parent.immediate;
            tx_insert(r.session_id.as_deref(), tx_id.clone(), handle)?;
        } else {
            let (connection_name, engine, _, _) = route_engine(r)?;
            let handle = match pinned_session(&engine, r.session_id.as_deref())? {
                // `connection` delivery: the session already owns a
                // connection carrying its settings at database-session
                // scope, so this transaction opens on that very connection
                // and re-applies nothing. The handle shares the pin's slot,
                // so COMMIT/ROLLBACK end the transaction without returning
                // the connection — it stays the session's until close.
                Some(session_id) => {
                    // The claim is taken before `BEGIN` and released when the
                    // handle is dropped by COMMIT/ROLLBACK, so a sibling
                    // task's operation waits for the block instead of landing
                    // inside it.
                    let (pin, hold) = hold_pinned_connection(&engine, &session_id).await?;
                    // Its version is the one read under the settings lock, not
                    // the one read above.
                    opened_version = begin_on_pinned(&pin, &session_id, "Failed to BEGIN").await?;
                    TransactionHandle::on_pinned(pin.shared_slot(), connection_name, hold)
                }
                // Settings delivery (`transaction` mode): the shared seam
                // applies the session's set_config batch before any user
                // statement can run in this transaction. Nested savepoints
                // need nothing — SET LOCAL is transaction-scoped.
                // An immediate SQLite transaction: SQLite carries no session
                // settings, so there is no `set_config` batch to apply.
                None if immediate && engine.backend() == crate::state::Dialect::Sqlite => {
                    let conn = engine
                        .begin_transaction_connection_with(true)
                        .await
                        .map_err(|e| crate::errors::map_db_error("Failed to BEGIN IMMEDIATE", e))?;
                    let mut handle = TransactionHandle::root(conn, connection_name);
                    handle.immediate = true;
                    handle
                }
                None => {
                    let conn = begin_transaction_with_settings(
                        &engine,
                        r.session_id.as_deref(),
                        "Failed to BEGIN",
                    )
                    .await?;
                    TransactionHandle::root(conn, connection_name)
                }
            };
            let mut handle = handle;
            handle.settings_version = opened_version;
            let conn = handle.conn.clone();

            crate::session_settings::registration_delay_for_test().await;
            tx_insert(r.session_id.as_deref(), tx_id.clone(), handle)?;
            // `set_config` delivers only to registered blocks, so one that
            // swapped after this block's settings were read reached every
            // block but this one.
            if let (Some(session_id), Some(version)) = (r.session_id.as_deref(), opened_version)
                && let Err(err) =
                    crate::session_settings::redeliver_settings(session_id, version, &conn).await
            {
                // The block has not reached the caller: end it as a failed
                // settings batch after `BEGIN` does, leaving nothing
                // registered.
                if let Some(handle) = tx_remove(Some(session_id), &tx_id)? {
                    if execute_transaction_sql(&handle.conn, "ROLLBACK")
                        .await
                        .is_err()
                    {
                        discard_connection_slot(&handle.conn);
                    }
                    discard_pinned_transaction(&handle);
                }
                return Err(crate::errors::map_db_error(
                    "Failed to apply session settings",
                    err,
                ));
            }
        }

        Ok(tx_id)
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// The statement-log context of ending transaction `tx_id`: its statements
/// are `transaction` statements on the connection it was opened on. An
/// unknown id opens none (the entry fails before sending anything).
fn transaction_log(
    py: Python<'_>,
    tx_id: &str,
    session_id: Option<&str>,
) -> PyResult<Option<crate::sql_log::StatementContext>> {
    if !crate::sql_log::enabled(py)? {
        return Ok(None);
    }
    Ok(tx_get(session_id, tx_id)?.map(|tx| {
        crate::sql_log::StatementContext::new(crate::sql_log::TRANSACTION, tx.connection_name)
    }))
}

/// Commit a transaction or release a nested savepoint.
///
/// Args:
///     tx_id (str): Id returned by `begin_transaction`.
///     session_id (str | None): Session scope when the transaction was opened.
///
/// Returns:
///     None
///
/// # Errors
/// `PyRuntimeError` when the id is unknown or `COMMIT` / `RELEASE SAVEPOINT` fails.
#[pyfunction]
#[pyo3(signature = (tx_id, session_id=None))]
pub fn commit_transaction(
    py: Python<'_>,
    tx_id: String,
    session_id: Option<String>,
) -> PyResult<Bound<'_, PyAny>> {
    let log = transaction_log(py, &tx_id, session_id.as_deref())?;
    let operation = async move {
        let tx_handle = tx_remove(session_id.as_deref(), &tx_id)?
            .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("Transaction not found"))?;

        let (sql, context) = match &tx_handle.savepoint_name {
            Some(savepoint_name) => (
                format!("RELEASE SAVEPOINT {savepoint_name}"),
                "Failed to RELEASE SAVEPOINT",
            ),
            None => ("COMMIT".to_string(), "Failed to COMMIT"),
        };

        execute_transaction_sql(&tx_handle.conn, &sql)
            .await
            .map_err(|e| {
                discard_pinned_transaction(&tx_handle);
                crate::errors::map_db_error(context, e)
            })?;

        // Postgres answers the `COMMIT` of an aborted block with a rollback,
        // and sqlx does not say which happened.
        redeliver_after_root_block(&tx_handle, session_id.as_deref()).await;
        Ok(())
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Give up on a session's pinned connection when ending a transaction on it
/// failed.
///
/// A pinned connection outlives its transaction — that is the whole point of
/// `connection` settings delivery — so a failed `COMMIT`/`ROLLBACK` is not a
/// local problem here the way it is for a pool connection that is about to be
/// dropped anyway. The connection may be sitting in an aborted or still-open
/// transaction, and everything the session does afterwards, its own close
/// reset included, would fail with it. So it is discarded and the session's
/// next operation pins a fresh one. Transactions on pool connections
/// (`transaction` delivery) keep the behaviour they have always had.
fn discard_pinned_transaction(tx_handle: &TransactionHandle) {
    if tx_handle.pin_hold.is_some() {
        discard_connection_slot(&tx_handle.conn);
    }
}

/// Deliver the session's settings again after a root block on its pinned
/// connection ended, when they moved while it was open: its `ROLLBACK`, or a
/// `COMMIT` of an aborted block, undid what was delivered inside it.
///
/// A failure discards the pin and raises nothing. No statement of the
/// session runs on that connection again, and the session's next operation
/// pins a fresh one with the recorded settings; the block's own outcome
/// stands. Runs while the handle still holds the pin, so a sibling waiting
/// for it finds the pin discarded and pins again. A root block on a pool
/// connection needs nothing: its `SET LOCAL` ended with it, and the next
/// `BEGIN` applies the recorded settings.
async fn redeliver_after_root_block(tx_handle: &TransactionHandle, session_id: Option<&str>) {
    if tx_handle.pin_hold.is_none() {
        return;
    }
    if let (Some(session_id), Some(version)) = (session_id, tx_handle.settings_version)
        && crate::session_settings::redeliver_settings(session_id, version, &tx_handle.conn)
            .await
            .is_err()
    {
        discard_pinned_transaction(tx_handle);
    }
}

/// Return the connection name a transaction was opened on.
///
/// Args:
///     tx_id (str): Active transaction id.
///     session_id (str | None): Session scope when the transaction was opened.
///
/// Returns:
///     str: Registered connection name.
///
/// # Errors
/// `PyRuntimeError` when the transaction id is not found.
#[pyfunction]
#[pyo3(signature = (tx_id, session_id=None))]
pub fn transaction_connection_name(tx_id: String, session_id: Option<String>) -> PyResult<String> {
    tx_get(session_id.as_deref(), &tx_id)?
        .map(|tx| tx.connection_name)
        .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("Transaction not found"))
}

/// Roll back a transaction or nested savepoint and evict the transaction's
/// session-scoped identity map (a session is pinned to one connection, so
/// this is exactly the affected `(connection, session)` scope; sessionless
/// rollbacks have no map to evict).
///
/// Args:
///     tx_id (str): Id returned by `begin_transaction`.
///     session_id (str | None): Session scope when the transaction was opened.
///
/// Returns:
///     None
///
/// # Errors
/// `PyRuntimeError` when the id is unknown or rollback SQL fails.
#[pyfunction]
#[pyo3(signature = (tx_id, session_id=None))]
pub fn rollback_transaction(
    py: Python<'_>,
    tx_id: String,
    session_id: Option<String>,
) -> PyResult<Bound<'_, PyAny>> {
    let log = transaction_log(py, &tx_id, session_id.as_deref())?;
    let operation = async move {
        let tx_handle = tx_remove(session_id.as_deref(), &tx_id)?
            .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("Transaction not found"))?;

        let steps: Vec<(String, &str)> = match &tx_handle.savepoint_name {
            Some(savepoint_name) => vec![
                (
                    format!("ROLLBACK TO SAVEPOINT {savepoint_name}"),
                    "Failed to ROLLBACK TO SAVEPOINT",
                ),
                (
                    format!("RELEASE SAVEPOINT {savepoint_name}"),
                    "Failed to RELEASE SAVEPOINT",
                ),
            ],
            None => vec![("ROLLBACK".to_string(), "Failed to ROLLBACK")],
        };
        for (sql, context) in &steps {
            execute_transaction_sql(&tx_handle.conn, sql)
                .await
                .map_err(|e| {
                    discard_pinned_transaction(&tx_handle);
                    crate::errors::map_db_error(context, e)
                })?;
        }

        // Re-acquire the GIL before accessing identity map (async context has no GIL).
        pyo3::Python::attach(|_py| identity_map_clear(session_id.as_deref()))?;

        if tx_handle.savepoint_name.is_none() {
            redeliver_after_root_block(&tx_handle, session_id.as_deref()).await;
            return Ok(());
        }
        // `ROLLBACK TO SAVEPOINT` undid what was delivered since the
        // savepoint, under either delivery, and the enclosing block runs on.
        // A failure has aborted it, so the exit raises naming that; the
        // root's own end delivers again, since the settings moved after it
        // opened.
        if let (Some(sid), Some(version)) = (session_id.as_deref(), tx_handle.settings_version) {
            crate::session_settings::redeliver_settings(sid, version, &tx_handle.conn)
                .await
                .map_err(|err| crate::session_settings::savepoint_redelivery_error(&err))?;
        }
        Ok(())
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Open a session that pins connection routing and isolates transaction/identity state.
///
/// Args:
///     using (str | None): Connection to bind; defaults to the selected default connection.
///     settings (list[tuple[str, str]] | None): Effective session settings in
///         declaration order — this session's own settings merged over those it
///         inherited from an enclosing session. Python has already validated and
///         merged them (see `ferro.session.Session`). Stored on the session and
///         applied at every Postgres `BEGIN` it opens.
///     declared (list[tuple[str, str]] | None): The subset this session declared
///         itself. Only these are a promise the backend must be able to keep;
///         inherited settings lie inert on a non-Postgres connection so that
///         ordinary multi-database nesting keeps working.
///
/// Returns:
///     tuple[str, str]: `(session_id, connection_name)`.
///
/// # Errors
/// Same routing errors as [`crate::state::connection_for_route`], plus
/// `PyRuntimeError` when `declared` is non-empty and the resolved connection is
/// not Postgres — a tenancy scope the author asked for and the backend cannot
/// apply fails at open rather than silently no-opping.
#[pyfunction]
#[pyo3(signature = (using=None, settings=None, declared=None))]
pub fn open_session(
    using: Option<String>,
    settings: Option<Vec<SessionSetting>>,
    declared: Option<Vec<SessionSetting>>,
) -> PyResult<(String, String)> {
    let (connection_name, engine) = active_connection_for_route(using)?;
    ensure_postgres_for_settings(
        engine.backend(),
        &connection_name,
        &declared.unwrap_or_default(),
    )?;
    let session_id = register_session(settings.unwrap_or_default());
    Ok((session_id, connection_name))
}

/// Close a session after all transactions have exited, releasing the
/// connection it pinned (if it pinned one).
///
/// A session under `transaction` settings delivery holds nothing to release,
/// and this awaits no round trip for it. A session under `connection`
/// delivery holds one pool connection carrying its settings at
/// database-session scope; closing resets **exactly the keys it set** and
/// hands the connection back. Never `RESET ALL`: that would also wipe
/// pool-level state such as the `search_path` Ferro's `after_connect` hook
/// installs, so every later query on that connection would resolve tables in
/// the wrong schema.
///
/// The session leaves the registry *before* the reset is attempted. That
/// ordering is what makes a cancelled close safe: the pin is then owned by
/// this call's own stack, so dropping the future discards the connection
/// rather than stranding one no session can ever reclaim.
///
/// Args:
///     session_id (str): Id returned by `open_session`.
///     connection_name (str): The connection the session is bound to, which
///         names the reset's records in the statement log.
///
/// Returns:
///     None
///
/// # Errors
/// `PyRuntimeError` when transactions are still active, when the session is
/// unknown, or when the reset fails — in which case the session is closed
/// regardless and its connection has been discarded rather than pooled.
#[pyfunction]
#[pyo3(signature = (session_id, connection_name))]
pub fn close_session(
    py: Python<'_>,
    session_id: String,
    connection_name: String,
) -> PyResult<Bound<'_, PyAny>> {
    let log = operation_log(py, crate::sql_log::SETTINGS, &connection_name, no_secrets)?;
    ensure_session_idle_for_close(&session_id)?;
    let session = unregister_session(&session_id).ok_or_else(|| {
        pyo3::exceptions::PyRuntimeError::new_err(format!("Session '{}' is not active", session_id))
    })?;

    let operation = async move {
        let pin = session.pinned.lock().await.take();
        match pin {
            Some(pin) => release_pinned_connection(pin).await,
            None => Ok(()),
        }
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Mutate a live session's effective settings (`Session.set_config`, #411).
///
/// `key`/`value` is the ONE validated pair `Session.set_config` is applying —
/// not the merged whole. The merge (`merge_setting`) happens in here, inside
/// the serialized section below, against the session's own last-committed
/// settings (`session.versioned_settings()`), never against a Python-side
/// mirror. That is load-bearing, not a style choice: two sibling tasks
/// calling `set_config` with two different keys at the same time would each
/// see the SAME stale mirror if the merge happened on the Python side, and
/// whichever call's wholesale replacement landed second would silently drop
/// the other's key. Merging server-side against a freshly re-read snapshot,
/// under a lock that serializes the read and the write together, keeps both
/// keys in the core: the second call's snapshot already reflects the first
/// call's committed merge.
///
/// The core's order is not the order the calls resume in Python, though: a
/// call that committed first can hand its map back after a later one has.
/// So each call also returns the settings version its map carries (0 at
/// open, one more at each swap), read under the same lock, and
/// `Session.set_config` keeps a map only when its version is not older than
/// the one the session's Python copy already holds.
///
/// A session's own connection must be Postgres for this to succeed,
/// regardless of what the session declared (or didn't) at open —
/// `set_config` is a declaration-equivalent act (PRD #406 / #408's second
/// amendment): a value the caller explicitly asked to set has to be
/// honoured, the same promise `open_session` makes for `settings=`. A value a
/// session only *inherited* is different and never reaches this function at
/// all — nothing here changes how inherited settings behave.
///
/// # The core sequence, and why the order is load-bearing
///
/// On a real change, in this exact order, all under `settings_write_lock`:
///
/// 1. **Swap** — `session.replace_settings(new)`. This is the commit point:
///    once it returns, the session's recorded scope IS `new`, unconditionally.
/// 2. **Evict** — `identity_map_clear`, immediately after the swap, with NO
///    `.await` in between. Both steps are synchronous (the identity map only
///    needs the GIL, not I/O), so there is no point between them where an
///    `asyncio` task cancellation — dropping this future wherever it is
///    suspended — could land: a future can only be dropped mid-flight at an
///    `.await` point, and this pair has none. So the swap and the eviction
///    are, in effect, one atomic step: nothing can ever observe a committed
///    scope change with a not-yet-evicted identity map.
/// 3. **Reapply** — deliver the new settings to the session's currently open
///    transactions (`reapply_settings_to_open_transactions`), which DOES
///    await (it is a database round trip). It is sent to every open block
///    even after one fails, and the call then raises once, naming how many
///    failed. If it fails, the scope swap and the identity-map eviction
///    already happened at steps 1–2 and are not rolled back — see that
///    function's docs for why an old-scope read still cannot leak through
///    a transaction the failure affects. `Session.set_config` never cancels
///    this call: a cancelled caller gets its cancellation once the delivery
///    has ended, and reads the committed settings back through
///    [`session_settings_snapshot`] when the call raised.
///
/// A no-op call (the merged value equals what the session already had) skips
/// all three steps — no swap, no eviction, no reapply, not even a round trip.
///
/// The very next OPERATION this session runs — transactional or not — reads
/// the new settings too, because every `BEGIN` re-reads them
/// (`session_settings_for`); nothing here needs to touch that path. What this
/// function's step 3 adds on top is delivery into a transaction that is
/// ALREADY open in the SAME task that called `set_config` — see
/// `reapply_settings_to_open_transactions`'s docs for the precise
/// same-task/cross-task concurrency contract.
///
/// Args:
///     session_id (str): Id returned by `open_session`.
///     connection_name (str): The session's own resolved connection.
///     key (str): The validated setting key `Session.set_config` is applying.
///     value (str): The validated setting value.
///
/// Returns:
///     tuple[int, list[tuple[str, str]]]: The settings version and the
///         session's committed effective settings after this call, whether
///         or not this particular call changed anything (an unchanged call
///         returns the version and list it found).
///
/// # Errors
/// `PyRuntimeError` when the session's connection is not Postgres or the
/// session id is unknown. When delivering to the session's open
/// transactions fails, the `ferro.exceptions` class the first failure maps
/// to, saying the value is recorded and how many blocks failed (the settings
/// swap and identity-map eviction have already committed regardless — see
/// above).
#[pyfunction]
pub fn set_session_config(
    py: Python<'_>,
    session_id: String,
    connection_name: String,
    key: String,
    value: String,
) -> PyResult<Bound<'_, PyAny>> {
    let engine = engine_for_connection(Some(connection_name.clone()))?;
    ensure_postgres_for_settings(
        engine.backend(),
        &connection_name,
        &[(key.clone(), value.clone())],
    )?;
    let log = operation_log(py, crate::sql_log::SETTINGS, &connection_name, no_secrets)?;

    let operation = async move {
        let session = session_state(&session_id)?;
        // Serializes this whole sequence — including the read below — against
        // any other `set_config` on this session (see the lost-update note
        // above and `SessionState::lock_settings_for_mutation`).
        let _serialize = session.lock_settings_for_mutation().await;

        let (current_version, current) = session.versioned_settings();
        let new_effective = merge_setting(&current, &key, &value);
        if !settings_changed(&current, &new_effective) {
            return Ok((current_version, current));
        }

        // 1. Swap — the commit point.
        let version = session.replace_settings(new_effective.clone());
        // 2. Evict, with no `.await` between this and the swap above (see the
        // doc comment): re-acquire the GIL before touching the identity map
        // (async context has no GIL) — the same pattern `rollback_transaction`
        // uses.
        pyo3::Python::attach(|_py| identity_map_clear(Some(&session_id)))?;

        // 3. Reapply — the only step that awaits. A failure here does not
        // roll back steps 1–2; see this function's docs and
        // `reapply_settings_to_open_transactions`'s for why that is sound.
        crate::session_settings::delivery_delay_for_test().await;
        deliver_changed_settings(&engine, &session, &new_effective)
            .await
            .map_err(|failure| failure.into_pyerr(&key))?;

        Ok((version, new_effective))
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// The settings an open session runs with, and their version.
///
/// `Session.set_config` reads it when its core call raised or was cancelled,
/// since the call returns no settings then although the swap may have
/// committed (see [`set_session_config`]).
///
/// Args:
///     session_id (str): Id returned by `open_session`.
///
/// Returns:
///     tuple[int, list[tuple[str, str]]] | None: The settings version and the
///         session's committed effective settings, or `None` once the session
///         is closed.
#[pyfunction]
#[must_use]
pub fn session_settings_snapshot(session_id: &str) -> Option<(u64, Vec<SessionSetting>)> {
    session_state(session_id)
        .ok()
        .map(|session| session.versioned_settings())
}

/// Render the INSERT statement for `save_record`.
///
/// `SaveMode::Insert` renders a plain INSERT; `SaveMode::Upsert` adds
/// `ON CONFLICT (pk) DO UPDATE` over the non-PK columns when a conflict
/// target exists (an explicit PK value, or a non-autoincrement PK). An
/// autoincrement PK left null is omitted from the column list either way.
///
/// Returns `(sql, bind_values, returning)`: `returning` names the columns the
/// statement reads back, in order (the unset auto key, then every generated
/// column), empty when it reads nothing back.
#[allow(clippy::too_many_arguments)]
fn build_save_sql(
    model: &crate::state::RegisteredModel,
    table_name: &str,
    bind_inputs: &[(String, BindInput)],
    pk_col: Option<&str>,
    pk_is_auto: bool,
    mode: SaveMode,
    backend: Dialect,
    enum_udt: &HashMap<String, String>,
    uuid_columns: &HashSet<String>,
    ts_cast: &HashMap<String, String>,
) -> PyResult<(String, sea_query::Values, Vec<String>)> {
    let mut columns = Vec::new();
    let mut values = Vec::new();
    let mut pk_provided = false;
    for (key, input) in bind_inputs {
        let is_pk = pk_col == Some(key.as_str());
        if is_pk && pk_is_auto && input.is_json_null() {
            continue;
        }
        if is_pk && !input.is_json_null() {
            pk_provided = true;
        }
        columns.push(Alias::new(key));
        values.push(bind_input_to_expr(
            model,
            table_name,
            key,
            input,
            enum_udt,
            uuid_columns,
            ts_cast,
            backend,
        )?);
    }
    let mut insert_stmt = InsertStatement::new()
        .into_table(Alias::new(table_name))
        .columns(columns.clone())
        .values(values)
        .map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!("invalid INSERT values: {e}"))
        })?
        .to_owned();
    if mode == SaveMode::Upsert
        && let Some(pk) = pk_col
        && (pk_provided || !pk_is_auto)
    {
        let mut on_conflict = OnConflict::column(Alias::new(pk));
        let mut update_cols = Vec::new();
        for col in &columns {
            if col.to_string() != pk {
                update_cols.push(col.clone());
            }
        }
        if !update_cols.is_empty() {
            on_conflict.update_columns(update_cols);
            insert_stmt.on_conflict(on_conflict);
        }
    }
    // What the database decides is read back, on both dialects: the auto key
    // left unset, then every generated column (ADR-0058).
    let mut returning: Vec<String> = Vec::new();
    if let Some(pk) = pk_col
        && pk_is_auto
        && !pk_provided
    {
        returning.push(pk.to_string());
    }
    returning.extend(model.meta.generated_cols.iter().cloned());
    let (mut sql, values) = if columns.is_empty() {
        default_values_insert(table_name)
    } else {
        sea_query_build_for_backend!(insert_stmt, backend)
    };
    push_returning(&mut sql, &returning);
    Ok((sql, values, returning))
}

/// The insert of a row whose every column is the database's. sea-query
/// renders it `VALUES (DEFAULT)` on Postgres and `() VALUES ()` on SQLite,
/// which SQLite rejects, so the one text both dialects accept is written here (I-16).
fn default_values_insert(table_name: &str) -> (String, sea_query::Values) {
    (
        format!(
            "INSERT INTO {} DEFAULT VALUES",
            ferro_ddl_lowering::quote_ident(table_name)
        ),
        sea_query::Values(Vec::new()),
    )
}

/// Append ` RETURNING "a", "b"` for `columns`; nothing when there are none.
fn push_returning(sql: &mut String, columns: &[String]) {
    if columns.is_empty() {
        return;
    }
    let quoted: Vec<String> = columns
        .iter()
        .map(|col| ferro_ddl_lowering::quote_ident(col))
        .collect();
    sql.push_str(" RETURNING ");
    sql.push_str(&quoted.join(", "));
}

/// The columns a `RETURNING` clause read back, decoded through the model's
/// codec plan as a fetch decodes them; a Python `dict` across FFI.
#[derive(Default)]
struct ReturnedRow(Vec<(String, crate::state::RustValue)>);

impl<'py> pyo3::IntoPyObject<'py> for ReturnedRow {
    type Target = pyo3::types::PyDict;
    type Output = Bound<'py, pyo3::types::PyDict>;
    type Error = PyErr;

    fn into_pyobject(self, py: Python<'py>) -> PyResult<Self::Output> {
        let dict = pyo3::types::PyDict::new(py);
        for (column, value) in self.0 {
            dict.set_item(column, value.into_py_any(py)?)?;
        }
        Ok(dict)
    }
}

/// The first `RETURNING` row; empty when the statement returned no row.
fn returned_fields(rows: Vec<EngineRow>, model: &crate::state::RegisteredModel) -> ReturnedRow {
    ReturnedRow(
        typed_rows_to_parsed_data(rows, model, None)
            .into_iter()
            .next()
            .map(|(_, fields)| fields)
            .unwrap_or_default(),
    )
}

/// SQL plan for `update_record`: either a real UPDATE, or — for models whose
/// only column is the primary key — an existence check that preserves the
/// rows-matched contract (0 means the row is gone) without rendering an
/// `UPDATE ... SET` with an empty assignment list, which is invalid SQL.
#[derive(Debug)]
enum UpdateByPkSql {
    Update(String, sea_query::Values),
    ExistenceCheck(String, sea_query::Values),
}

#[allow(clippy::too_many_arguments)]
fn build_update_by_pk_sql(
    model: &crate::state::RegisteredModel,
    table_name: &str,
    bind_inputs: &[(String, BindInput)],
    pk_col: Option<&str>,
    backend: Dialect,
    enum_udt: &HashMap<String, String>,
    uuid_columns: &HashSet<String>,
    ts_cast: &HashMap<String, String>,
) -> PyResult<UpdateByPkSql> {
    let pk = pk_col.ok_or_else(|| {
        pyo3::exceptions::PyValueError::new_err(format!(
            "Model for table '{table_name}' has no primary key; cannot UPDATE by primary key"
        ))
    })?;
    let pk_input = bind_inputs
        .iter()
        .find(|(key, _)| key.as_str() == pk)
        .filter(|(_, input)| !input.is_json_null())
        .ok_or_else(|| {
            pyo3::exceptions::PyValueError::new_err(format!(
                "Cannot UPDATE '{table_name}' without a primary key value"
            ))
        })?;
    let pk_expr = bind_input_to_expr(
        model,
        table_name,
        pk,
        &pk_input.1,
        enum_udt,
        uuid_columns,
        ts_cast,
        backend,
    )?;

    let mut update_stmt = UpdateStatement::new()
        .table(Alias::new(table_name))
        .to_owned();
    let mut set_count = 0usize;
    for (key, input) in bind_inputs {
        if key.as_str() == pk {
            continue;
        }
        update_stmt.value(
            Alias::new(key),
            bind_input_to_expr(
                model,
                table_name,
                key,
                input,
                enum_udt,
                uuid_columns,
                ts_cast,
                backend,
            )?,
        );
        set_count += 1;
    }
    if set_count == 0 {
        let select = Query::select()
            .expr(Expr::cust("COUNT(*)"))
            .from(Alias::new(table_name))
            .and_where(Expr::col(Alias::new(pk)).eq(pk_expr))
            .to_owned();
        let (sql, values) = sea_query_build_for_backend!(select, backend);
        return Ok(UpdateByPkSql::ExistenceCheck(sql, values));
    }
    update_stmt.and_where(Expr::col(Alias::new(pk)).eq(pk_expr));
    let (mut sql, values) = sea_query_build_for_backend!(update_stmt, backend);
    // Every generated column is read back: an input may have changed.
    push_returning(&mut sql, &model.meta.generated_cols);
    Ok(UpdateByPkSql::Update(sql, values))
}

/// Persists a model's data to the database.
///
/// `mode` selects the persistence strategy: `"insert"` (default) renders a
/// plain INSERT — a duplicate primary key or unique value raises
/// `UniqueViolationError` — while `"upsert"` renders
/// `INSERT ... ON CONFLICT (pk) DO UPDATE` for the explicit upsert surface.
///
/// Args:
///     name (str): The model name.
///     data (dict[str, Any]): Per-column value map for the model instance.
///         ``bytes``/``bytearray`` values are preserved verbatim; all other
///         values are routed through the schema-guided casting authority.
///     mode (str): `"insert"` or `"upsert"`.
///
/// Returns:
///     dict: The columns the INSERT read back with `RETURNING` (the unset
///     auto key and every generated column), `{}` when it read none back.
///
/// # Errors
/// Returns a `PyErr` if the engine is not initialized, the model is not
/// registered, the mode is unknown, or a column value cannot be bound.
#[pyfunction]
#[pyo3(signature = (name, data, route, mode="insert", *, secret_values=None))]
pub fn save_record<'py>(
    py: Python<'py>,
    name: String,
    data: Bound<'py, pyo3::types::PyDict>,
    route: Py<crate::state::RouteHandle>,
    mode: &str,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let bind_inputs = bind_inputs_from_py(&data)?; // GIL held here, before the async move
    let mode = parse_save_mode(mode)?;
    let log = operation_log(py, "save", &route.get().connection_name, |py| {
        payload_secret_values(
            py,
            &name,
            std::slice::from_ref(&data),
            secret_values.as_ref(),
        )
    })?;
    let operation = async move {
        let r = route.get();
        let (_connection_name, engine, tx_conn, backend) = route_engine(r)?;

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Save failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let schema = crate::state::registered_model(&name)?;
            let table_name = schema.table_name.clone();

            let pk_col = schema.meta.pk_col.clone();
            let pk_is_auto = schema.meta.pk_autoincrement;

            let catalog = postgres_table_catalog(&table_name, &engine, exec, backend).await?;
            let TableCatalog {
                enum_udt,
                uuid_columns,
                ts_cast,
                ..
            } = &*catalog;
            refuse_storage_mismatch(
                &schema,
                &catalog,
                bind_inputs.iter().map(|(k, _)| k.as_str()),
            )?;
            // A save binds plain values, so only its generated columns compute.
            let write = crate::errors::GeneratedWrite {
                table: &table_name,
                generated: &schema.meta.generated_cols,
                checks: &schema.meta.computing_checks,
                computes: false,
            };
            let (sql, bind_values, returning) = build_save_sql(
                &schema,
                &table_name,
                &bind_inputs,
                pk_col.as_deref(),
                pk_is_auto,
                mode,
                backend,
                enum_udt,
                uuid_columns,
                ts_cast,
            )?;

            let engine_bind_values = engine_bind_values_from_sea(&bind_values.0);
            if returning.is_empty() {
                exec.execute(&sql, &engine_bind_values)
                    .await
                    .map_err(|e| crate::errors::map_write_error("Save failed", e, Some(&write)))?;
                return Ok(ReturnedRow::default());
            }
            let rows = exec
                .fetch_all(&sql, &engine_bind_values)
                .await
                .map_err(|e| crate::errors::map_write_error("Save failed", e, Some(&write)))?;
            Ok(returned_fields(rows, &schema))
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// UPDATE one row by primary key: `UPDATE <table> SET <non-pk cols> WHERE <pk> = ?`.
///
/// Args:
///     name (str): The model name.
///     data (dict[str, Any]): Per-column value map for the model instance,
///         including the primary key (used for the WHERE filter, never SET).
///
/// Returns:
///     tuple[int, dict]: Rows matched, and the generated columns the UPDATE
///     read back with `RETURNING` (`{}` when the model has none). 0 means no
///     row with that primary key exists any more — the Python layer raises
///     `ModelDoesNotExist`. For models whose only column is the primary key
///     there is nothing to SET; an existence check runs instead so the
///     0-means-gone contract holds.
///
/// # Errors
/// `PyValueError` when the model has no primary key or the primary-key value
/// is missing/null; `PyRuntimeError` on registry failures; typed
/// `ferro.exceptions` subclasses on database errors.
#[pyfunction]
#[pyo3(signature = (name, data, route, *, secret_values=None))]
pub fn update_record<'py>(
    py: Python<'py>,
    name: String,
    data: Bound<'py, pyo3::types::PyDict>,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let bind_inputs = bind_inputs_from_py(&data)?; // GIL held here, before the async move
    let log = operation_log(py, "save", &route.get().connection_name, |py| {
        payload_secret_values(
            py,
            &name,
            std::slice::from_ref(&data),
            secret_values.as_ref(),
        )
    })?;
    let operation = async move {
        let r = route.get();
        let (_connection_name, engine, tx_conn, backend) = route_engine(r)?;

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Update failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let schema = crate::state::registered_model(&name)?;
            let table_name = schema.table_name.clone();

            let pk_col = schema.meta.pk_col.clone();

            let catalog = postgres_table_catalog(&table_name, &engine, exec, backend).await?;
            let TableCatalog {
                enum_udt,
                uuid_columns,
                ts_cast,
                ..
            } = &*catalog;
            refuse_storage_mismatch(
                &schema,
                &catalog,
                bind_inputs.iter().map(|(k, _)| k.as_str()),
            )?;

            let plan = build_update_by_pk_sql(
                &schema,
                &table_name,
                &bind_inputs,
                pk_col.as_deref(),
                backend,
                enum_udt,
                uuid_columns,
                ts_cast,
            )?;

            match plan {
                UpdateByPkSql::Update(sql, bind_values)
                    if !schema.meta.generated_cols.is_empty() =>
                {
                    let engine_bind_values = engine_bind_values_from_sea(&bind_values.0);
                    let rows = exec
                        .fetch_all(&sql, &engine_bind_values)
                        .await
                        .map_err(|e| {
                            crate::errors::map_write_error(
                                "Update failed",
                                e,
                                Some(&crate::errors::GeneratedWrite {
                                    table: &schema.table_name,
                                    generated: &schema.meta.generated_cols,
                                    checks: &schema.meta.computing_checks,
                                    computes: false,
                                }),
                            )
                        })?;
                    let matched = rows.len() as u64;
                    Ok((matched, returned_fields(rows, &schema)))
                }
                UpdateByPkSql::Update(sql, bind_values) => {
                    let rows_affected = execute_statement_with_optional_tx(
                        &engine,
                        scope.connection(),
                        &sql,
                        &bind_values.0,
                    )
                    .await
                    .map_err(|e| {
                        // No generated column to read back, but a check may
                        // still overflow computing the row.
                        crate::errors::map_write_error(
                            "Update failed",
                            e,
                            Some(&crate::errors::GeneratedWrite {
                                table: &schema.table_name,
                                generated: &schema.meta.generated_cols,
                                checks: &schema.meta.computing_checks,
                                computes: false,
                            }),
                        )
                    })?;
                    Ok((rows_affected, ReturnedRow::default()))
                }
                UpdateByPkSql::ExistenceCheck(sql, bind_values) => {
                    let engine_bind_values = engine_bind_values_from_sea(&bind_values.0);
                    let rows = exec
                        .fetch_all(&sql, &engine_bind_values)
                        .await
                        .map_err(|e| crate::errors::map_db_error("Update failed", e))?;
                    let count = rows
                        .first()
                        .and_then(|row| row.values.first())
                        .and_then(|(_, value)| value.as_i64())
                        .unwrap_or(0);
                    Ok((count.max(0) as u64, ReturnedRow::default()))
                }
            }
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Persist multiple model instances in as few batch `INSERT`s as the
/// backend's bind-parameter limit allows (#298).
///
/// Atomicity: with an ambient transaction every statement runs inside it;
/// without one, a multi-statement batch runs in its own transaction so the
/// call stays all-or-nothing.
///
/// Args:
///     name (str): Model class name.
///     rows (list[dict[str, Any]]): Per-row column→value maps. Bytes columns are
///         preserved verbatim; all other values flow through the typed codec path.
///     tx_id (str | None): Optional active transaction.
///     using (str | None): Connection override.
///     session_id (str | None): Session-scoped routing when set.
///
/// Returns:
///     int: Number of rows inserted.
///
/// # Errors
/// `PyRuntimeError` on registry/execute failures; `PyTypeError` for unbindable values.
#[pyfunction]
#[pyo3(signature = (name, rows, route, *, secret_values=None))]
pub fn save_bulk_records<'py>(
    py: Python<'py>,
    name: String,
    rows: Vec<Bound<'py, pyo3::types::PyDict>>,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let record_inputs: Vec<Vec<(String, BindInput)>> = rows
        .iter()
        .map(bind_inputs_from_py)
        .collect::<PyResult<_>>()?;
    let log = operation_log(py, "bulk_create", &route.get().connection_name, |py| {
        payload_secret_values(py, &name, &rows, secret_values.as_ref())
    })?;
    let operation = async move {
        let r = route.get();
        let (_connection_name, engine, tx_conn, backend) = route_engine(r)?;

        let schema = crate::state::registered_model(&name)?;
        let table_name = schema.table_name.clone();

        if record_inputs.is_empty() {
            return Ok(0);
        }

        let pk_col = schema.meta.pk_col.clone();
        let pk_is_auto = schema.meta.pk_autoincrement;

        // Columns come from the first row's order (skip a null auto-pk).
        let mut column_names: Vec<String> = Vec::new();
        for (key, input) in &record_inputs[0] {
            let is_pk = pk_col.as_deref() == Some(key.as_str());
            if is_pk && pk_is_auto && input.is_json_null() {
                continue;
            }
            column_names.push(key.clone());
        }

        // One multi-row INSERT binds rows × columns parameters, and both
        // backends cap binds per statement — split the batch so every
        // statement stays within the active backend's budget (#298).
        let rows_per_stmt =
            bulk_insert_rows_per_statement(engine.max_bind_params(), column_names.len());

        // A chunked batch must stay all-or-nothing: the single statement it
        // replaces was atomic, and chunking must not regress that (#298). So
        // this is the one operation that asks for the wrap on its own account,
        // in a session with no settings to deliver. A settings-bearing session
        // wraps it either way — otherwise whether a `bulk_create` was
        // tenant-scoped would depend on whether the batch happened to be big
        // enough to chunk, and tenancy must not be a function of input size.
        //
        // The chunk arithmetic needs no round-trip, so deciding it here keeps
        // every statement the batch sends — the catalog probe included —
        // inside the wrap.
        let atomic_required = record_inputs.len() > rows_per_stmt;

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            atomic_required,
            &format!("Bulk save failed for '{}'", name),
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let catalog = postgres_table_catalog(&table_name, &engine, exec, backend).await?;
            let TableCatalog {
                enum_udt,
                uuid_columns,
                ts_cast,
                ..
            } = &*catalog;
            refuse_storage_mismatch(&schema, &catalog, column_names.iter().map(String::as_str))?;

            let mut statements: Vec<(String, sea_query::Values)> = Vec::new();
            for chunk in record_inputs.chunks(rows_per_stmt) {
                let mut insert_stmt = InsertStatement::new()
                    .into_table(Alias::new(&table_name))
                    .to_owned();
                insert_stmt.columns(column_names.iter().map(Alias::new));

                let null_input = BindInput::Json(serde_json::Value::Null);
                for row in chunk {
                    let lookup: std::collections::HashMap<&str, &BindInput> =
                        row.iter().map(|(k, v)| (k.as_str(), v)).collect();
                    let mut row_values = Vec::with_capacity(column_names.len());
                    for col in &column_names {
                        let input = lookup.get(col.as_str()).copied().unwrap_or(&null_input);
                        row_values.push(bind_input_to_expr(
                            &schema,
                            &table_name,
                            col,
                            input,
                            enum_udt,
                            uuid_columns,
                            ts_cast,
                            backend,
                        )?);
                    }
                    if !column_names.is_empty() {
                        insert_stmt.values(row_values).map_err(|e| {
                            pyo3::exceptions::PyRuntimeError::new_err(format!(
                                "Statement build failed: {}",
                                e
                            ))
                        })?;
                    }
                }

                // One row per statement (`bulk_insert_rows_per_statement`).
                statements.push(if column_names.is_empty() {
                    default_values_insert(&table_name)
                } else {
                    sea_query_build_for_backend!(insert_stmt, backend)
                });
            }

            let mut rows_affected: u64 = 0;
            for (sql, bind_values) in &statements {
                let executed = execute_statement_with_optional_tx(
                    &engine,
                    scope.connection(),
                    sql,
                    &bind_values.0,
                )
                .await;
                match executed {
                    // The scope rolls the whole batch back on the way out, so
                    // a chunk that fails takes every earlier chunk with it.
                    Ok(n) => rows_affected += n,
                    Err(e) => {
                        // A bulk insert binds plain values, so only its
                        // generated columns compute.
                        return Err(crate::errors::map_write_error(
                            &format!("Bulk save failed for '{}'", name),
                            e,
                            Some(&crate::errors::GeneratedWrite {
                                table: &table_name,
                                generated: &schema.meta.generated_cols,
                                checks: &schema.meta.computing_checks,
                                computes: false,
                            }),
                        ));
                    }
                }
            }

            Ok(rows_affected)
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Rows per INSERT statement so `rows × columns` never exceeds the backend's
/// bind-parameter budget. Always at least one row: a single row wider than
/// the budget cannot be split further, so it passes through to the backend
/// (whose error is then the honest answer). A zero-column insert is
/// `DEFAULT VALUES`, which adds one row, so it is one row per statement.
fn bulk_insert_rows_per_statement(max_bind_params: usize, n_columns: usize) -> usize {
    if n_columns == 0 {
        return 1;
    }
    (max_bind_params / n_columns).max(1)
}

#[cfg(test)]
mod bulk_chunking_tests {
    use super::bulk_insert_rows_per_statement;

    #[test]
    fn floors_to_the_bind_budget() {
        // sqlite budget, 5 columns: 6,553 rows bind 32,765 of 32,766.
        assert_eq!(bulk_insert_rows_per_statement(32_766, 5), 6_553);
        // Postgres budget, 12 columns: 5,461 rows bind 65,532 of 65,535.
        assert_eq!(bulk_insert_rows_per_statement(65_535, 12), 5_461);
    }

    #[test]
    fn exact_division_uses_the_full_budget() {
        assert_eq!(bulk_insert_rows_per_statement(65_535, 5), 13_107);
    }

    #[test]
    fn one_row_minimum_even_when_a_single_row_exceeds_the_budget() {
        assert_eq!(bulk_insert_rows_per_statement(10, 20), 1);
    }

    #[test]
    fn zero_columns_is_one_row_per_statement() {
        assert_eq!(bulk_insert_rows_per_statement(32_766, 0), 1);
    }
}

/// What a fetch carries besides its statement: the plan's include paths
/// and projected fields, and the record constructor and hop classes the
/// call passed, checked against the plan. Decided once, here, for the
/// executing entry and its rendering twin alike, so both refuse the same
/// calls with the same errors.
struct FetchRequest {
    include_paths: Option<Vec<Vec<QueryJoinHop>>>,
    projected: Option<Vec<ProjectedField>>,
    record_cls_py: Option<Py<PyAny>>,
    hop_classes_py: Option<Py<pyo3::types::PyDict>>,
}

/// Parse and check a fetch's plan, and pair the call's `record_cls` and
/// `hop_classes` with it.
///
/// # Errors
/// `PyValueError` for a malformed or unsupported plan, or a constructor or
/// hop-class map the plan does not call for (or lacks).
fn fetch_request(
    query_ir_json: &str,
    record_cls: Option<Bound<'_, PyAny>>,
    hop_classes: Option<Bound<'_, pyo3::types::PyDict>>,
) -> PyResult<(QueryPlan, FetchRequest)> {
    let plan = query_plan_from_ir_json(query_ir_json)?;
    validate_paging_shape(&plan, "fetch")?;
    validate_set_shape(&plan, "fetch")?;
    let include_paths: Option<Vec<Vec<QueryJoinHop>>> = match &plan.materialization {
        Materialization::Instances { paths } => Some(paths.clone()),
        _ => None,
    };
    let projected = if include_paths.is_some() {
        None
    } else {
        projected_record_fields(&plan)?
    };
    // The record constructor travels with the call, paired to the plan kind:
    // a record plan requires it, a root plan must not carry one. A mismatch
    // is a caller bug — fail loud, never fall back (I-6).
    let record_cls_py = match (&projected, record_cls) {
        (Some(_), Some(record_cls)) => Some(record_cls.unbind()),
        (None, None) => None,
        (Some(_), None) => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "fetch_filtered(): a record materialization plan requires a \
                 record_cls constructor; the Python builder always passes one \
                 for a projection.",
            ));
        }
        (None, Some(_)) => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "fetch_filtered(): record_cls was passed without a record \
                 materialization plan; full hydration constructs model \
                 instances.",
            ));
        }
    };
    // The hop-class map travels the same way, paired to the plans that decode
    // or hydrate through another model's protocol: every instances plan
    // (loading, #286) and a record plan with traversed PLAIN fields (each
    // leaf's hydration converter resolves through its owning model's class, #293).
    // Aggregate fields never need one — enum sources are rejected at build
    // time and count decodes to a plain int (#294).
    let needs_hop_classes = include_paths.is_some()
        || projected.as_ref().is_some_and(|fields| {
            fields.iter().any(|field| {
                matches!(&field.source, ProjectedSource::Column { path, .. } if !path.is_empty())
            })
        });
    let hop_classes_py = match (needs_hop_classes, hop_classes) {
        (true, Some(hop_classes)) => Some(hop_classes.unbind()),
        (false, None) => None,
        (true, None) => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "fetch_filtered(): this materialization plan requires \
                 hop_classes (an instances plan, or a record plan with \
                 traversed fields); the Python builder always passes the hop \
                 model classes.",
            ));
        }
        (false, Some(_)) => {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "fetch_filtered(): hop_classes was passed for a plan that \
                 traverses no relation.",
            ));
        }
    };
    Ok((
        plan,
        FetchRequest {
            include_paths,
            projected,
            record_cls_py,
            hop_classes_py,
        },
    ))
}

/// Refuse a locked fetch the route cannot hold a lock for, before any
/// statement is sent.
///
/// A row lock lasts until its transaction ends, so outside one it would end
/// with the statement. SQLite has no row locks: the lock is the write lock a
/// root opened with `BEGIN IMMEDIATE` holds, which a savepoint shares.
///
/// # Errors
/// `PyRuntimeError` naming the fix: `async with transaction():` outside a
/// transaction, `transaction(immediate=True)` under a deferred SQLite root.
fn refuse_unlockable_route(route: &crate::state::RouteHandle, backend: Dialect) -> PyResult<()> {
    let Some(tx_id) = route.tx_id.as_deref() else {
        return Err(pyo3::exceptions::PyRuntimeError::new_err(
            "for_update() locks the rows a fetch returns until its transaction ends, \
             and this fetch runs outside any transaction, where the lock would end \
             with the statement. Fetch inside `async with transaction():`.",
        ));
    };
    refuse_deferred_sqlite_root(
        route,
        tx_id,
        backend,
        "for_update() on SQLite locks through",
        "another transaction could write the rows first",
    )
}

/// Refuse an operation that needs SQLite's write lock from its start, run
/// inside a transaction whose root began without it.
///
/// A savepoint shares its root's lock, so `transaction(immediate=True)`
/// nested under a deferred root takes none. Postgres locks rows itself, so
/// only SQLite refuses. The one wording and fix line of every such refusal:
/// `what` ends where "the database write lock" begins, `risk` says what the
/// missing lock lets happen.
///
/// # Errors
/// `PyRuntimeError` naming `transaction(immediate=True)`.
fn refuse_deferred_sqlite_root(
    route: &crate::state::RouteHandle,
    tx_id: &str,
    backend: Dialect,
    what: &str,
    risk: &str,
) -> PyResult<()> {
    if matches!(backend, Dialect::Sqlite)
        && !tx_get(route.session_id.as_deref(), tx_id)?.is_some_and(|tx| tx.immediate)
    {
        return Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
            "{what} the database write lock that `transaction(immediate=True)` \
             takes when it begins, and this transaction began without it, so \
             {risk}. Open the transaction with \
             `async with transaction(immediate=True):`."
        )));
    }
    Ok(())
}

/// Refuse, before any statement, a write that reads first inside a
/// transaction whose SQLite root began without the write lock.
///
/// Outside a transaction there is nothing to refuse: the caller opens its
/// own `transaction(immediate=True)` as a root.
///
/// # Errors
/// `PyRuntimeError` naming `transaction(immediate=True)`, worded by
/// [`refuse_deferred_sqlite_root`].
#[pyfunction]
pub fn refuse_deferred_write_root(
    route: Py<crate::state::RouteHandle>,
    what: &str,
    risk: &str,
) -> PyResult<()> {
    let r = route.get();
    let Some(tx_id) = r.tx_id.as_deref() else {
        return Ok(());
    };
    let (_, _, _, backend) = route_engine(r)?;
    refuse_deferred_sqlite_root(r, tx_id, backend, what, risk)
}

/// A fetch's statement, and what decoding its rows needs.
struct BuiltFetch {
    statement: BuiltStatement,
    /// The root model's registration: its codec plan and primary key.
    schema: Arc<crate::state::RegisteredModel>,
    join_plan: JoinPlan,
    include_hops: Vec<IncludeHop>,
}

/// Build the SELECT a fetch sends: the one build both
/// [`fetch_filtered`] (which sends it) and [`render_fetch`] (which returns
/// it) use. On Postgres it reads the root's and each hop table's cached
/// catalog (probing on first touch) so the binds carry the casts the
/// database needs.
///
/// # Errors
/// `PyRuntimeError` for an unregistered model or a failed catalog probe;
/// `PyValueError` for a relation path, order key or paging bound the plan
/// cannot render.
#[allow(clippy::too_many_arguments)]
async fn build_fetch(
    plan: &mut QueryPlan,
    name: &str,
    include_paths: Option<&[Vec<QueryJoinHop>]>,
    projected: Option<&[ProjectedField]>,
    lock: Option<LockType>,
    engine: &EngineHandle,
    exec: Executor<'_>,
    backend: Dialect,
) -> PyResult<BuiltFetch> {
    let schema = crate::state::registered_model(name)?;
    let table_name = schema.table_name.clone();
    let catalog = postgres_table_catalog(&table_name, engine, exec, backend).await?;
    plan.postgres_enum_udt = catalog.enum_udt.clone();

    // Relation-traversal JOINs (#270): the M2M association table (when
    // present) is reserved so a relation alias can never collide with it.
    // The join plan is built up front so each hop table's registration +
    // enum catalog can be resolved before conditions bind (#270 critical).
    let m2m_join_table = plan.m2m.as_ref().map(|m2m| m2m.join_table.clone());
    let reserved: Vec<&str> = m2m_join_table.as_deref().into_iter().collect();
    let join_plan = query_join_plan(plan, &table_name, &reserved)?;
    populate_hop_bind_context(plan, &join_plan, engine, exec, backend).await?;
    // Included hops (#286): resolved after the bind context, so every
    // include-edge table's registration is already in place.
    let include_hops = match include_paths {
        Some(paths) => resolve_include_hops(paths, &join_plan, plan)?,
        None => Vec::new(),
    };
    // A fetch reads bytes as text (or text as bytes) just as a write binds
    // them wrongly, so the columns it selects are held to the same check:
    // the root's, a projection's own, and every included hop's.
    match projected {
        None => refuse_storage_mismatch(
            &schema,
            &catalog,
            schema.column_names.iter().map(String::as_str),
        )?,
        Some(fields) => {
            for field in fields {
                let ProjectedSource::Column { column, path } = &field.source else {
                    continue;
                };
                if path.is_empty() {
                    refuse_storage_mismatch(&schema, &catalog, [column.as_str()])?;
                    continue;
                }
                // A column reached through a relation belongs to the hop's
                // model; its catalog was cached with the hop context.
                let table = join_plan.prefix_table.get(path).ok_or_else(|| {
                    pyo3::exceptions::PyValueError::new_err(format!(
                        "record field {:?} traverses relation path {path:?} but the \
                         query renders no join for that path",
                        field.name
                    ))
                })?;
                let registration = plan.hop_registrations.get(table).ok_or_else(|| {
                    pyo3::exceptions::PyRuntimeError::new_err(format!(
                        "no registration resolved for joined table '{table}'"
                    ))
                })?;
                let hop_catalog = postgres_table_catalog(table, engine, exec, backend).await?;
                refuse_storage_mismatch(registration, &hop_catalog, [column.as_str()])?;
            }
        }
    }
    for hop in &include_hops {
        let hop_catalog = postgres_table_catalog(&hop.table, engine, exec, backend).await?;
        refuse_storage_mismatch(
            &hop.registration,
            &hop_catalog,
            hop.registration.column_names.iter().map(String::as_str),
        )?;
    }
    let m2m_join = match &plan.m2m {
        Some(m2m) => Some(join_bind_context(&m2m.join_table, engine, exec, backend).await?),
        None => None,
    };
    let statement = {
        let pk = schema.meta.pk_col.clone();

        let mut select = Query::select();
        apply_select_list(
            &mut select,
            &table_name,
            &schema.column_names,
            projected,
            &join_plan,
        )?;
        apply_include_select_list(&mut select, &include_hops);
        select.from(Alias::new(&table_name));

        if let Some((m2m, (join, catalog))) = plan.m2m.as_ref().zip(m2m_join.as_ref()) {
            let join_table = Alias::new(&m2m.join_table);
            let source_col = Alias::new(&m2m.source_col);
            let target_col = Alias::new(&m2m.target_col);
            let pk_name = pk.as_ref().ok_or_else(|| {
                pyo3::exceptions::PyRuntimeError::new_err("No primary key for M2M join")
            })?;

            select.inner_join(
                join_table.clone(),
                Expr::col((Alias::new(&table_name), Alias::new(pk_name)))
                    .equals((join_table.clone(), target_col.clone())),
            );
            select.and_where(Expr::col((join_table.clone(), source_col.clone())).eq(
                join_key_expr(join, catalog, &m2m.source_col, &m2m.source_id, backend)?,
            ));
        }

        apply_relation_joins(&mut select, &join_plan)?;

        // WHERE columns are qualified by their relation-path alias (root leaf ->
        // root table, path leaf -> its JOIN alias). A path with no matching join
        // entry is a loud error, never a silently unqualified column.
        let mut condition = query_condition_with_joins(plan, backend, &table_name, &join_plan)?;
        if let Some(after) = plan
            .after_condition(backend, &table_name, &join_plan)
            .map_err(pyo3::exceptions::PyValueError::new_err)?
        {
            condition = condition.add(after);
        }
        if let Some(before) = plan
            .before_condition(backend, &table_name, &join_plan)
            .map_err(pyo3::exceptions::PyValueError::new_err)?
        {
            condition = condition.add(before);
        }
        select.cond_where(condition);
        // ORDER BY terms are qualified the same way as WHERE leaves: an empty
        // path qualifies by the root table, a relation path by its JOIN alias
        // (#271). A path with no matching join entry is a loud error — the
        // Python builder always registers the join for an order_by path, so
        // this is defense-in-depth, never reachable in normal use. On a
        // record plan the term resolves output field names FIRST (#295):
        // a matching name renders as the bare result-column alias.
        // `before` inverts direction and first↔last (`native` stays
        // `native`) so LIMIT n fetches the adjacent previous page (#395).
        let order_by = plan
            .order_by_for_select()
            .map_err(pyo3::exceptions::PyValueError::new_err)?;
        for order in &order_by {
            let col = match projected {
                Some(fields) => record_order_by_expr(order, fields, &table_name, &join_plan)?,
                None => crate::query::qualify_column_with_joins(
                    &table_name,
                    &join_plan,
                    &order.column,
                    &order.path,
                )
                .map_err(pyo3::exceptions::PyValueError::new_err)?,
            };
            apply_order_by_term(&mut select, col.into(), order)?;
        }
        let offset = plan.offset.flatten();
        match (plan.limit.flatten(), offset) {
            (Some(limit), _) => {
                select.limit(limit);
            }
            // SQLite takes OFFSET only after a LIMIT; i64::MAX is no limit.
            (None, Some(_)) if matches!(backend, crate::state::Dialect::Sqlite) => {
                select.limit(i64::MAX as u64);
            }
            _ => {}
        }
        if let Some(offset) = offset {
            select.offset(offset);
        }
        // Only the root's rows are locked: `include()` renders a LEFT JOIN,
        // and Postgres refuses a bare FOR UPDATE on the nullable side of an
        // outer join. SQLite has no row locks; its lock is the write lock
        // `BEGIN IMMEDIATE` took (see `refuse_unlockable_route`).
        if let Some(lock) = lock.filter(|_| matches!(backend, Dialect::Postgres)) {
            select.lock_with_tables(lock, [Alias::new(&table_name)]);
        }
        let (sql, values) = sea_query_build_for_backend!(select, backend);
        BuiltStatement::from_sea(sql, &values)
    };

    Ok(BuiltFetch {
        statement,
        schema,
        join_plan,
        include_hops,
    })
}

/// The row lock a fetch takes: none, `FOR UPDATE`, or `FOR NO KEY UPDATE`,
/// which a foreign-key check's `FOR KEY SHARE` on the same row does not wait
/// on. Only the many-to-many membership routes ask for the weaker lock.
fn row_lock(for_update: bool, no_key_update: bool) -> Option<LockType> {
    for_update.then_some(if no_key_update {
        LockType::NoKeyUpdate
    } else {
        LockType::Update
    })
}

/// Fetches records for a given model class based on a QueryIR-defined query.
///
/// The query's materialization plan (ADR-0007) selects the result shape:
/// `root_instances` hydrates complete model instances (identity-map aware);
/// a `record` plan renders the projected SELECT list and hydrates
/// `record_cls` records (#279) — no identity map, no persistence identity;
/// an `instances` plan widens the SELECT with every included hop's complete
/// aliased row and hydrates a loaded instance graph (#286, ADR-0008).
///
/// Args:
///     cls (PyAny): The Python model class.
///     query_ir_json (str): The serialized QueryIR envelope JSON.
///     record_cls (PyAny | None): Record constructor for a `record` plan
///         (`Row` today; the seam a future `into=` plugs into). Required for
///         a record plan, forbidden otherwise.
///     hop_classes (dict[str, type] | None): Included hop model classes keyed
///         by physical table name, for an `instances` plan. Required for an
///         instances plan, forbidden otherwise.
///     for_update (bool): Lock the root's rows until the transaction ends:
///         `FOR UPDATE OF` the root table on Postgres, nothing on SQLite,
///         whose lock is an immediate root's write lock. Refused outside a
///         transaction, and on SQLite under a root opened without
///         `BEGIN IMMEDIATE` (see [`refuse_unlockable_route`]).
///     no_key_update (bool): With `for_update`, lock `FOR NO KEY UPDATE OF`
///         the root table on Postgres instead (see [`row_lock`]).
///
/// Returns:
///     list[PyAny]: Hydrated model instances (loaded when included), or
///     projected records.
#[pyfunction]
#[pyo3(signature = (
    cls, query_ir_json, route, record_cls=None, hop_classes=None, *, secret_values=None,
    for_update=false, no_key_update=false
))]
#[allow(clippy::too_many_arguments)]
pub fn fetch_filtered<'py>(
    py: Python<'py>,
    cls: Bound<'py, PyAny>,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    record_cls: Option<Bound<'py, PyAny>>,
    hop_classes: Option<Bound<'py, pyo3::types::PyDict>>,
    secret_values: Option<Bound<'py, PyAny>>,
    for_update: bool,
    no_key_update: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let lock = row_lock(for_update, no_key_update);
    let name = crate::state::model_identity(&cls)?;
    let (mut plan, request) = fetch_request(&query_ir_json, record_cls, hop_classes)?;
    let FetchRequest {
        include_paths,
        projected,
        record_cls_py,
        hop_classes_py,
    } = request;
    let cls_py = cls.unbind();
    let log = operation_log(py, "fetch", &route.get().connection_name, |py| {
        query_secret_values(py, &name, &plan, secret_values.as_ref())
    })?;

    let operation = async move {
        let r = route.get();
        let (connection_name, engine, tx_conn, backend) = route_engine(r)?;
        if for_update {
            refuse_unlockable_route(r, backend)?;
        }
        let session_id = r.session_id.clone();

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Fetch failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let use_identity_map = engine.is_identity_map_enabled();
            let BuiltFetch {
                statement,
                schema: schema_for_decode,
                join_plan,
                include_hops,
            } = build_fetch(
                &mut plan,
                &name,
                include_paths.as_deref(),
                projected.as_deref(),
                lock,
                &engine,
                exec,
                backend,
            )
            .await?;
            let pk_col = schema_for_decode.meta.pk_col.clone();
            let rows = exec
                .fetch_all(&statement.sql, &statement.binds)
                .await
                .map_err(|e| crate::errors::map_db_error("Fetch failed", e))?;
            // A record plan skips PK extraction entirely: projected records carry
            // no persistence identity and never enter the identity map (ADR-0007)
            // — the projection may not even include the PK column. Decode itself
            // runs through the owning model's codec plan either way (the root's,
            // or a hop registration's for a traversed field, #293), so a
            // projected datetime/uuid/enum/decimal column decodes identically to
            // full hydration on both backends.
            let pk_for_decode = if projected.is_some() {
                None
            } else {
                pk_col.as_deref()
            };

            if include_paths.is_some() {
                // Instances path (#286): decode root + hops (each against its own
                // model's codec plan), then hydrate the loaded graph — every
                // node through the full identity-map protocol.
                let parsed_data = instances_rows_to_parsed_data(
                    rows,
                    &schema_for_decode,
                    pk_for_decode,
                    &include_hops,
                );
                // Validated when the plan was parsed, so this is unreachable —
                // but a panic here would unwind straight across the FFI
                // boundary (AGENTS.md I-3) and past the scope's `finish`.
                let hop_classes_py = hop_classes_py.ok_or_else(|| {
                    pyo3::exceptions::PyRuntimeError::new_err(
                        "Query plan includes related rows but carries no hop classes to \
                     hydrate them with",
                    )
                })?;

                return Python::attach(|py| {
                    let results = pyo3::types::PyList::empty(py);
                    let cls = cls_py.bind(py);
                    let hop_classes = hop_classes_py.bind(py);

                    // Per-hop Python context, resolved once per fetch (not per
                    // row): class, registry identity, hydration converters, interned
                    // column names.
                    struct HopPyCtx<'py> {
                        cls: Bound<'py, PyAny>,
                        identity: String,
                        converters: crate::hydration::FieldConverters<'py>,
                        py_col_names: HashMap<String, Py<pyo3::types::PyString>>,
                    }
                    let mut hop_ctx: Vec<HopPyCtx<'_>> = Vec::with_capacity(include_hops.len());
                    for (i, hop) in include_hops.iter().enumerate() {
                        let hop_cls =
                            hop_classes.get_item(hop.table.as_str())?.ok_or_else(|| {
                                pyo3::exceptions::PyValueError::new_err(format!(
                                    "fetch_filtered(): hop_classes has no model class \
                                 for included table {:?}.",
                                    hop.table
                                ))
                            })?;
                        let identity = crate::state::model_identity(&hop_cls)?;
                        let converters = crate::hydration::field_converters_for(py, &hop_cls)?;
                        let mut py_col_names = HashMap::new();
                        if let Some((_, first_hops)) = parsed_data.first() {
                            for (col_name, _) in &first_hops[i].1 {
                                py_col_names.insert(
                                    col_name.clone(),
                                    pyo3::types::PyString::new(py, col_name).unbind(),
                                );
                            }
                        }
                        hop_ctx.push(HopPyCtx {
                            cls: hop_cls,
                            identity,
                            converters,
                            py_col_names,
                        });
                    }

                    let mut py_col_names = HashMap::new();
                    if let Some((first_root, _)) = parsed_data.first() {
                        for (col_name, _) in &first_root.1 {
                            py_col_names.insert(
                                col_name.clone(),
                                pyo3::types::PyString::new(py, col_name).unbind(),
                            );
                        }
                    }
                    let converters = crate::hydration::field_converters_for(py, cls)?;
                    let root_model_name: String =
                        cls.getattr(pyo3::intern!(py, "__name__"))?.extract()?;

                    for ((root_pk, root_fields), hop_rows) in parsed_data {
                        let root_obj = materialize_model_row(
                            py,
                            cls,
                            &connection_name,
                            &name,
                            session_id.as_deref(),
                            use_identity_map,
                            root_pk,
                            root_fields,
                            &py_col_names,
                            &converters,
                            None,
                        )?;

                        // Walk the hops parent-before-child, tracking this row's
                        // materialized node per path. A loaded-`None` (or a
                        // parent skipped under one) ends its chain: deeper hops
                        // have nothing to attach to.
                        let mut loaded: HashMap<&[String], Option<Bound<'_, PyAny>>> =
                            HashMap::new();
                        for ((hop, ctx), (hop_pk, hop_fields)) in
                            include_hops.iter().zip(&hop_ctx).zip(hop_rows)
                        {
                            let parent = if hop.parent_path.is_empty() {
                                Some(root_obj.clone())
                            } else {
                                match loaded.get(hop.parent_path.as_slice()) {
                                    Some(Some(obj)) => Some(obj.clone()),
                                    _ => None,
                                }
                            };
                            let Some(parent) = parent else { continue };
                            if hop_pk.is_none() {
                                // The LEFT join matched no row. A NULL key
                                // loads `None` (truthful to the declared
                                // `| None` type). A key whose row is gone, or
                                // hidden by row security, leaves the relation
                                // unloaded, holding the key (ADR-0063). Either
                                // way the root row is retained and the chain
                                // ends here.
                                let key = foreign_key_of(py, &parent, &hop.relation)?;
                                let unloaded = match key {
                                    Some(key) => Some(unloaded_for_key(
                                        py,
                                        &ctx.cls,
                                        &ctx.identity,
                                        Some(&connection_name),
                                        session_id.as_deref(),
                                        use_identity_map,
                                        &key,
                                        &crate::hydration::UnloadedOrigin {
                                            model: &root_model_name,
                                            path: &hop.path.join("."),
                                            found_no_row: true,
                                        },
                                    )?),
                                    None => None,
                                };
                                crate::hydration::set_loaded_relation(
                                    py,
                                    &parent,
                                    &hop.relation,
                                    unloaded.as_ref(),
                                )?;
                                loaded.insert(hop.path.as_slice(), None);
                                continue;
                            }
                            let instance = materialize_model_row(
                                py,
                                &ctx.cls,
                                &connection_name,
                                &ctx.identity,
                                session_id.as_deref(),
                                use_identity_map,
                                hop_pk,
                                hop_fields,
                                &ctx.py_col_names,
                                &ctx.converters,
                                None,
                            )?;
                            crate::hydration::set_loaded_relation(
                                py,
                                &parent,
                                &hop.relation,
                                Some(&instance),
                            )?;
                            loaded.insert(hop.path.as_slice(), Some(instance));
                        }

                        results.append(root_obj)?;
                    }
                    Ok(results.into_any().unbind())
                });
            }

            let parsed_data = if let Some(fields) = &projected {
                record_rows_to_parsed_data(rows, fields, &schema_for_decode, &plan, &join_plan)?
            } else {
                typed_rows_to_parsed_data(rows, &schema_for_decode, pk_for_decode)
            };

            // [DEBUG-1221] idea e: hand the decoded rows to the event loop thread.
            static ON_LOOP: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
            if record_cls_py.is_none()
                && *ON_LOOP.get_or_init(|| std::env::var("FERRO_1221_LOOP").map_or(true, |v| v != "0"))
            {
                let pending = PendingRows {
                    inner: std::sync::Mutex::new(Some(PendingInner {
                        cls: cls_py,
                        connection_name: connection_name.clone(),
                        name: name.clone(),
                        session_id: session_id.clone(),
                        use_identity_map,
                        rows: parsed_data,
                    })),
                };
                return Python::attach(|py| Ok(Py::new(py, pending)?.into_any()));
            }

            Python::attach(|py| {
                let results = pyo3::types::PyList::empty(py);
                let cls = cls_py.bind(py);

                let mut py_col_names = HashMap::new();
                if let Some(first_row) = parsed_data.first() {
                    for (col_name, _) in &first_row.1 {
                        py_col_names.insert(
                            col_name.clone(),
                            pyo3::types::PyString::new(py, col_name).unbind(),
                        );
                    }
                }

                if let Some(record_cls) = record_cls_py {
                    // Record path (#279): direct-to-dict record construction,
                    // deliberately bypassing the identity map — no lookup, no
                    // insert, no refresh of live instances. The hydration converters are
                    // built per OUTPUT field name from each source column's
                    // OWNING model (#293) — the root's for plain fields, the hop
                    // class's for traversed ones — so a projected enum column
                    // hydrates the same enum member as full hydration would
                    // (decode parity, FF-C C4), aliases included.
                    // Validated when the plan was parsed; an error rather than a
                    // panic because panics cross the FFI boundary (I-3).
                    let fields_spec = projected.as_ref().ok_or_else(|| {
                        pyo3::exceptions::PyRuntimeError::new_err(
                            "Query plan builds records but projects no fields for them",
                        )
                    })?;
                    let record_converters = record_field_converters_for(
                        py,
                        cls,
                        fields_spec,
                        hop_classes_py.as_ref(),
                        &join_plan,
                    )?;
                    let record_cls = record_cls.bind(py);
                    for (_, fields) in parsed_data {
                        let record = crate::hydration::hydrate_record_instance(
                            py,
                            record_cls,
                            fields,
                            &py_col_names,
                            &record_converters,
                        )?;
                        results.append(record)?;
                    }
                    return Ok(results.into_any().unbind());
                }

                // The MODEL's hydration converters for full hydration (FF-C C4).
                let converters = crate::hydration::field_converters_for(py, cls)?;
                let row_plan = parsed_data
                    .first()
                    .map(|(_, first)| crate::hydration::RowPlan::new(py, cls, first, &converters));

                for (row_pk_val, fields) in parsed_data {
                    let instance = materialize_model_row(
                        py,
                        cls,
                        &connection_name,
                        &name,
                        session_id.as_deref(),
                        use_identity_map,
                        row_pk_val,
                        fields,
                        &py_col_names,
                        &converters,
                        row_plan.as_ref(),
                    )?;
                    results.append(instance)?;
                }
                Ok(results.into_any().unbind())
            })
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// [DEBUG-1221] idea e: decoded rows waiting to be built on the caller's thread.
#[pyclass(module = "ferro._core")]
pub struct PendingRows {
    inner: std::sync::Mutex<Option<PendingInner>>,
}

struct PendingInner {
    cls: Py<PyAny>,
    connection_name: String,
    name: String,
    session_id: Option<String>,
    use_identity_map: bool,
    rows: Vec<ParsedRow>,
}

#[pymethods]
impl PendingRows {
    /// Build the instances, on the thread that calls this.
    fn hydrate(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let inner = self
            .inner
            .lock()
            .map_err(|_| pyo3::exceptions::PyRuntimeError::new_err("pending rows lock poisoned"))?
            .take()
            .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("rows already built"))?;
        let cls = inner.cls.bind(py);
        let results = pyo3::types::PyList::empty(py);
        let mut py_col_names = HashMap::new();
        if let Some(first_row) = inner.rows.first() {
            for (col_name, _) in &first_row.1 {
                py_col_names.insert(col_name.clone(), pyo3::types::PyString::new(py, col_name).unbind());
            }
        }
        let converters = crate::hydration::field_converters_for(py, cls)?;
        let row_plan = inner
            .rows
            .first()
            .map(|(_, first)| crate::hydration::RowPlan::new(py, cls, first, &converters));
        for (row_pk_val, fields) in inner.rows {
            let instance = materialize_model_row(
                py,
                cls,
                &inner.connection_name,
                &inner.name,
                inner.session_id.as_deref(),
                inner.use_identity_map,
                row_pk_val,
                fields,
                &py_col_names,
                &converters,
                row_plan.as_ref(),
            )?;
            results.append(instance)?;
        }
        Ok(results.into_any().unbind())
    }
}

/// Parse and check a count's plan, and name its statement-log records:
/// `"count"`, or `"exists"` when the count answers `exists()`.
///
/// # Errors
/// `PyValueError` for an unknown `operation` or a plan a count cannot run.
fn count_plan(query_ir_json: &str, operation: &str) -> PyResult<(QueryPlan, &'static str)> {
    let operation: &'static str = match operation {
        "count" => "count",
        "exists" => "exists",
        other => {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "count_filtered operation must be 'count' or 'exists', got {other:?}"
            )));
        }
    };
    let plan = query_plan_from_ir_json(query_ir_json)?;
    validate_paging_shape(&plan, "count")?;
    validate_set_shape(&plan, "count")?;
    // count() is unaffected by projection (PRD #277 verb table): the Python
    // builder always emits root_instances on count payloads, projected or not.
    reject_unsupported_materialization(&plan, "count_filtered")?;
    Ok((plan, operation))
}

/// Build the `SELECT COUNT(*)` that `count()` and `exists()` send: the
/// one build [`count_filtered`] and [`render_count`] share. On Postgres
/// it reads the root's and each hop table's cached catalog.
///
/// # Errors
/// `PyRuntimeError` for an unregistered model or a failed catalog probe;
/// `PyTypeError` / `PyValueError` for a value or relation path the plan
/// cannot render.
async fn build_count(
    plan: &mut QueryPlan,
    name: &str,
    engine: &EngineHandle,
    exec: Executor<'_>,
    backend: Dialect,
) -> PyResult<BuiltStatement> {
    let schema = crate::state::registered_model(name)?;
    let table_name = schema.table_name.clone();
    plan.postgres_enum_udt = postgres_table_catalog(&table_name, engine, exec, backend)
        .await?
        .enum_udt
        .clone();

    // Relation-traversal JOINs render into the COUNT the same as the SELECT
    // (#270). Plain COUNT(*), no DISTINCT: forward-FK hops are many-to-one and
    // never multiply root rows, so count() equals the matching root-row count.
    // Build the plan up front and resolve each hop table's registration +
    // enum catalog before conditions bind (#270 critical).
    let m2m_join_table = plan.m2m.as_ref().map(|m2m| m2m.join_table.clone());
    let reserved: Vec<&str> = m2m_join_table.as_deref().into_iter().collect();
    let join_plan = query_join_plan(plan, &table_name, &reserved)?;
    populate_hop_bind_context(plan, &join_plan, engine, exec, backend).await?;
    let m2m_join = match &plan.m2m {
        Some(m2m) => Some(join_bind_context(&m2m.join_table, engine, exec, backend).await?),
        None => None,
    };
    let (sql, values) = {
        let mut select = Query::select();
        select.expr(Expr::cust("COUNT(*)"));

        if let Some((m2m, (join, catalog))) = plan.m2m.as_ref().zip(m2m_join.as_ref()) {
            let join_table = Alias::new(&m2m.join_table);
            let source_col = Alias::new(&m2m.source_col);
            let target_col = Alias::new(&m2m.target_col);

            // We need the PK name of the target table to join
            let pk_name = schema
                .meta
                .pk_col
                .clone()
                .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("No primary key"))?;

            select.from(Alias::new(&table_name));
            select.inner_join(
                join_table.clone(),
                Expr::col((Alias::new(&table_name), Alias::new(pk_name)))
                    .equals((join_table.clone(), target_col.clone())),
            );
            select.and_where(Expr::col((join_table.clone(), source_col.clone())).eq(
                join_key_expr(join, catalog, &m2m.source_col, &m2m.source_id, backend)?,
            ));
        } else {
            select.from(Alias::new(&table_name));
        }

        apply_relation_joins(&mut select, &join_plan)?;

        // WHERE columns qualified by their relation-path alias (see fetch_filtered).
        select.cond_where(query_condition_with_joins(
            plan,
            backend,
            &table_name,
            &join_plan,
        )?);
        sea_query_build_for_backend!(select, backend)
    };
    Ok(BuiltStatement::from_sea(sql, &values))
}

/// Return the number of rows matching a filtered query.
///
/// Args:
///     name (str): Model class name.
///     query_ir_json (str): Serialized Query IR envelope JSON.
///     tx_id (str | None): Optional active transaction.
///     using (str | None): Connection override.
///     session_id (str | None): Session-scoped routing when set.
///     secret_values (Iterable[object]): The secret-typed literals the query
///         compiled with, masked in the statement log.
///     operation (str): `"count"`, or `"exists"` when the count answers
///         `exists()`; names the statement-log records.
///
/// Returns:
///     int: Row count.
///
/// # Errors
/// `PyRuntimeError` on registry, planning, or SQL failures; `PyValueError`
/// for an unknown `operation`.
#[pyfunction]
#[pyo3(signature = (name, query_ir_json, route, *, secret_values=None, operation="count"))]
pub fn count_filtered<'py>(
    py: Python<'py>,
    name: String,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
    operation: &str,
) -> PyResult<Bound<'py, PyAny>> {
    let (mut plan, operation) = count_plan(&query_ir_json, operation)?;
    let log = operation_log(py, operation, &route.get().connection_name, |py| {
        query_secret_values(py, &name, &plan, secret_values.as_ref())
    })?;

    let operation = async move {
        let r = route.get();
        let (_, engine, tx_conn, backend) = route_engine(r)?;

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Count failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let statement = build_count(&mut plan, &name, &engine, exec, backend).await?;
            let rows = exec
                .fetch_all(&statement.sql, &statement.binds)
                .await
                .map_err(|e| crate::errors::map_db_error("Count failed", e))?;
            let count = rows
                .first()
                .and_then(|row| row.values.first())
                .and_then(|(_, value)| value.as_i64())
                .unwrap_or(0);

            Ok(count)
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Register a live Python instance in the identity map for deduplication.
///
/// Args:
///     connection_name (str): Connection the instance belongs to.
///     name (str): Model class name.
///     pk_val (str): Stringified primary key.
///     obj (PyAny): Model instance to cache.
///
/// Returns:
///     None
///
/// # Errors
/// `PyRuntimeError` when the identity map cannot be updated.
#[pyfunction]
#[pyo3(signature = (name, pk, obj, route))]
pub fn register_instance(
    py: Python<'_>,
    name: String,
    pk: String,
    obj: Py<PyAny>,
    route: Py<crate::state::RouteHandle>,
) -> PyResult<()> {
    let r = route.get();
    let (connection_name, engine, _, _) = route_engine(r)?;
    if engine.is_identity_map_enabled() {
        identity_map_insert(
            py,
            r.session_id.as_deref(),
            (connection_name, name, pk),
            obj.bind(py),
        )?;
    }
    Ok(())
}

/// The instance a forward relation reads as for one key (ADR-0063).
///
/// Looks the key up in the session's identity map: a held instance comes
/// back as that object, complete or not. Otherwise an unloaded instance is
/// built by the hydrator and registered under the key, so a later fetch of
/// the row fills the same object in place. Without a session (or with the
/// identity map off) the built instance is returned unregistered.
///
/// An include that found no row (`origin.found_no_row`) takes the held
/// instance too, so the session keeps one object per row; it marks the
/// instance as not found only when it is unloaded (a held complete instance
/// keeps the row the session last read).
#[allow(clippy::too_many_arguments)]
fn unloaded_for_key<'py>(
    py: Python<'py>,
    cls: &Bound<'py, PyAny>,
    identity: &str,
    connection_name: Option<&str>,
    session_id: Option<&str>,
    use_identity_map: bool,
    pk: &Bound<'py, PyAny>,
    origin: &crate::hydration::UnloadedOrigin<'_>,
) -> PyResult<Bound<'py, PyAny>> {
    let key = match connection_name {
        Some(connection_name) if use_identity_map && session_id.is_some() => Some((
            connection_name.to_string(),
            identity.to_string(),
            pk.str()?.to_string(),
        )),
        _ => None,
    };
    if let Some(key) = &key
        && let Some(held) = identity_map_get(py, session_id, key)?
    {
        let held = held.into_bound(py);
        if origin.found_no_row && crate::hydration::is_unloaded(py, &held)? {
            crate::hydration::mark_unloaded(py, &held, origin)?;
        }
        return Ok(held);
    }
    let instance =
        crate::hydration::hydrate_unloaded_instance(py, cls, connection_name, pk, origin)?;
    if let Some(key) = key {
        identity_map_insert(py, session_id, key, &instance)?;
    }
    Ok(instance)
}

/// The value a parent's forward relation key column holds, or `None` when it
/// is NULL. The column comes from the relation's spec, so both declaration
/// forms read it the same way.
///
/// # Errors
/// Any `PyErr` reading the spec or the column.
fn foreign_key_of<'py>(
    py: Python<'py>,
    parent: &Bound<'py, PyAny>,
    relation: &str,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let spec = parent
        .get_type()
        .getattr(pyo3::intern!(py, "__ferro_relation_specs__"))?
        .get_item(relation)?;
    let fk_column = spec.getattr(pyo3::intern!(py, "fk_column"))?;
    let key = parent.getattr(fk_column.cast::<pyo3::types::PyString>()?)?;
    Ok((!key.is_none()).then_some(key))
}

/// Read a forward relation for the first time: the session's instance for
/// `pk`, or an unloaded instance of `cls` holding it (ADR-0063).
///
/// Args:
///     cls (type): The relation's target model.
///     pk (Any): The key the parent's foreign-key column holds (not `None`).
///     relation (tuple[str, str]): The parent model's name and the relation
///         read, `("Player", "team")`, for the refusal message.
///     route (RouteHandle | None): The parent's route; `None` when no session
///         and no connection give one, and the instance is shared with nothing.
///
/// # Errors
/// `PyRuntimeError` when the target has no primary key, or a route with a
/// session names an unknown connection.
#[pyfunction]
#[pyo3(signature = (cls, pk, relation, route=None))]
pub fn unloaded_instance<'py>(
    py: Python<'py>,
    cls: Bound<'py, PyAny>,
    pk: Bound<'py, PyAny>,
    relation: (String, String),
    route: Option<Py<crate::state::RouteHandle>>,
) -> PyResult<Bound<'py, PyAny>> {
    let identity = crate::state::model_identity(&cls)?;
    let origin = crate::hydration::UnloadedOrigin {
        model: &relation.0,
        path: &relation.1,
        found_no_row: false,
    };
    let Some(route) = route else {
        return unloaded_for_key(py, &cls, &identity, None, None, false, &pk, &origin);
    };
    let r = route.get();
    // Only a session's identity map needs the engine: a sessionless read
    // builds the instance on the route's connection and registers nothing,
    // so it works after that connection is dropped.
    let use_identity_map = match r.session_id {
        Some(_) => route_engine(r)?.1.is_identity_map_enabled(),
        None => false,
    };
    unloaded_for_key(
        py,
        &cls,
        &identity,
        Some(&r.connection_name),
        r.session_id.as_deref(),
        use_identity_map,
        &pk,
        &origin,
    )
}

/// Remove one instance from the identity map.
///
/// Args:
///     connection_name (str): Connection the instance was loaded on.
///     name (str): Model class name.
///     pk_val (str): Stringified primary key.
///
/// Returns:
///     None
#[pyfunction]
#[pyo3(signature = (name, pk, route))]
pub fn evict_instance(
    name: String,
    pk: String,
    route: Py<crate::state::RouteHandle>,
) -> PyResult<()> {
    let r = route.get();
    let (connection_name, engine, _, _) = route_engine(r)?;
    if engine.is_identity_map_enabled() {
        identity_map_remove(r.session_id.as_deref(), &(connection_name, name, pk))?;
    }
    Ok(())
}

/// Deletes a record by its primary key.
#[pyfunction]
#[pyo3(signature = (name, pk_val, route))]
pub fn delete_record(
    py: Python<'_>,
    name: String,
    pk_val: String,
    route: Py<crate::state::RouteHandle>,
) -> PyResult<Bound<'_, PyAny>> {
    let log = operation_log(py, "delete", &route.get().connection_name, no_secrets)?;
    let operation = async move {
        let r = route.get();
        let (_, engine, tx_conn, backend) = route_engine(r)?;

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Delete failed",
        )
        .await?;

        let outcome = async {
            let schema = crate::state::registered_model(&name)?;
            let table_name = schema.table_name.clone();
            // ... sql ...
            let (sql, bind_values) = {
                let pk_name =
                    schema.meta.pk_col.clone().ok_or_else(|| {
                        pyo3::exceptions::PyRuntimeError::new_err("No primary key")
                    })?;
                let no_enum_udt = HashMap::new();
                let no_uuid = HashSet::new();
                let no_ts: HashMap<String, String> = HashMap::new();
                let pk_expr = schema_value_expr(
                    &schema,
                    &table_name,
                    &pk_name,
                    &serde_json::Value::String(pk_val),
                    &no_enum_udt,
                    &no_uuid,
                    &no_ts,
                    backend,
                )?;
                let (s, values) = sea_query_build_for_backend!(
                    Query::delete()
                        .from_table(Alias::new(&table_name))
                        .and_where(Expr::col(Alias::new(&pk_name)).eq(pk_expr)),
                    backend
                );
                (s, values)
            };

            execute_statement_with_optional_tx(&engine, scope.connection(), &sql, &bind_values.0)
                .await
                .map_err(|e| crate::errors::map_db_error("Delete failed", e))?;

            Ok(true)
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Parse and check a query delete's plan.
///
/// With `relation_paths` the plan is a count's, whose conditions may read
/// relation paths: [`build_delete`] renders them as a correlated `EXISTS`.
///
/// # Errors
/// `PyValueError` for a plan a delete cannot run: paging, a traversal (but
/// with `relation_paths`), a many-to-many owner, a projection or a `SET`.
fn delete_plan(query_ir_json: &str, relation_paths: bool) -> PyResult<QueryPlan> {
    let plan = query_plan_from_ir_json(query_ir_json)?;
    validate_set_shape(&plan, "delete")?;
    if relation_paths {
        validate_paging_shape(&plan, "count")?;
        if plan.m2m.is_some() {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "a delete that reads relation paths cannot run over a many-to-many \
                 relation; unlink its rows with remove() or clear() instead",
            ));
        }
    } else {
        validate_paging_shape(&plan, "delete")?;
        reject_traversal_on_mutation(&plan, "delete")?;
    }
    reject_unsupported_materialization(&plan, "delete")?;
    Ok(plan)
}

/// Build the `DELETE` a query's `delete()` sends: the one build
/// [`delete_filtered`] and [`render_delete`] share. On Postgres it reads
/// the table's cached catalog.
///
/// With `relation_paths`, which only [`delete_reading_relations`] passes, a
/// predicate that reads a relation path is a
/// correlated `EXISTS` over the related rows (see [`related_rows`]), and
/// every other predicate stays on the row the statement deletes:
/// `DELETE FROM note WHERE note.id = $1 AND note.tenant_id = $2 AND EXISTS
/// (SELECT 1 FROM writer AS j1_writer WHERE j1_writer.id = note.writer_id
/// AND j1_writer.active = $3)`. One statement reads no other column and
/// takes no lock, and on Postgres a delete that waits on a row another
/// transaction changes evaluates the whole WHERE again on the row as that
/// transaction left it.
///
/// # Errors
/// `PyRuntimeError` for an unregistered model or a failed catalog probe;
/// `PyTypeError` / `PyValueError` for a value or relation path the plan
/// cannot render.
async fn build_delete(
    plan: &mut QueryPlan,
    name: &str,
    relation_paths: bool,
    engine: &EngineHandle,
    exec: Executor<'_>,
    backend: Dialect,
) -> PyResult<BuiltStatement> {
    let table_name = crate::state::registered_model(name)?.table_name.clone();
    plan.postgres_enum_udt = postgres_table_catalog(&table_name, engine, exec, backend)
        .await?
        .enum_udt
        .clone();
    // The relation joins, resolved before any statement is built: a
    // sea-query statement is not `Send`, so none may live across an await.
    let joined = if relation_paths {
        let join_plan = query_join_plan(plan, &table_name, &[])?;
        populate_hop_bind_context(plan, &join_plan, engine, exec, backend).await?;
        Some(join_plan).filter(|join_plan| !join_plan.renders.is_empty())
    } else {
        None
    };
    let (sql, values) = delete_statement(plan, &table_name, joined.as_ref(), backend)?;
    Ok(BuiltStatement::from_sea(sql, &values))
}

/// The `DELETE` [`build_delete`] sends, once the plan's catalog and relation
/// joins are resolved: `joined` is the join plan of a plan that reads
/// relation paths, `None` for one that reads its own columns alone.
fn delete_statement(
    plan: &QueryPlan,
    table_name: &str,
    joined: Option<&JoinPlan>,
    backend: Dialect,
) -> PyResult<(String, sea_query::Values)> {
    let mut delete = Query::delete();
    delete.from_table(Alias::new(table_name));
    // Qualified by the root table alias (#269): both dialects accept
    // `table.column` in `DELETE ... WHERE`, and uniform qualification
    // across every walker avoids retrofitting the mutating paths when
    // joins reach them later.
    match joined {
        Some(join_plan) => {
            let (own, related) = plan.split_by_relation_path();
            let mut condition = query_condition_for_backend(&own, backend, Some(table_name))?;
            if !related.where_clause.is_empty() {
                condition = condition.add(Expr::exists(related_rows(
                    &related, backend, table_name, join_plan,
                )?));
            }
            delete.cond_where(condition);
        }
        None => {
            delete.cond_where(query_condition_for_backend(
                plan,
                backend,
                Some(table_name),
            )?);
        }
    }
    Ok(sea_query_build_for_backend!(delete, backend))
}

/// The related rows a delete's relation-path predicates read, as a subquery
/// correlated on the deleted row's own columns: the first hop matches the
/// root's foreign-key column, and a root leaf reads the root row itself, so
/// the subquery is evaluated again for each row version the delete meets.
///
/// # Errors
/// `PyValueError` for a left-joined hop, whose missing row an `EXISTS`
/// cannot stand for, or a predicate the plan cannot render.
fn related_rows(
    plan: &QueryPlan,
    backend: Dialect,
    root_table: &str,
    join_plan: &JoinPlan,
) -> PyResult<SelectStatement> {
    let mut rows = Query::select();
    rows.expr(Expr::cust("1"));
    let mut condition = Condition::all();
    for (i, edge) in join_plan.renders.iter().enumerate() {
        if relation_join_type(edge)? != JoinType::InnerJoin {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "a delete reads a relation path through an inner join only, and \
                 this query left-joins {}; filter on the relation with where() \
                 instead of left_join()",
                edge.to_table
            )));
        }
        let on = Expr::col((Alias::new(&edge.alias), Alias::new(&edge.to_column)))
            .equals((Alias::new(&edge.prev_alias), Alias::new(&edge.from_column)));
        if i == 0 {
            rows.from_as(Alias::new(&edge.to_table), Alias::new(&edge.alias));
            condition = condition.add(on);
        } else {
            rows.join_as(
                JoinType::InnerJoin,
                Alias::new(&edge.to_table),
                Alias::new(&edge.alias),
                on,
            );
        }
    }
    rows.cond_where(condition.add(query_condition_with_joins(
        plan, backend, root_table, join_plan,
    )?));
    Ok(rows)
}

/// Delete rows matching a filtered query.
///
/// Args:
///     name (str): Model class name.
///     query_ir_json (str): Serialized Query IR envelope JSON.
///     route (RouteHandle): The resolved route.
///     secret_values (Iterable[object]): The secret-typed literals the query
///         compiled with, masked in the log.
///
/// Returns:
///     int: Rows deleted.
///
/// # Errors
/// `PyRuntimeError` on planning or execute failure.
#[pyfunction]
#[pyo3(signature = (name, query_ir_json, route, *, secret_values=None))]
pub fn delete_filtered<'py>(
    py: Python<'py>,
    name: String,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    send_delete(py, name, query_ir_json, route, secret_values, false)
}

/// Delete rows matching a count's query, whose conditions may read relation
/// paths: each such predicate is a correlated `EXISTS` (see
/// [`build_delete`]). Only the REST resource's delete calls it.
///
/// Args:
///     name (str): Model class name.
///     query_ir_json (str): Serialized Query IR envelope JSON of a count.
///     route (RouteHandle): The resolved route.
///     secret_values (Iterable[object]): The secret-typed literals the query
///         compiled with, masked in the log.
///
/// Returns:
///     int: Rows deleted.
///
/// # Errors
/// `PyRuntimeError` on planning or execute failure; `PyValueError` for a
/// paged query, a many-to-many owner or a left-joined relation path.
#[pyfunction]
#[pyo3(signature = (name, query_ir_json, route, *, secret_values=None))]
pub fn delete_reading_relations<'py>(
    py: Python<'py>,
    name: String,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    send_delete(py, name, query_ir_json, route, secret_values, true)
}

/// Send the `DELETE` [`build_delete`] builds, with or without
/// `relation_paths`, and clear the model from the identity map.
fn send_delete<'py>(
    py: Python<'py>,
    name: String,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
    relation_paths: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let mut plan = delete_plan(&query_ir_json, relation_paths)?;
    let log = operation_log(py, "delete", &route.get().connection_name, |py| {
        query_secret_values(py, &name, &plan, secret_values.as_ref())
    })?;

    let operation = async move {
        let r = route.get();
        let (_, engine, tx_conn, backend) = route_engine(r)?;
        let session_id = r.session_id.clone();

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Delete failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let statement =
                build_delete(&mut plan, &name, relation_paths, &engine, exec, backend).await?;
            let rows_affected = exec
                .execute(&statement.sql, &statement.binds)
                .await
                .map_err(|e| crate::errors::map_db_error("Delete failed", e))?;

            // After bulk delete, we MUST clear the Identity Map for this model to avoid stale objects
            // Re-acquire the GIL before accessing identity map (async context has no GIL).
            if engine.is_identity_map_enabled() {
                pyo3::Python::attach(|_py| {
                    identity_map_retain_model(session_id.as_deref(), &name)
                })?;
            }

            Ok(rows_affected)
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Parse and check a query update's plan against the model it names.
///
/// # Errors
/// `PyValueError` for a plan an update cannot run (no `SET`, paging, a
/// traversal, a projection) or one declaring another model than `name`.
fn update_plan(name: &str, query_ir_json: &str) -> PyResult<QueryPlan> {
    let plan = query_plan_from_ir_json(query_ir_json)?;
    validate_set_shape(&plan, "update")?;
    if name != plan.model_name {
        return Err(pyo3::exceptions::PyValueError::new_err(format!(
            "update model identity mismatch: argument {name:?}, QueryIR declares {:?}",
            plan.model_name
        )));
    }
    validate_paging_shape(&plan, "update")?;
    reject_traversal_on_mutation(&plan, "update")?;
    reject_unsupported_materialization(&plan, "update")?;
    Ok(plan)
}

/// Build the `UPDATE` a query's `update()` sends, from either form (the
/// keyword literals or the recipe, both already in the plan's `SET`):
/// the one build [`update_filtered`] and [`render_update`] share. On
/// Postgres it reads the table's cached catalog, whose column types
/// decide the `SET` binds' casts.
///
/// # Errors
/// `PyRuntimeError` for an unregistered model or a failed catalog probe;
/// `PyTypeError` / `PyValueError` for a value or relation path the plan
/// cannot render.
async fn build_update(
    plan: &mut QueryPlan,
    name: &str,
    engine: &EngineHandle,
    exec: Executor<'_>,
    backend: Dialect,
) -> PyResult<BuiltStatement> {
    let schema = crate::state::registered_model(name)?;
    let table_name = schema.table_name.clone();
    let catalog = postgres_table_catalog(&table_name, engine, exec, backend).await?;
    let TableCatalog {
        enum_udt,
        uuid_columns,
        ts_cast,
        ..
    } = &*catalog;
    refuse_storage_mismatch(
        &schema,
        &catalog,
        plan.set_assignments.iter().map(|a| a.column.as_str()),
    )?;
    plan.postgres_enum_udt = enum_udt.clone();
    let (sql, values) = {
        // Qualified by the root table alias (#269) — same rationale as
        // `delete_filtered` above. SET columns stay bare: SQL forbids
        // qualified column names on the left of `SET` assignments.
        let mut update = UpdateStatement::new()
            .table(Alias::new(&table_name))
            .cond_where(query_condition_for_backend(
                plan,
                backend,
                Some(&table_name),
            )?)
            .to_owned();
        for assignment in &plan.set_assignments {
            let key = &assignment.column;
            update.value(
                Alias::new(key),
                set_value_to_expr(
                    &schema,
                    &table_name,
                    key,
                    &assignment.value,
                    enum_udt,
                    uuid_columns,
                    ts_cast,
                    backend,
                )?,
            );
        }
        sea_query_build_for_backend!(update, backend)
    };
    Ok(BuiltStatement::from_sea(sql, &values))
}

/// Update rows matching a filtered query using its canonical QueryIR SET section.
///
/// Args:
///     name (str): Model class name.
///     query_ir_json (str): Serialized Query IR envelope JSON.
///     tx_id (str | None): Optional active transaction.
///     using (str | None): Connection override.
///     session_id (str | None): Session-scoped routing when set.
///
/// Returns:
///     int: Rows updated. Clears the identity map for the model when enabled.
///
/// # Errors
/// `PyTypeError` for unbindable column values; `PyRuntimeError` on execute failure.
#[pyfunction]
#[pyo3(signature = (name, query_ir_json, route, *, secret_values=None))]
pub fn update_filtered<'py>(
    py: Python<'py>,
    name: String,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut plan = update_plan(&name, &query_ir_json)?;
    let log = operation_log(py, "update", &route.get().connection_name, |py| {
        query_secret_values(py, &name, &plan, secret_values.as_ref())
    })?;
    let operation = async move {
        let r = route.get();
        let (_, engine, tx_conn, backend) = route_engine(r)?;
        let session_id = r.session_id.clone();

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Update failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            // A SET with `+` / `-` computes values of its own, so an overflow
            // may be its own and not a generated column's.
            let computes = plan.set_assignments.iter().any(|set| {
                matches!(
                    set.value,
                    ferro_schema_ir::QueryValueExpr::Add { .. }
                        | ferro_schema_ir::QueryValueExpr::Sub { .. }
                )
            });
            let model = crate::state::registered_model(&name)?;
            let write = crate::errors::GeneratedWrite {
                table: &model.table_name,
                generated: &model.meta.generated_cols,
                checks: &model.meta.computing_checks,
                computes,
            };
            let statement = build_update(&mut plan, &name, &engine, exec, backend).await?;
            let rows_affected = exec
                .execute(&statement.sql, &statement.binds)
                .await
                .map_err(|e| crate::errors::map_write_error("Update failed", e, Some(&write)))?;

            // After bulk update, we MUST clear the Identity Map for this model to avoid stale objects
            // Re-acquire the GIL before accessing identity map (async context has no GIL).
            if engine.is_identity_map_enabled() {
                pyo3::Python::attach(|_py| {
                    identity_map_retain_model(session_id.as_deref(), &name)
                })?;
            }

            Ok(rows_affected)
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// A rendering entry's answer: the statement's SQL, its parameters as the
/// statement log shows them (`None` where masked), the mask and the
/// dialect's name.
///
/// # Errors
/// The `PyErr` from converting a bind to Python.
fn rendered_parts(
    statement: &BuiltStatement,
    secrets: &SecretValues,
    backend: Dialect,
) -> PyResult<Py<PyAny>> {
    use pyo3::IntoPyObjectExt;
    let mask = secrets.mask(&statement.binds);
    Python::attach(|py| {
        let (params, mask) = crate::sql_log::shown_params(py, &statement.binds, &mask)?;
        Ok(pyo3::types::PyTuple::new(
            py,
            [
                statement.sql.as_str().into_bound_py_any(py)?,
                params.into_any(),
                mask.into_any(),
                crate::sql_log::dialect_name(backend).into_bound_py_any(py)?,
            ],
        )?
        .into_any()
        .unbind())
    })
}

/// Render one query statement for `route` without sending it: resolve the
/// route's engine, take its connection the way the call would but open no
/// transaction of its own (a session's pinned connection, or the open
/// `transaction()`'s, still serves the catalog probe), and run `build`.
/// Only a first-touch catalog probe reaches the database.
macro_rules! render_on_route {
    ($route:expr, $secrets:expr, |$engine:ident, $exec:ident, $backend:ident| $build:expr) => {{
        let r = $route.get();
        let (_, engine, tx_conn, $backend) = route_engine(r)?;
        let scope = OperationScope::unwrapped(&engine, r.session_id.as_deref(), tx_conn).await?;
        let built = {
            let $engine: &EngineHandle = &engine;
            let $exec = Executor::new(scope.connection(), &engine);
            $build.await
        };
        let statement = scope.finish(built).await?;
        rendered_parts(&statement, &$secrets, $backend)
    }};
}

/// Render the `SELECT` [`fetch_filtered`] would send for the same
/// arguments, without sending it (`all()` / `first()` `.sql()`).
///
/// Args:
///     cls (PyAny): The Python model class.
///     query_ir_json (str): The serialized QueryIR envelope JSON.
///     route (RouteHandle): The resolved route.
///     record_cls (PyAny | None): As for `fetch_filtered`.
///     hop_classes (dict[str, type] | None): As for `fetch_filtered`.
///     secret_values (Iterable[object]): The secret-typed literals the query
///         compiled with, masked in the answer.
///     for_update (bool): As for `fetch_filtered`; rendering sends nothing,
///         so it needs no transaction.
///     no_key_update (bool): As for `fetch_filtered`.
///
/// Returns:
///     tuple[str, tuple, tuple[bool, ...], str]: The SQL, the parameters
///     (`None` where masked), the mask and the dialect.
///
/// # Errors
/// The errors `fetch_filtered` raises before it sends, but for a lock's
/// refusal of its transaction.
#[pyfunction]
#[pyo3(signature = (
    cls, query_ir_json, route, record_cls=None, hop_classes=None, *, secret_values=None,
    for_update=false, no_key_update=false
))]
#[allow(clippy::too_many_arguments)]
pub fn render_fetch<'py>(
    py: Python<'py>,
    cls: Bound<'py, PyAny>,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    record_cls: Option<Bound<'py, PyAny>>,
    hop_classes: Option<Bound<'py, pyo3::types::PyDict>>,
    secret_values: Option<Bound<'py, PyAny>>,
    for_update: bool,
    no_key_update: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let lock = row_lock(for_update, no_key_update);
    let name = crate::state::model_identity(&cls)?;
    let (mut plan, request) = fetch_request(&query_ir_json, record_cls, hop_classes)?;
    let secrets = query_secret_values(py, &name, &plan, secret_values.as_ref())?;
    let log = operation_log(py, "fetch", &route.get().connection_name, no_secrets)?;
    let rendering = async move {
        render_on_route!(route, secrets, |engine, exec, backend| async {
            build_fetch(
                &mut plan,
                &name,
                request.include_paths.as_deref(),
                request.projected.as_deref(),
                lock,
                engine,
                exec,
                backend,
            )
            .await
            .map(|built| built.statement)
        })
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, rendering))
}

/// Render the `SELECT COUNT(*)` [`count_filtered`] would send for the same
/// arguments, without sending it (`count()` / `exists()` `.sql()`).
///
/// Args:
///     name (str): Model class name.
///     query_ir_json (str): Serialized Query IR envelope JSON.
///     route (RouteHandle): The resolved route.
///     secret_values (Iterable[object]): The secret-typed literals the query
///         compiled with, masked in the answer.
///     operation (str): `"count"` or `"exists"`, as for `count_filtered`.
///
/// Returns:
///     tuple[str, tuple, tuple[bool, ...], str]: The SQL, the parameters
///     (`None` where masked), the mask and the dialect.
///
/// # Errors
/// The errors `count_filtered` raises before it sends.
#[pyfunction]
#[pyo3(signature = (name, query_ir_json, route, *, secret_values=None, operation="count"))]
pub fn render_count<'py>(
    py: Python<'py>,
    name: String,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
    operation: &str,
) -> PyResult<Bound<'py, PyAny>> {
    let (mut plan, operation) = count_plan(&query_ir_json, operation)?;
    let secrets = query_secret_values(py, &name, &plan, secret_values.as_ref())?;
    let log = operation_log(py, operation, &route.get().connection_name, no_secrets)?;
    let rendering = async move {
        render_on_route!(route, secrets, |engine, exec, backend| build_count(
            &mut plan, &name, engine, exec, backend
        ))
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, rendering))
}

/// Render the `UPDATE` [`update_filtered`] would send for the same
/// arguments, without sending it (`update()` `.sql()`).
///
/// Args:
///     name (str): Model class name.
///     query_ir_json (str): Serialized Query IR envelope JSON.
///     route (RouteHandle): The resolved route.
///     secret_values (Iterable[object]): The secret-typed literals the query
///         compiled with, masked in the answer.
///
/// Returns:
///     tuple[str, tuple, tuple[bool, ...], str]: The SQL, the parameters
///     (`None` where masked), the mask and the dialect.
///
/// # Errors
/// The errors `update_filtered` raises before it sends.
#[pyfunction]
#[pyo3(signature = (name, query_ir_json, route, *, secret_values=None))]
pub fn render_update<'py>(
    py: Python<'py>,
    name: String,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut plan = update_plan(&name, &query_ir_json)?;
    let secrets = query_secret_values(py, &name, &plan, secret_values.as_ref())?;
    let log = operation_log(py, "update", &route.get().connection_name, no_secrets)?;
    let rendering = async move {
        render_on_route!(route, secrets, |engine, exec, backend| build_update(
            &mut plan, &name, engine, exec, backend
        ))
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, rendering))
}

/// Render the `DELETE` [`delete_filtered`] would send for the same
/// arguments, without sending it (`delete()` `.sql()`).
///
/// Args:
///     name (str): Model class name.
///     query_ir_json (str): Serialized Query IR envelope JSON.
///     route (RouteHandle): The resolved route.
///     secret_values (Iterable[object]): The secret-typed literals the query
///         compiled with, masked in the answer.
///
/// Returns:
///     tuple[str, tuple, tuple[bool, ...], str]: The SQL, the parameters
///     (`None` where masked), the mask and the dialect.
///
/// # Errors
/// The errors `delete_filtered` raises before it sends.
#[pyfunction]
#[pyo3(signature = (name, query_ir_json, route, *, secret_values=None))]
pub fn render_delete<'py>(
    py: Python<'py>,
    name: String,
    query_ir_json: String,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut plan = delete_plan(&query_ir_json, false)?;
    let secrets = query_secret_values(py, &name, &plan, secret_values.as_ref())?;
    let log = operation_log(py, "delete", &route.get().connection_name, no_secrets)?;
    let rendering = async move {
        render_on_route!(route, secrets, |engine, exec, backend| build_delete(
            &mut plan, &name, false, engine, exec, backend
        ))
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, rendering))
}

/// Insert many-to-many association rows into a join table.
///
/// Args:
///     join_table (str): Association table name.
///     source_col (str): FK column for the source model.
///     target_col (str): FK column for the target model.
///     source_id: Source row primary key.
///     target_ids: Target row primary keys to link.
///     route (RouteHandle): The resolved route.
///     skip_linked (bool): Leave a pair that is already linked as it is
///         (`ON CONFLICT DO NOTHING` over the join table's unique pair)
///         instead of failing. Only the many-to-many membership routes ask
///         for it; `add()` refuses a duplicate.
///
/// Returns:
///     None
///
/// # Errors
/// `PyValueError` when an id is `None` or INSERT values are invalid; `PyRuntimeError` on execute failure.
#[pyfunction]
#[pyo3(signature = (
    join_table, source_col, target_col, source_id, target_ids, route, *, skip_linked=false
))]
#[allow(clippy::too_many_arguments)]
pub fn add_m2m_links<'py>(
    py: Python<'py>,
    join_table: String,
    source_col: String,
    target_col: String,
    source_id: Bound<'py, PyAny>,
    target_ids: Vec<Bound<'py, PyAny>>,
    route: Py<crate::state::RouteHandle>,
    skip_linked: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let s_id = py_to_json_value(&source_id, &source_col)?;
    let t_ids = target_ids
        .iter()
        .map(|id| py_to_json_value(id, &target_col))
        .collect::<PyResult<Vec<_>>>()?;

    let log = operation_log(py, "m2m_add", &route.get().connection_name, no_secrets)?;
    let operation = async move {
        let r = route.get();
        let (_, engine, tx_conn, backend) = route_engine(r)?;

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Add M2M links failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let (join, catalog) = join_bind_context(&join_table, &engine, exec, backend).await?;

            let (sql, bind_values) = {
                let mut insert = InsertStatement::new()
                    .into_table(Alias::new(&join_table))
                    .columns(vec![Alias::new(&source_col), Alias::new(&target_col)])
                    .to_owned();

                for t_id in &t_ids {
                    insert
                        .values(vec![
                            join_key_expr(&join, &catalog, &source_col, &s_id, backend)?,
                            join_key_expr(&join, &catalog, &target_col, t_id, backend)?,
                        ])
                        .map_err(|e| {
                            pyo3::exceptions::PyValueError::new_err(format!(
                                "invalid M2M INSERT values: {e}"
                            ))
                        })?;
                }
                if skip_linked {
                    insert.on_conflict(
                        OnConflict::columns([Alias::new(&source_col), Alias::new(&target_col)])
                            .do_nothing()
                            .to_owned(),
                    );
                }
                sea_query_build_for_backend!(insert, backend)
            };

            execute_statement_with_optional_tx(&engine, scope.connection(), &sql, &bind_values.0)
                .await
                .map_err(|e| crate::errors::map_db_error("Add M2M links failed", e))?;

            Ok(())
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Delete specific many-to-many association rows from a join table.
///
/// Args:
///     join_table (str): Association table name.
///     source_col (str): FK column for the source model.
///     target_col (str): FK column for the target model.
///     source_id: Source row primary key.
///     target_ids: Target ids to unlink (must match existing rows).
///     tx_id (str | None): Optional active transaction.
///     using (str | None): Connection override.
///     session_id (str | None): Session-scoped routing when set.
///
/// Returns:
///     None
///
/// # Errors
/// `PyRuntimeError` on execute failure.
#[pyfunction]
#[pyo3(signature = (join_table, source_col, target_col, source_id, target_ids, route))]
#[allow(clippy::too_many_arguments)]
pub fn remove_m2m_links<'py>(
    py: Python<'py>,
    join_table: String,
    source_col: String,
    target_col: String,
    source_id: Bound<'py, PyAny>,
    target_ids: Vec<Bound<'py, PyAny>>,
    route: Py<crate::state::RouteHandle>,
) -> PyResult<Bound<'py, PyAny>> {
    let s_id = py_to_json_value(&source_id, &source_col)?;
    let t_ids = target_ids
        .iter()
        .map(|id| py_to_json_value(id, &target_col))
        .collect::<PyResult<Vec<_>>>()?;

    let log = operation_log(py, "m2m_remove", &route.get().connection_name, no_secrets)?;
    let operation = async move {
        let r = route.get();
        let (_, engine, tx_conn, backend) = route_engine(r)?;

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Remove M2M links failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let (join, catalog) = join_bind_context(&join_table, &engine, exec, backend).await?;

            let source = join_key_expr(&join, &catalog, &source_col, &s_id, backend)?;
            let targets = t_ids
                .iter()
                .map(|t_id| join_key_expr(&join, &catalog, &target_col, t_id, backend))
                .collect::<PyResult<Vec<_>>>()?;
            let (sql, bind_values) = sea_query_build_for_backend!(
                Query::delete()
                    .from_table(Alias::new(&join_table))
                    .and_where(Expr::col(Alias::new(&source_col)).eq(source))
                    .and_where(Expr::col(Alias::new(&target_col)).is_in(targets)),
                backend
            );

            execute_statement_with_optional_tx(&engine, scope.connection(), &sql, &bind_values.0)
                .await
                .map_err(|e| crate::errors::map_db_error("Remove M2M links failed", e))?;

            Ok(())
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Delete all many-to-many links for a source row from a join table.
///
/// Args:
///     join_table (str): Association table name.
///     source_col (str): FK column for the source model.
///     source_id: Source row primary key.
///     tx_id (str | None): Optional active transaction.
///     using (str | None): Connection override.
///     session_id (str | None): Session-scoped routing when set.
///
/// Returns:
///     None
///
/// # Errors
/// `PyRuntimeError` on execute failure.
#[pyfunction]
#[pyo3(signature = (join_table, source_col, source_id, route))]
pub fn clear_m2m_links<'py>(
    py: Python<'py>,
    join_table: String,
    source_col: String,
    source_id: Bound<'py, PyAny>,
    route: Py<crate::state::RouteHandle>,
) -> PyResult<Bound<'py, PyAny>> {
    let s_id = py_to_json_value(&source_id, &source_col)?;
    let log = operation_log(py, "m2m_clear", &route.get().connection_name, no_secrets)?;

    let operation = async move {
        let r = route.get();
        let (_, engine, tx_conn, backend) = route_engine(r)?;

        let scope = OperationScope::open(
            &engine,
            r.session_id.as_deref(),
            tx_conn,
            false,
            "Clear M2M links failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let (join, catalog) = join_bind_context(&join_table, &engine, exec, backend).await?;

            let source = join_key_expr(&join, &catalog, &source_col, &s_id, backend)?;
            let (sql, bind_values) = sea_query_build_for_backend!(
                Query::delete()
                    .from_table(Alias::new(&join_table))
                    .and_where(Expr::col(Alias::new(&source_col)).eq(source)),
                backend
            );

            execute_statement_with_optional_tx(&engine, scope.connection(), &sql, &bind_values.0)
                .await
                .map_err(|e| crate::errors::map_db_error("Clear M2M links failed", e))?;

            Ok(())
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// A per-column bind value for the schema-guided write path: either a
/// JSON-canonicalized value (routed through the unchanged `schema_bind_expr`
/// casting authority) or raw bytes (bound directly, so non-UTF-8 binary
/// survives).
#[derive(Debug)]
enum BindInput {
    Json(serde_json::Value),
    Bytes(Vec<u8>),
}

impl BindInput {
    fn is_json_null(&self) -> bool {
        matches!(self, BindInput::Json(serde_json::Value::Null))
    }
}

/// Decode one QueryIR SET value expression into the existing schema-guided
/// write input. Binary literals use a JSON byte array on the wire and become
/// native bytes again before bind lowering.
fn set_value_bind_input(value: &QueryValueExpr, col: &str) -> PyResult<BindInput> {
    match value {
        QueryValueExpr::Literal { value } if value.kind == "bytes" => {
            let items = value.value.as_array().ok_or_else(|| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "Invalid QueryIR bytes literal for SET column {col:?}: value must be an array"
                ))
            })?;
            let mut bytes = Vec::with_capacity(items.len());
            for item in items {
                let byte = item
                    .as_u64()
                    .filter(|n| *n <= u8::MAX as u64)
                    .ok_or_else(|| {
                        pyo3::exceptions::PyValueError::new_err(format!(
                            "Invalid QueryIR bytes literal for SET column {col:?}: \
                             every item must be an integer from 0 through 255"
                        ))
                    })?;
                bytes.push(byte as u8);
            }
            Ok(BindInput::Bytes(bytes))
        }
        QueryValueExpr::Literal { value } => {
            let valid = match value.kind.as_str() {
                "null" => value.value.is_null(),
                "bool" => value.value.is_boolean(),
                "int" => value.value.as_i64().is_some() || value.value.as_u64().is_some(),
                "float" => {
                    value.value.as_f64().is_some()
                        && value.value.as_i64().is_none()
                        && value.value.as_u64().is_none()
                }
                "string" => value.value.is_string(),
                "list" => value.value.is_array(),
                "object" => value.value.is_object(),
                _ => false,
            };
            if !valid {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "Invalid QueryIR literal for SET column {col:?}: kind {:?} does not match value {}",
                    value.kind, value.value
                )));
            }
            Ok(BindInput::Json(value.value.clone()))
        }
        QueryValueExpr::Column { .. } => Err(pyo3::exceptions::PyValueError::new_err(format!(
            "SET column {col:?} is a column-ref and must not be bound as a literal"
        ))),
        QueryValueExpr::Add { .. } | QueryValueExpr::Sub { .. } => {
            Err(pyo3::exceptions::PyValueError::new_err(format!(
                "SET column {col:?} is an arithmetic expression and must not be bound as a literal"
            )))
        }
        QueryValueExpr::Now => Err(pyo3::exceptions::PyValueError::new_err(format!(
            "SET column {col:?} is now and must not be bound as a literal"
        ))),
        QueryValueExpr::Merge { .. } => Err(pyo3::exceptions::PyValueError::new_err(format!(
            "SET column {col:?} is a merge expression and must not be bound as a literal"
        ))),
    }
}

/// Lower one SET value expression to a SeaQuery expr. Literals bind;
/// column refs stay column exprs; arithmetic is an operator tree;
/// ``now`` is the portable database clock (`CURRENT_TIMESTAMP`).
// Each argument is a distinct lookup the update lowering already holds; a
// context struct for this one private call site would only rename them.
#[allow(clippy::too_many_arguments)]
fn set_value_to_expr(
    schema: &crate::state::RegisteredModel,
    table_name: &str,
    target: &str,
    value: &QueryValueExpr,
    enum_udt: &HashMap<String, String>,
    uuid_columns: &HashSet<String>,
    ts_cast: &HashMap<String, String>,
    backend: Dialect,
) -> PyResult<SimpleExpr> {
    match value {
        QueryValueExpr::Literal { .. } => {
            let input = set_value_bind_input(value, target)?;
            bind_input_to_expr(
                schema,
                table_name,
                target,
                &input,
                enum_udt,
                uuid_columns,
                ts_cast,
                backend,
            )
        }
        QueryValueExpr::Column { column } => {
            if column.is_empty() {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "Invalid QueryIR column-ref SET for column {target:?}: \
                     source column must be a non-empty name"
                )));
            }
            Ok(Expr::col(Alias::new(column.as_str())).into())
        }
        QueryValueExpr::Add { left, right } => {
            let left_expr = set_value_to_expr(
                schema,
                table_name,
                target,
                left,
                enum_udt,
                uuid_columns,
                ts_cast,
                backend,
            )?;
            let right_expr = set_value_to_expr(
                schema,
                table_name,
                target,
                right,
                enum_udt,
                uuid_columns,
                ts_cast,
                backend,
            )?;
            Ok(left_expr.add(right_expr))
        }
        QueryValueExpr::Sub { left, right } => {
            let left_expr = set_value_to_expr(
                schema,
                table_name,
                target,
                left,
                enum_udt,
                uuid_columns,
                ts_cast,
                backend,
            )?;
            let right_expr = set_value_to_expr(
                schema,
                table_name,
                target,
                right,
                enum_udt,
                uuid_columns,
                ts_cast,
                backend,
            )?;
            Ok(left_expr.sub(right_expr))
        }
        QueryValueExpr::Now => Ok(Expr::cust("CURRENT_TIMESTAMP")),
        QueryValueExpr::Merge { left, right } => {
            if backend != Dialect::Postgres {
                return Err(pyo3::exceptions::PyTypeError::new_err(
                    ".merge() is Postgres-only (jsonb ||); SQLite is not supported",
                ));
            }
            let QueryValueExpr::Column { column } = left.as_ref() else {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "Invalid QueryIR merge SET for column {target:?}: \
                     left must be a column"
                )));
            };
            if column.is_empty() {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "Invalid QueryIR merge SET for column {target:?}: \
                     source column must be a non-empty name"
                )));
            }
            let input = set_value_bind_input(right, target)?;
            let BindInput::Json(patch) = input else {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "Invalid QueryIR merge SET for column {target:?}: \
                     patch must be a JSON object"
                )));
            };
            if !patch.is_object() {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "Invalid QueryIR merge SET for column {target:?}: \
                     patch must be a JSON object"
                )));
            }
            let quoted = column.replace('"', "");
            let left = Expr::cust(format!("COALESCE(\"{quoted}\"::jsonb, '{{}}'::jsonb)"));
            let right =
                Expr::value(SeaValue::String(Some(Box::new(patch.to_string())))).cast_as("jsonb");
            Ok(left.concatenate(right))
        }
    }
}

/// Convert a JSON-safe Python value (scalar or nested container) into a
/// `serde_json::Value`. `bytes` are handled by `bind_input_from_py` *before*
/// this is called; anything else that is not JSON-representable is rejected
/// with a clear `TypeError` (the Ferro-level error floor — AGENTS.md I-3, no
/// `unwrap`/`expect`).
fn py_to_json_value(value: &Bound<'_, PyAny>, col: &str) -> PyResult<serde_json::Value> {
    use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString};

    if value.is_none() {
        return Ok(serde_json::Value::Null);
    }
    // bool BEFORE int: in Python bool is a subtype of int.
    if let Ok(b) = value.cast::<PyBool>() {
        return Ok(serde_json::Value::Bool(b.is_true()));
    }
    if let Ok(i) = value.cast::<PyInt>() {
        if let Ok(n) = i.extract::<i64>() {
            return Ok(serde_json::Value::from(n));
        }
        if let Ok(n) = i.extract::<u64>() {
            return Ok(serde_json::Value::from(n));
        }
        return Err(pyo3::exceptions::PyValueError::new_err(format!(
            "Integer out of range for column '{col}'"
        )));
    }
    if let Ok(f) = value.cast::<PyFloat>() {
        let n = f.extract::<f64>()?;
        return serde_json::Number::from_f64(n)
            .map(serde_json::Value::Number)
            .ok_or_else(|| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "Non-finite float (NaN/Inf) for column '{col}'"
                ))
            });
    }
    if let Ok(s) = value.cast::<PyString>() {
        return Ok(serde_json::Value::String(s.extract::<String>()?));
    }
    if let Ok(list) = value.cast::<PyList>() {
        let mut arr = Vec::with_capacity(list.len());
        for item in list.iter() {
            arr.push(py_to_json_value(&item, col)?);
        }
        return Ok(serde_json::Value::Array(arr));
    }
    if let Ok(dict) = value.cast::<PyDict>() {
        let mut map = serde_json::Map::new();
        for (k, v) in dict.iter() {
            let key: String = k.extract().map_err(|_| {
                pyo3::exceptions::PyTypeError::new_err(format!(
                    "Non-string key in JSON value for column '{col}'"
                ))
            })?;
            map.insert(key, py_to_json_value(&v, col)?);
        }
        return Ok(serde_json::Value::Object(map));
    }
    Err(pyo3::exceptions::PyTypeError::new_err(format!(
        "Cannot bind value {} for column '{col}' (unsupported type). \
         Supported: str, int, float, bool, bytes, None, and JSON-safe dict/list.",
        value.repr()?
    )))
}

/// Marshal a single Python column value into a `BindInput`.
/// `bytes`/`bytearray` are preserved verbatim; everything else is JSON-canonicalized.
fn bind_input_from_py(value: &Bound<'_, PyAny>, col: &str) -> PyResult<BindInput> {
    use pyo3::types::{PyByteArray, PyBytes};

    if let Ok(b) = value.cast::<PyBytes>() {
        return Ok(BindInput::Bytes(b.as_bytes().to_vec()));
    }
    if let Ok(b) = value.cast::<PyByteArray>() {
        return Ok(BindInput::Bytes(b.to_vec()));
    }
    Ok(BindInput::Json(py_to_json_value(value, col)?))
}

/// Extract a Python row dict into an ordered column→`BindInput` list.
fn bind_inputs_from_py(map: &Bound<'_, pyo3::types::PyDict>) -> PyResult<Vec<(String, BindInput)>> {
    let mut out = Vec::with_capacity(map.len());
    for (k, v) in map.iter() {
        let key: String = k
            .extract()
            .map_err(|_| pyo3::exceptions::PyTypeError::new_err("Record keys must be strings"))?;
        let input = bind_input_from_py(&v, &key)?;
        out.push((key, input));
    }
    Ok(out)
}

/// Route a `BindInput` to a SeaQuery expression: raw bytes bind directly to
/// `SeaValue::Bytes`; everything else flows through the unchanged casting
/// authority (`schema_bind_expr`).
#[allow(clippy::too_many_arguments)]
fn bind_input_to_expr(
    model: &crate::state::RegisteredModel,
    table_name: &str,
    col_name: &str,
    input: &BindInput,
    enum_udt: &HashMap<String, String>,
    uuid_columns: &HashSet<String>,
    ts_cast: &HashMap<String, String>,
    backend: Dialect,
) -> PyResult<SimpleExpr> {
    match input {
        BindInput::Bytes(b) => Ok(Expr::value(SeaValue::Bytes(Some(Box::new(b.clone()))))),
        BindInput::Json(v) => crate::codec::schema_bind_expr(
            &model.codec_plan,
            table_name,
            col_name,
            v,
            enum_udt,
            uuid_columns,
            ts_cast,
            backend,
        ),
    }
}

/// Convert a Python primitive into an [`EngineBindValue`] for raw SQL bind parameters.
///
/// The Python wrapper (`src/ferro/raw.py:_marshal`) is responsible for richer
/// types (UUID, datetime, Decimal, Enum, dict, list); this helper accepts only the
/// primitive set and raises `TypeError` for anything else as a defensive guard.
///
/// Order matters: in Python, `bool` is a subtype of `int`, so we must check `bool`
/// before `i64` or `True`/`False` would round-trip as `1`/`0`.
///
/// **Raw-SQL boundary.** This is the documented exception to Ferro's typed-null
/// architectural rule (R3). The raw-SQL bind path has no schema or column-type
/// context -- the user supplies pre-built SQL text and bare Python values --
/// so Python `None` becomes [`NullKind::Untyped`]. Schema-driven emitters
/// (INSERT/UPDATE values, query-filter predicates, M2M target IDs) infer the
/// kind from column metadata and emit a typed null. See
/// `docs/solutions/patterns/typed-null-binds.md`.
///
/// [`NullKind::Untyped`]: crate::backend::NullKind::Untyped
fn python_to_engine_bind_value(
    val: &Bound<'_, PyAny>,
) -> PyResult<crate::backend::EngineBindValue> {
    use crate::backend::EngineBindValue;

    if val.is_none() {
        return Ok(EngineBindValue::Null(crate::backend::NullKind::Untyped));
    }
    if let Ok(b) = val.extract::<bool>() {
        return Ok(EngineBindValue::Bool(b));
    }
    if let Ok(i) = val.extract::<i64>() {
        return Ok(EngineBindValue::I64(i));
    }
    if let Ok(f) = val.extract::<f64>() {
        return Ok(EngineBindValue::F64(f));
    }
    if let Ok(s) = val.extract::<String>() {
        return Ok(EngineBindValue::String(s));
    }
    if let Ok(b) = val.extract::<Vec<u8>>() {
        return Ok(EngineBindValue::Bytes(b));
    }
    Err(pyo3::exceptions::PyTypeError::new_err(format!(
        "Unsupported raw SQL bind value: {}",
        val.repr()?
    )))
}

/// Look up a transaction connection by id, returning a sharper error than the
/// CRUD path's "Transaction not found" — this surface is reachable by users
/// who hold a `Transaction` handle past the end of `async with transaction():`.
fn get_raw_tx_conn(
    tx_id: Option<String>,
    session_id: Option<&str>,
) -> PyResult<Option<TransactionConnection>> {
    match tx_id {
        Some(id) => {
            let conn = tx_get(session_id, &id)?.map(|tx| tx.conn).ok_or_else(|| {
                pyo3::exceptions::PyRuntimeError::new_err(
                    "Transaction has already been closed or never existed",
                )
            })?;
            Ok(Some(conn))
        }
        None => Ok(None),
    }
}

/// Run a raw SQL statement and return rows_affected as an int.
///
/// Honors `tx_id` (looked up in [`TRANSACTION_REGISTRY`]); falls back to a
/// one-off pool connection when `tx_id` is `None`.
///
/// `autocommit` skips the implicit per-operation transaction a settings-bearing
/// session would otherwise wrap the statement in — for the statements Postgres
/// refuses to run inside a transaction block at all. Such a statement is not
/// tenant-scoped; see [`OperationScope::unwrapped`].
///
/// # Errors
/// - [`PyRuntimeError`](pyo3::exceptions::PyRuntimeError) on engine/transaction
///   lookup failure or DB error.
/// - [`PyTypeError`](pyo3::exceptions::PyTypeError) if any element of `args` is
///   not a supported primitive (the Python `_marshal` wrapper guarantees this
///   never trips in normal use).
#[pyfunction]
#[pyo3(signature = (sql, args, route, autocommit=false, *, secret_values=None))]
pub fn raw_execute<'py>(
    py: Python<'py>,
    sql: String,
    args: Vec<Bound<'py, PyAny>>,
    route: Py<crate::state::RouteHandle>,
    autocommit: bool,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let bind_values: Vec<EngineBindValue> = args
        .iter()
        .map(python_to_engine_bind_value)
        .collect::<PyResult<_>>()?;
    // Clone the route's fields before the future_into_py move (FF-D D3):
    // `Py<RouteHandle>` itself is Send/Sync and could be moved in directly,
    // but `get_raw_tx_conn` must run synchronously, before the async block,
    // to preserve its sharper "transaction already closed" error surface.
    let (route_connection_name, route_tx_id, route_session_id) = {
        let r = route.get();
        (
            r.connection_name.clone(),
            r.tx_id.clone(),
            r.session_id.clone(),
        )
    };
    let tx_conn = get_raw_tx_conn(route_tx_id, route_session_id.as_deref())?;
    let log = operation_log(py, "raw", &route_connection_name, |_| {
        python_secret_values(secret_values.as_ref())
    })?;

    let operation = async move {
        let engine = engine_for_connection(Some(route_connection_name))?;
        // `autocommit=True` is the caller telling us this statement cannot run
        // inside a transaction at all (`CREATE INDEX CONCURRENTLY`, `VACUUM`),
        // so the implicit settings wrap is skipped rather than making the
        // statement fail with 25001 the moment a session carries settings.
        let scope = if autocommit {
            OperationScope::unwrapped(&engine, route_session_id.as_deref(), tx_conn).await?
        } else {
            OperationScope::open(
                &engine,
                route_session_id.as_deref(),
                tx_conn,
                false,
                "Raw SQL execute failed",
            )
            .await?
        };
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let rows_affected = exec
                .execute(&sql, &bind_values)
                .await
                .map_err(|e| crate::errors::map_db_error("Raw SQL execute failed", e))?;

            Ok(rows_affected as i64)
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Run a raw SQL query and return all rows as a list of dicts.
///
/// Values are wire-close primitives (`str | int | float | bool | bytes | None`).
/// UUID/datetime/JSON columns come back as strings — Ferro does not decode them
/// for raw SQL. If you want typed rows, use the ORM.
#[pyfunction]
#[pyo3(signature = (sql, args, route, *, secret_values=None))]
pub fn raw_fetch_all<'py>(
    py: Python<'py>,
    sql: String,
    args: Vec<Bound<'py, PyAny>>,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let bind_values: Vec<EngineBindValue> = args
        .iter()
        .map(python_to_engine_bind_value)
        .collect::<PyResult<_>>()?;
    let (route_connection_name, route_tx_id, route_session_id) = {
        let r = route.get();
        (
            r.connection_name.clone(),
            r.tx_id.clone(),
            r.session_id.clone(),
        )
    };
    let tx_conn = get_raw_tx_conn(route_tx_id, route_session_id.as_deref())?;
    let log = operation_log(py, "raw", &route_connection_name, |_| {
        python_secret_values(secret_values.as_ref())
    })?;

    let operation = async move {
        let engine = engine_for_connection(Some(route_connection_name))?;
        let scope = OperationScope::open(
            &engine,
            route_session_id.as_deref(),
            tx_conn,
            false,
            "Raw SQL fetch_all failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let rows = exec
                .fetch_all(&sql, &bind_values)
                .await
                .map_err(|e| crate::errors::map_db_error("Raw SQL fetch_all failed", e))?;

            Python::attach(|py| {
                let out = pyo3::types::PyList::empty(py);
                for row in rows {
                    out.append(engine_row_to_pydict(py, row)?)?;
                }
                Ok(out.into_any().unbind())
            })
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Run a raw SQL query and return the first row as a dict, or `None`.
///
/// Args:
///     sql (str): Parameterized SQL (`?` / `$n` placeholders).
///     args: Bind parameters (marshalled to typed engine binds).
///     tx_id (str | None): Optional active transaction.
///     using (str | None): Connection override.
///     session_id (str | None): Session-scoped routing when set.
///
/// Returns:
///     dict[str, Any] | None: First row as wire-close primitives, or `None` when no rows.
///
/// Values are wire-close primitives (`str | int | float | bool | bytes | None`).
/// UUID/datetime/JSON columns come back as strings — use the ORM for typed hydration.
#[pyfunction]
#[pyo3(signature = (sql, args, route, *, secret_values=None))]
pub fn raw_fetch_one<'py>(
    py: Python<'py>,
    sql: String,
    args: Vec<Bound<'py, PyAny>>,
    route: Py<crate::state::RouteHandle>,
    secret_values: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let bind_values: Vec<EngineBindValue> = args
        .iter()
        .map(python_to_engine_bind_value)
        .collect::<PyResult<_>>()?;
    let (route_connection_name, route_tx_id, route_session_id) = {
        let r = route.get();
        (
            r.connection_name.clone(),
            r.tx_id.clone(),
            r.session_id.clone(),
        )
    };
    let tx_conn = get_raw_tx_conn(route_tx_id, route_session_id.as_deref())?;
    let log = operation_log(py, "raw", &route_connection_name, |_| {
        python_secret_values(secret_values.as_ref())
    })?;

    let operation = async move {
        let engine = engine_for_connection(Some(route_connection_name))?;
        let scope = OperationScope::open(
            &engine,
            route_session_id.as_deref(),
            tx_conn,
            false,
            "Raw SQL fetch_one failed",
        )
        .await?;
        let exec = Executor::new(scope.connection(), &engine);

        let outcome = async {
            let rows = exec
                .fetch_all(&sql, &bind_values)
                .await
                .map_err(|e| crate::errors::map_db_error("Raw SQL fetch_one failed", e))?;

            Python::attach(|py| match rows.into_iter().next() {
                Some(row) => Ok(engine_row_to_pydict(py, row)?.into_any().unbind()),
                None => Ok(py.None()),
            })
        }
        .await;

        scope.finish(outcome).await
    };
    pyo3_async_runtimes::tokio::future_into_py(py, crate::sql_log::scope(log, operation))
}

/// Lifetime catalog-introspection query count for a connection's engine.
///
/// Test-only instrument for the FF-C C2 exit gate: steady-state CRUD must
/// issue zero catalog queries. Counts every execution in
/// `postgres_catalog_rows` — the single choke point for catalog SQL.
///
/// Args:
///     using (str | None): Connection override; defaults to the active default.
///
/// Returns:
///     int: Catalog queries issued by the engine since connect.
///
/// # Errors
/// `PyRuntimeError` if no engine is connected.
#[pyfunction]
#[pyo3(name = "_catalog_query_count_for_test")]
#[pyo3(signature = (using=None))]
pub fn _catalog_query_count_for_test(using: Option<String>) -> PyResult<u64> {
    let (_, engine) = active_connection_for_route(using)?;
    Ok(engine.catalog_query_count())
}

#[cfg(test)]
mod m2m_value_tests {
    use super::{
        BindInput, bind_input_from_py, bind_input_to_expr, join_key_expr, py_to_json_value,
        set_value_bind_input, set_value_to_expr,
    };
    use crate::state::Dialect;
    use pyo3::Python;
    use sea_query::{PostgresQueryBuilder, Query, Value as SeaValue};
    use std::collections::{HashMap, HashSet};

    fn date_keyed_join() -> std::sync::Arc<crate::state::RegisteredModel> {
        crate::state::RegisteredModel::new_for_test(
            serde_json::json!({
                "properties": { "shift_id": { "type": "string", "format": "date" } }
            }),
            "shift_tags".to_string(),
        )
    }

    #[test]
    fn join_key_expr_binds_a_null_key_as_its_join_column_s_typed_null() {
        let expr = join_key_expr(
            &date_keyed_join(),
            &crate::backend::TableCatalog::default(),
            "shift_id",
            &serde_json::Value::Null,
            Dialect::Postgres,
        )
        .expect("a null key binds");
        let sql = Query::select().expr(expr).to_string(PostgresQueryBuilder);
        assert_eq!(sql, "SELECT CAST(NULL AS date)");
    }

    #[test]
    fn join_key_expr_binds_a_date_key_as_its_join_column() {
        let expr = join_key_expr(
            &date_keyed_join(),
            &crate::backend::TableCatalog::default(),
            "shift_id",
            &serde_json::json!("2026-03-01"),
            Dialect::Postgres,
        )
        .expect("a date key binds");
        let sql = Query::select().expr(expr).to_string(PostgresQueryBuilder);
        assert_eq!(sql, "SELECT CAST('2026-03-01' AS date)");
    }

    #[test]
    fn py_to_json_value_maps_json_scalars_and_containers() {
        Python::attach(|py| {
            use pyo3::IntoPyObject;
            use pyo3::types::{PyDict, PyDictMethods, PyList};

            let i = 42i64.into_pyobject(py).unwrap().into_any();
            assert_eq!(py_to_json_value(&i, "c").unwrap(), serde_json::json!(42));

            let b = pyo3::types::PyBool::new(py, true).to_owned().into_any();
            assert_eq!(py_to_json_value(&b, "c").unwrap(), serde_json::json!(true));

            let s = "hi".into_pyobject(py).unwrap().into_any();
            assert_eq!(py_to_json_value(&s, "c").unwrap(), serde_json::json!("hi"));

            let list = PyList::new(py, [1i64, 2, 3]).unwrap().into_any();
            assert_eq!(
                py_to_json_value(&list, "c").unwrap(),
                serde_json::json!([1, 2, 3])
            );

            let dict = PyDict::new(py);
            dict.set_item("w", 10i64).unwrap();
            let d = dict.into_any();
            assert_eq!(
                py_to_json_value(&d, "c").unwrap(),
                serde_json::json!({"w": 10})
            );
        });
    }

    #[test]
    fn py_to_json_value_rejects_unsupported_type() {
        Python::attach(|py| {
            let set = pyo3::types::PySet::empty(py).unwrap().into_any();
            let err = py_to_json_value(&set, "mycol").expect_err("set must be rejected");
            assert!(err.is_instance_of::<pyo3::exceptions::PyTypeError>(py));
            assert!(err.to_string().contains("mycol"), "msg: {}", err);
        });
    }

    #[test]
    fn bind_input_from_py_preserves_non_utf8_bytes() {
        Python::attach(|py| {
            let raw = vec![0x89u8, 0x00, 0xff, 0xfe];
            let obj = pyo3::types::PyBytes::new(py, &raw).into_any();
            match bind_input_from_py(&obj, "data").unwrap() {
                BindInput::Bytes(b) => assert_eq!(b, raw),
                other => panic!("expected Bytes, got {other:?}"),
            }
        });
    }

    #[test]
    fn query_ir_set_bytes_decode_to_native_bind_input() {
        let value: ferro_schema_ir::QueryValueExpr = serde_json::from_value(serde_json::json!({
            "kind": "literal",
            "value": {"kind": "bytes", "value": [137, 0, 255, 254]}
        }))
        .expect("literal bytes value expression");

        match set_value_bind_input(&value, "data").expect("valid byte array") {
            BindInput::Bytes(bytes) => assert_eq!(bytes, vec![0x89, 0x00, 0xff, 0xfe]),
            other => panic!("expected native bytes bind input, got {other:?}"),
        }
    }

    #[test]
    fn query_ir_set_rejects_malformed_bytes() {
        for invalid in [
            serde_json::json!("not-an-array"),
            serde_json::json!([-1]),
            serde_json::json!([1.5]),
            serde_json::json!(["1"]),
            serde_json::json!([256]),
        ] {
            let value: ferro_schema_ir::QueryValueExpr =
                serde_json::from_value(serde_json::json!({
                    "kind": "literal",
                    "value": {"kind": "bytes", "value": invalid}
                }))
                .expect("literal bytes value expression");

            let err = set_value_bind_input(&value, "data")
                .expect_err("malformed bytes must fail before statement execution");
            assert!(err.to_string().contains("bytes"));
            assert!(err.to_string().contains("data"));
        }
    }

    #[test]
    fn query_ir_set_rejects_every_malformed_literal_kind_value_pair() {
        for (kind, invalid) in [
            ("null", serde_json::json!(false)),
            ("bool", serde_json::json!(null)),
            ("int", serde_json::json!(1.5)),
            ("float", serde_json::json!(1)),
            ("string", serde_json::json!([137])),
            ("list", serde_json::json!({"item": 1})),
            ("object", serde_json::json!([1])),
            ("bytes", serde_json::json!("not-an-array")),
            ("unknown", serde_json::json!(null)),
        ] {
            let value: ferro_schema_ir::QueryValueExpr =
                serde_json::from_value(serde_json::json!({
                    "kind": "literal",
                    "value": {"kind": kind, "value": invalid}
                }))
                .expect("literal value expression");

            let err = set_value_bind_input(&value, "payload")
                .expect_err("mismatched kind must fail before statement execution");
            let message = err.to_string();
            assert!(
                message.contains(kind),
                "error must name literal kind {kind:?}: {message}"
            );
            assert!(
                message.contains("payload"),
                "error must name SET column: {message}"
            );
        }
    }

    #[test]
    fn query_ir_set_rejects_integer_outside_native_json_range() {
        let value: ferro_schema_ir::QueryValueExpr = serde_json::from_str(
            r#"{"kind":"literal","value":{"kind":"int","value":1267650600228229401496703205376}}"#,
        )
        .expect("JSON parser accepts the oversized number representation");

        let err = set_value_bind_input(&value, "count")
            .expect_err("rounded integer must not reach schema bind lowering");
        assert!(err.to_string().contains("int"));
        assert!(err.to_string().contains("count"));
    }

    #[test]
    fn query_ir_set_add_column_literal_renders_operator_not_bind() {
        use sea_query::{Alias, SqliteQueryBuilder, UpdateStatement};

        let value: ferro_schema_ir::QueryValueExpr = serde_json::from_value(serde_json::json!({
            "kind": "add",
            "left": {"kind": "column", "column": "n"},
            "right": {"kind": "literal", "value": {"kind": "int", "value": 1}}
        }))
        .expect("add value expression");

        let schema = crate::state::RegisteredModel::new_for_test(
            serde_json::json!({
                "properties": { "n": { "type": "integer" } }
            }),
            "counter".to_string(),
        );
        let empty_udt = HashMap::new();
        let empty_uuid = HashSet::new();
        let empty_ts = HashMap::new();
        let expr = set_value_to_expr(
            &schema,
            "counter",
            "n",
            &value,
            &empty_udt,
            &empty_uuid,
            &empty_ts,
            Dialect::Sqlite,
        )
        .expect("add must lower");

        let mut update = UpdateStatement::new();
        update
            .table(Alias::new("counter"))
            .value(Alias::new("n"), expr);
        let (sql, values) = update.build(SqliteQueryBuilder);
        assert!(
            sql.contains("n") && (sql.contains('+') || sql.contains(" + ")),
            "arithmetic SET must render an operator: {sql}"
        );
        assert_eq!(
            values.0.len(),
            1,
            "literal operand must stay a bind, not be precomputed: {values:?}"
        );
    }

    #[test]
    fn query_ir_set_now_renders_clock_not_bound_datetime() {
        use sea_query::{Alias, SqliteQueryBuilder, UpdateStatement};

        let value: ferro_schema_ir::QueryValueExpr = serde_json::from_value(serde_json::json!({
            "kind": "now"
        }))
        .expect("now value expression");

        let schema = crate::state::RegisteredModel::new_for_test(
            serde_json::json!({
                "properties": { "updated_at": { "type": "string", "format": "date-time" } }
            }),
            "stamp".to_string(),
        );
        let empty_udt = HashMap::new();
        let empty_uuid = HashSet::new();
        let empty_ts = HashMap::new();
        let expr = set_value_to_expr(
            &schema,
            "stamp",
            "updated_at",
            &value,
            &empty_udt,
            &empty_uuid,
            &empty_ts,
            Dialect::Sqlite,
        )
        .expect("now must lower");

        let mut update = UpdateStatement::new();
        update
            .table(Alias::new("stamp"))
            .value(Alias::new("updated_at"), expr);
        let (sql, values) = update.build(SqliteQueryBuilder);
        assert!(
            sql.to_uppercase().contains("CURRENT_TIMESTAMP"),
            "now must render the database clock: {sql}"
        );
        assert!(
            values.0.is_empty(),
            "now must not bind a Python datetime: {values:?}"
        );
    }

    #[test]
    fn query_ir_set_merge_renders_coalesce_concat_not_premerged_bind() {
        use sea_query::{Alias, PostgresQueryBuilder, UpdateStatement};

        let value: ferro_schema_ir::QueryValueExpr = serde_json::from_value(serde_json::json!({
            "kind": "merge",
            "left": {"kind": "column", "column": "turns"},
            "right": {
                "kind": "literal",
                "value": {"kind": "object", "value": {"k": "v"}}
            }
        }))
        .expect("merge value expression");

        let schema = crate::state::RegisteredModel::new_for_test(
            serde_json::json!({
                "properties": { "turns": { "type": "object" } }
            }),
            "conversation".to_string(),
        );
        let empty_udt = HashMap::new();
        let empty_uuid = HashSet::new();
        let empty_ts = HashMap::new();
        let expr = set_value_to_expr(
            &schema,
            "conversation",
            "turns",
            &value,
            &empty_udt,
            &empty_uuid,
            &empty_ts,
            Dialect::Postgres,
        )
        .expect("merge must lower");

        let mut update = UpdateStatement::new();
        update
            .table(Alias::new("conversation"))
            .value(Alias::new("turns"), expr);
        let (sql, values) = update.build(PostgresQueryBuilder);
        let upper = sql.to_uppercase();
        assert!(
            upper.contains("COALESCE")
                && sql.contains("||")
                && sql.contains("::jsonb")
                && sql.contains("turns"),
            "merge SET must render COALESCE(col::jsonb, '{{}}'::jsonb) || $n::jsonb: {sql}"
        );
        assert!(
            sql.contains("turns"),
            "merge SET must keep the column as a column, not a bind: {sql}"
        );
        assert_eq!(
            values.0.len(),
            1,
            "patch must stay a bound json literal: {sql} {values:?}"
        );
        let bound = format!("{:?}", values.0[0]);
        assert!(
            bound.contains("k") && bound.contains("v"),
            "bound patch must be the json object, not pre-merged: {values:?}"
        );
        assert!(
            !bound.contains("COALESCE"),
            "must not bind a pre-merged Python dict: {values:?}"
        );
    }

    #[test]
    fn bind_input_to_expr_binds_bytes_to_sea_bytes() {
        use sea_query::{Alias, Query, SqliteQueryBuilder};
        let schema = serde_json::json!({
            "properties": { "data": { "type": "string", "format": "binary" } }
        });
        let input = BindInput::Bytes(vec![0x89, 0x00, 0xff]);
        let model = crate::state::RegisteredModel::new_for_test(schema, "test_table".to_string());
        let expr = bind_input_to_expr(
            &model,
            "doc",
            "data",
            &input,
            &HashMap::new(),
            &HashSet::new(),
            &HashMap::new(),
            Dialect::Sqlite,
        )
        .unwrap();
        let (_, values) = Query::insert()
            .into_table(Alias::new("doc"))
            .columns([Alias::new("data")])
            .values_panic([expr])
            .build(SqliteQueryBuilder);
        match values.0.into_iter().next().unwrap() {
            SeaValue::Bytes(Some(b)) => assert_eq!(*b, vec![0x89, 0x00, 0xff]),
            other => panic!("expected SeaValue::Bytes, got {other:?}"),
        }
    }
}

#[cfg(test)]
mod schema_value_expr_tests {
    use super::schema_value_expr;
    use crate::state::Dialect;
    use sea_query::{Alias, PostgresQueryBuilder, Query, Value as SeaValue};
    use std::collections::{HashMap, HashSet};

    fn schema_for(col: &str, prop: serde_json::Value) -> serde_json::Value {
        serde_json::json!({
            "properties": { col: prop }
        })
    }

    fn build_pg_value(
        schema: &serde_json::Value,
        table: &str,
        col: &str,
        value: &serde_json::Value,
        uuid_columns: HashSet<String>,
    ) -> pyo3::PyResult<(String, sea_query::Values)> {
        let enum_udt = HashMap::new();
        let ts_cast = HashMap::new();
        let model =
            crate::state::RegisteredModel::new_for_test(schema.clone(), "test_table".to_string());
        let expr = schema_value_expr(
            &model,
            table,
            col,
            value,
            &enum_udt,
            &uuid_columns,
            &ts_cast,
            Dialect::Postgres,
        )?;
        let (sql, values) = Query::insert()
            .into_table(Alias::new(table))
            .columns([Alias::new(col)])
            .values_panic([expr])
            .build(PostgresQueryBuilder);
        Ok((sql, values))
    }

    fn nullable(inner: serde_json::Value) -> serde_json::Value {
        let mut anyof = inner;
        if let serde_json::Value::Object(_) = &anyof {
            anyof = serde_json::json!({"anyOf": [anyof, {"type": "null"}]});
        }
        anyof
    }

    #[test]
    fn emits_typed_null_for_int_column() {
        let schema = schema_for("n", nullable(serde_json::json!({"type": "integer"})));
        let (sql, values) = build_pg_value(
            &schema,
            "thing",
            "n",
            &serde_json::Value::Null,
            HashSet::new(),
        )
        .unwrap();

        assert!(matches!(values.0.as_slice(), [SeaValue::BigInt(None)]));
        assert!(!sql.contains("CAST"));
    }

    #[test]
    fn emits_typed_null_for_bool_column() {
        let schema = schema_for("flag", nullable(serde_json::json!({"type": "boolean"})));
        let (_, values) = build_pg_value(
            &schema,
            "thing",
            "flag",
            &serde_json::Value::Null,
            HashSet::new(),
        )
        .unwrap();

        assert!(matches!(values.0.as_slice(), [SeaValue::Bool(None)]));
    }

    #[test]
    fn emits_typed_null_for_float_column() {
        let schema = schema_for("ratio", nullable(serde_json::json!({"type": "number"})));
        let (_, values) = build_pg_value(
            &schema,
            "thing",
            "ratio",
            &serde_json::Value::Null,
            HashSet::new(),
        )
        .unwrap();

        assert!(matches!(values.0.as_slice(), [SeaValue::Double(None)]));
    }

    #[test]
    fn emits_typed_null_for_str_column() {
        let schema = schema_for("name", nullable(serde_json::json!({"type": "string"})));
        let (_, values) = build_pg_value(
            &schema,
            "thing",
            "name",
            &serde_json::Value::Null,
            HashSet::new(),
        )
        .unwrap();

        assert!(matches!(values.0.as_slice(), [SeaValue::String(None)]));
    }

    #[test]
    fn emits_typed_null_for_bytes_column() {
        let schema = schema_for(
            "blob",
            nullable(serde_json::json!({"type": "string", "format": "binary"})),
        );
        let (_, values) = build_pg_value(
            &schema,
            "thing",
            "blob",
            &serde_json::Value::Null,
            HashSet::new(),
        )
        .unwrap();

        assert!(matches!(values.0.as_slice(), [SeaValue::Bytes(None)]));
    }

    #[test]
    fn emits_typed_null_for_decimal_column() {
        // Decimal columns are recognized by the enriched `format: "decimal"`
        // (what registration always emits for Decimal annotations) — never by
        // sniffing the string pattern (F5).
        let schema = serde_json::json!({
            "properties": {
                "amount": {
                    "anyOf": [
                        {"type": "number"},
                        {"type": "string", "pattern": "^-?\\d+(\\.\\d+)?$"},
                        {"type": "null"}
                    ],
                    "format": "decimal"
                }
            }
        });
        let (sql, values) = build_pg_value(
            &schema,
            "thing",
            "amount",
            &serde_json::Value::Null,
            HashSet::new(),
        )
        .unwrap();

        assert!(matches!(values.0.as_slice(), [SeaValue::String(None)]));
        assert!(
            sql.to_ascii_lowercase().contains("numeric"),
            "expected numeric cast for decimal NULL, got {sql}"
        );
    }

    #[test]
    fn emits_typed_null_for_uuid_column_via_format() {
        let schema = schema_for(
            "id",
            nullable(serde_json::json!({"type": "string", "format": "uuid"})),
        );
        let (sql, values) = build_pg_value(
            &schema,
            "thing",
            "id",
            &serde_json::Value::Null,
            HashSet::new(),
        )
        .unwrap();

        assert!(
            matches!(values.0.as_slice(), [SeaValue::Uuid(None)]),
            "expected Uuid(None), got {:?}",
            values.0
        );
        assert!(
            !sql.contains("CAST"),
            "UUID null should no longer rely on CAST: {sql}"
        );
    }

    #[test]
    fn emits_typed_null_for_uuid_column_via_introspection_set() {
        let schema = schema_for("id", serde_json::json!({"type": "string"}));
        let mut uuid_cols = HashSet::new();
        uuid_cols.insert("id".to_string());

        let (sql, values) =
            build_pg_value(&schema, "thing", "id", &serde_json::Value::Null, uuid_cols).unwrap();

        assert!(matches!(values.0.as_slice(), [SeaValue::Uuid(None)]));
        assert!(!sql.contains("CAST"), "UUID null should not CAST: {sql}");
    }

    #[test]
    fn emits_typed_uuid_value_via_format() {
        let schema = schema_for(
            "id",
            nullable(serde_json::json!({"type": "string", "format": "uuid"})),
        );
        let uuid_str = "550e8400-e29b-41d4-a716-446655440000";
        let (sql, values) = build_pg_value(
            &schema,
            "thing",
            "id",
            &serde_json::Value::String(uuid_str.to_string()),
            HashSet::new(),
        )
        .unwrap();

        match values.0.as_slice() {
            [SeaValue::Uuid(Some(u))] => {
                assert_eq!(u.to_string(), uuid_str);
            }
            other => panic!("expected Uuid(Some(_)), got {other:?}"),
        }
        assert!(
            !sql.contains("CAST"),
            "UUID value should no longer rely on CAST: {sql}"
        );
    }

    #[test]
    fn rejects_invalid_uuid_with_pyvalueerror() {
        pyo3::Python::attach(|py| {
            let schema = schema_for(
                "id",
                nullable(serde_json::json!({"type": "string", "format": "uuid"})),
            );
            let _ = py;

            let err = schema_value_expr(
                &crate::state::RegisteredModel::new_for_test(
                    schema.clone(),
                    "test_table".to_string(),
                ),
                "thing",
                "id",
                &serde_json::Value::String("not-a-uuid".to_string()),
                &HashMap::new(),
                &HashSet::new(),
                &HashMap::new(),
                Dialect::Postgres,
            )
            .expect_err("invalid UUID should error");

            let msg = err.to_string();
            assert!(
                msg.contains("thing"),
                "error message should name model: {msg}"
            );
            assert!(
                msg.contains("id"),
                "error message should name column: {msg}"
            );
            assert!(
                msg.contains("not-a-uuid"),
                "error message should include offending value: {msg}"
            );
        });
    }

    #[test]
    fn temporal_null_keeps_cast_for_now() {
        // Temporal types are deferred to issue #40 (chrono vs time decision).
        // For now, date-time / date null still relies on cast_as("timestamptz")
        // / cast_as("date") to prevent regression.
        let schema = schema_for(
            "created_at",
            nullable(serde_json::json!({"type": "string", "format": "date-time"})),
        );
        let mut ts_cast = HashMap::new();
        ts_cast.insert("created_at".to_string(), "timestamptz".to_string());

        let expr = schema_value_expr(
            &crate::state::RegisteredModel::new_for_test(schema.clone(), "test_table".to_string()),
            "thing",
            "created_at",
            &serde_json::Value::Null,
            &HashMap::new(),
            &HashSet::new(),
            &ts_cast,
            Dialect::Postgres,
        )
        .unwrap();
        let (sql, _) = Query::insert()
            .into_table(Alias::new("thing"))
            .columns([Alias::new("created_at")])
            .values_panic([expr])
            .build(PostgresQueryBuilder);

        assert!(
            sql.contains("CAST"),
            "temporal null should still CAST: {sql}"
        );
    }

    #[test]
    fn sqlite_uuid_passthrough_unchanged() {
        let schema = schema_for(
            "id",
            nullable(serde_json::json!({"type": "string", "format": "uuid"})),
        );
        let uuid_str = "550e8400-e29b-41d4-a716-446655440000";

        let expr = schema_value_expr(
            &crate::state::RegisteredModel::new_for_test(schema.clone(), "test_table".to_string()),
            "thing",
            "id",
            &serde_json::Value::String(uuid_str.to_string()),
            &HashMap::new(),
            &HashSet::new(),
            &HashMap::new(),
            Dialect::Sqlite,
        )
        .unwrap();
        let (_, values) = Query::insert()
            .into_table(Alias::new("thing"))
            .columns([Alias::new("id")])
            .values_panic([expr])
            .build(sea_query::SqliteQueryBuilder);

        // SQLite preserves text-based UUID handling; typed Uuid path is
        // Postgres-only (R2 was about Postgres OID enforcement).
        match values.0.as_slice() {
            [SeaValue::String(Some(s))] => assert_eq!(**s, *uuid_str),
            other => panic!("expected SQLite UUID to remain text, got {other:?}"),
        }
    }
}

#[cfg(test)]
mod engine_bind_tests {
    use super::engine_bind_values_from_sea;
    use crate::backend::{EngineBindValue, NullKind};
    use sea_query::Value as SeaValue;

    #[test]
    fn maps_typed_none_to_matching_null_kind() {
        let inputs = vec![
            SeaValue::Bool(None),
            SeaValue::Int(None),
            SeaValue::BigInt(None),
            SeaValue::Double(None),
            SeaValue::Float(None),
            SeaValue::String(None),
            SeaValue::Bytes(None),
            SeaValue::Uuid(None),
        ];

        let mapped = engine_bind_values_from_sea(&inputs);

        assert_eq!(
            mapped,
            vec![
                EngineBindValue::Null(NullKind::Bool),
                EngineBindValue::Null(NullKind::I64),
                EngineBindValue::Null(NullKind::I64),
                EngineBindValue::Null(NullKind::F64),
                EngineBindValue::Null(NullKind::F64),
                EngineBindValue::Null(NullKind::String),
                EngineBindValue::Null(NullKind::Bytes),
                EngineBindValue::Null(NullKind::Uuid),
            ]
        );
    }

    #[test]
    fn maps_typed_uuid_some_to_engine_uuid() {
        // Regression for the user-reported `column "id" is of type uuid but
        // expression is of type text` failure: prior to this arm, a non-null
        // SeaValue::Uuid fell through to the catch-all and was bound as a
        // text-typed null, silently corrupting every UUID INSERT/UPDATE/WHERE.
        let u = uuid::Uuid::parse_str("550e8400-e29b-41d4-a716-446655440000")
            .expect("static UUID parses");
        let inputs = vec![SeaValue::Uuid(Some(Box::new(u)))];

        assert_eq!(
            engine_bind_values_from_sea(&inputs),
            vec![EngineBindValue::Uuid(u)]
        );
    }

    #[test]
    fn falls_back_to_untyped_for_unmapped_variant() {
        // TinyUnsigned has no Some arm and no None arm in
        // engine_bind_values_from_sea, so the catch-all fires. This locks
        // in the documented Untyped fallback for any future SeaQuery variant
        // we have not explicitly mapped.
        let inputs = vec![SeaValue::TinyUnsigned(None)];

        assert_eq!(
            engine_bind_values_from_sea(&inputs),
            vec![EngineBindValue::Null(NullKind::Untyped)]
        );
    }

    #[test]
    fn sea_query_preserves_typed_none_through_build() {
        use sea_query::{Alias, Expr, PostgresQueryBuilder, Query};

        let (_, values) = Query::insert()
            .into_table(Alias::new("t"))
            .columns([Alias::new("n")])
            .values_panic([Expr::value(SeaValue::Int(None))])
            .build(PostgresQueryBuilder);

        // Confirm SeaQuery itself preserves the typed None through .build(),
        // so the mapping in engine_bind_values_from_sea is operating on
        // accurate input rather than a coerced text-typed null.
        assert!(matches!(values.0.as_slice(), [SeaValue::Int(None)]));
    }
}

#[cfg(test)]
mod raw_sql_tests {
    use super::python_to_engine_bind_value;
    use crate::backend::EngineBindValue;
    use pyo3::IntoPyObjectExt;
    use pyo3::prelude::*;
    use pyo3::types::{PyBool, PyBytes, PyFloat, PyString};

    #[test]
    fn extracts_none_as_null() {
        Python::attach(|py| {
            let val = py.None().into_bound(py);
            assert_eq!(
                python_to_engine_bind_value(&val).unwrap(),
                EngineBindValue::Null(crate::backend::NullKind::Untyped)
            );
        });
    }

    #[test]
    fn extracts_true_as_bool_not_int() {
        Python::attach(|py| {
            let val = PyBool::new(py, true).to_owned().into_any();
            assert_eq!(
                python_to_engine_bind_value(&val).unwrap(),
                EngineBindValue::Bool(true)
            );
        });
    }

    #[test]
    fn extracts_false_as_bool_not_int() {
        Python::attach(|py| {
            let val = PyBool::new(py, false).to_owned().into_any();
            assert_eq!(
                python_to_engine_bind_value(&val).unwrap(),
                EngineBindValue::Bool(false)
            );
        });
    }

    #[test]
    fn extracts_int() {
        Python::attach(|py| {
            let val = 42i64.into_py_any(py).unwrap().into_bound(py);
            assert_eq!(
                python_to_engine_bind_value(&val).unwrap(),
                EngineBindValue::I64(42)
            );
        });
    }

    #[test]
    fn extracts_float() {
        Python::attach(|py| {
            let val = PyFloat::new(py, 1.5).into_any();
            assert_eq!(
                python_to_engine_bind_value(&val).unwrap(),
                EngineBindValue::F64(1.5)
            );
        });
    }

    #[test]
    fn extracts_string() {
        Python::attach(|py| {
            let val = PyString::new(py, "ferro").into_any();
            assert_eq!(
                python_to_engine_bind_value(&val).unwrap(),
                EngineBindValue::String("ferro".to_string())
            );
        });
    }

    #[test]
    fn extracts_bytes() {
        Python::attach(|py| {
            let val = PyBytes::new(py, &[1u8, 2, 3]).into_any();
            assert_eq!(
                python_to_engine_bind_value(&val).unwrap(),
                EngineBindValue::Bytes(vec![1, 2, 3])
            );
        });
    }

    #[test]
    fn rejects_unsupported_type() {
        Python::attach(|py| {
            let dict = pyo3::types::PyDict::new(py).into_any();
            let err = python_to_engine_bind_value(&dict).unwrap_err();
            assert!(err.is_instance_of::<pyo3::exceptions::PyTypeError>(py));
            let msg = err.to_string();
            assert!(
                msg.contains("Unsupported raw SQL bind value"),
                "unexpected error message: {msg}"
            );
        });
    }
}

#[cfg(test)]
mod engine_value_to_rust_value_tests {
    use super::engine_value_to_rust_value;
    use crate::backend::EngineValue;
    use crate::state::RustValue;

    fn decimal_schema() -> serde_json::Value {
        serde_json::json!({
            "properties": {
                "hours": {
                    "format": "decimal",
                    "anyOf": [
                        {"type": "number"},
                        {"type": "string", "pattern": "^-?\\d+(\\.\\d+)?$"}
                    ]
                }
            }
        })
    }

    #[test]
    fn decimal_column_maps_sqlite_integer_affinity_to_decimal() {
        let schema = decimal_schema();
        let out = engine_value_to_rust_value(EngineValue::I64(3), &schema, "hours");
        assert!(matches!(out, RustValue::Decimal(ref s) if s == "3"));
    }

    #[test]
    fn decimal_column_maps_real_and_text() {
        let schema = decimal_schema();
        let from_real = engine_value_to_rust_value(EngineValue::F64(1.5), &schema, "hours");
        assert!(matches!(from_real, RustValue::Decimal(ref s) if s == "1.5"));
        let from_text =
            engine_value_to_rust_value(EngineValue::String("2.25".into()), &schema, "hours");
        assert!(matches!(from_text, RustValue::Decimal(ref s) if s == "2.25"));
    }

    fn datetime_schema() -> serde_json::Value {
        serde_json::json!({
            "properties": {
                "happened_at": {"type": "string", "format": "date-time"}
            }
        })
    }

    fn binary_schema() -> serde_json::Value {
        serde_json::json!({
            "properties": {
                "data": {"type": "string", "format": "binary"}
            }
        })
    }

    fn bool_schema() -> serde_json::Value {
        serde_json::json!({
            "properties": {
                "is_active": {"type": "boolean"}
            }
        })
    }

    fn json_schema() -> serde_json::Value {
        serde_json::json!({
            "properties": {
                "payload": {"type": "object"}
            }
        })
    }

    #[test]
    fn datetime_column_only_accepts_string_engine_values() {
        let schema = datetime_schema();
        let ok = engine_value_to_rust_value(
            EngineValue::String("2026-04-24T18:30:00+00:00".into()),
            &schema,
            "happened_at",
        );
        assert!(matches!(ok, RustValue::DateTime(_)));
        let from_int =
            engine_value_to_rust_value(EngineValue::I64(1713984600), &schema, "happened_at");
        assert!(matches!(from_int, RustValue::BigInt(1713984600)));
    }

    #[test]
    fn binary_column_maps_bytes_and_text() {
        let schema = binary_schema();
        let from_bytes =
            engine_value_to_rust_value(EngineValue::Bytes(vec![1, 2, 3]), &schema, "data");
        assert!(matches!(from_bytes, RustValue::Blob(v) if v == vec![1, 2, 3]));
        let from_text =
            engine_value_to_rust_value(EngineValue::String("abc".into()), &schema, "data");
        assert!(matches!(from_text, RustValue::Blob(v) if v == b"abc".to_vec()));
        let from_int = engine_value_to_rust_value(EngineValue::I64(1), &schema, "data");
        assert!(matches!(from_int, RustValue::None));
    }

    #[test]
    fn bool_column_maps_integer_and_bool() {
        let schema = bool_schema();
        assert!(matches!(
            engine_value_to_rust_value(EngineValue::I64(1), &schema, "is_active"),
            RustValue::Bool(true)
        ));
        assert!(matches!(
            engine_value_to_rust_value(EngineValue::Bool(false), &schema, "is_active"),
            RustValue::Bool(false)
        ));
    }

    #[test]
    fn json_column_parses_string_payload() {
        let schema = json_schema();
        let out = engine_value_to_rust_value(
            EngineValue::String(r#"{"k":"v"}"#.into()),
            &schema,
            "payload",
        );
        assert!(
            matches!(out, RustValue::Json(v) if v.get("k").and_then(|x| x.as_str()) == Some("v"))
        );
    }
}

#[cfg(test)]
mod mutation_pagination_guard_tests {
    use super::{query_plan_from_ir_json, validate_paging_shape, validate_set_shape};

    fn envelope_without_pagination_keys() -> String {
        serde_json::json!({
            "ir_kind": "query",
            "ir_version": 16,
            "payload": {
                "set": [],
                "model_name": "Widget",
                "where": [{
                    "node_kind": "leaf",
                    "operator": "==",
                    "column": "name",
                    "value": {"kind": "string", "value": "a"},
                    "path": []
                }],
                "order_by": [],
                "m2m": null, "materialization": {"kind": "root_instances"},
                "joins": []
            }
        })
        .to_string()
    }

    #[test]
    fn query_ir_without_pagination_keys_parses_to_none() {
        let plan = query_plan_from_ir_json(&envelope_without_pagination_keys())
            .expect("mutating payloads omit limit/offset keys; parsing must succeed");
        assert_eq!(plan.limit, None);
        assert_eq!(plan.offset, None);
    }

    #[test]
    fn guard_allows_mutation_without_pagination() {
        let plan = query_plan_from_ir_json(&envelope_without_pagination_keys()).unwrap();
        assert!(validate_paging_shape(&plan, "delete").is_ok());
        assert!(validate_paging_shape(&plan, "update").is_ok());
    }

    #[test]
    fn guard_rejects_explicit_null_pagination_for_mutations() {
        let mut envelope: serde_json::Value =
            serde_json::from_str(&envelope_without_pagination_keys()).unwrap();
        envelope["payload"]["limit"] = serde_json::Value::Null;
        envelope["payload"]["offset"] = serde_json::Value::Null;
        let plan = query_plan_from_ir_json(&envelope.to_string()).unwrap();

        pyo3::Python::attach(|py| {
            for operation in ["update", "delete"] {
                let err = validate_paging_shape(&plan, operation)
                    .expect_err("mutating payloads must omit both pagination keys");
                assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
                assert!(err.to_string().contains(operation));
            }
        });
    }

    #[test]
    fn guard_rejects_limit_value_for_mutations() {
        let mut plan = query_plan_from_ir_json(&envelope_without_pagination_keys()).unwrap();
        plan.limit = Some(Some(5));
        pyo3::Python::attach(|py| {
            let err = validate_paging_shape(&plan, "delete")
                .expect_err("limit on a mutating query must be rejected");
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            assert!(err.to_string().contains("delete"));
        });
    }

    #[test]
    fn guard_rejects_offset_value_for_mutations() {
        let mut plan = query_plan_from_ir_json(&envelope_without_pagination_keys()).unwrap();
        plan.offset = Some(Some(2));
        pyo3::Python::attach(|py| {
            let err = validate_paging_shape(&plan, "update")
                .expect_err("offset on a mutating query must be rejected");
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            assert!(err.to_string().contains("update"));
        });
    }

    #[test]
    fn guard_rejects_missing_pagination_for_reads() {
        let plan = query_plan_from_ir_json(&envelope_without_pagination_keys()).unwrap();

        pyo3::Python::attach(|py| {
            for operation in ["fetch", "count"] {
                let err = validate_paging_shape(&plan, operation)
                    .expect_err("read payloads must carry both pagination keys");
                assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
                assert!(err.to_string().contains(operation));
            }
        });
    }

    #[test]
    fn guard_accepts_valid_read_paging_shape() {
        let mut envelope: serde_json::Value =
            serde_json::from_str(&envelope_without_pagination_keys()).unwrap();
        envelope["payload"]["limit"] = serde_json::Value::Null;
        envelope["payload"]["offset"] = serde_json::Value::Null;
        let read = query_plan_from_ir_json(&envelope.to_string()).unwrap();
        assert!(validate_paging_shape(&read, "fetch").is_ok());
        assert!(validate_paging_shape(&read, "count").is_ok());
    }

    #[test]
    fn guard_rejects_non_empty_set_for_non_update_operations() {
        let mut envelope: serde_json::Value =
            serde_json::from_str(&envelope_without_pagination_keys()).unwrap();
        envelope["payload"]["set"] = serde_json::json!([{
            "column": "name",
            "value": {
                "kind": "literal",
                "value": {"kind": "string", "value": "changed"}
            }
        }]);
        let plan = query_plan_from_ir_json(&envelope.to_string()).unwrap();

        pyo3::Python::attach(|py| {
            for operation in ["fetch", "count", "delete"] {
                let err = validate_set_shape(&plan, operation)
                    .expect_err("only update payloads may carry SET assignments");
                assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
                assert!(err.to_string().contains(operation));
                assert!(err.to_string().contains("SET"));
            }
        });
    }

    #[test]
    fn guard_rejects_duplicate_update_set_columns() {
        let mut envelope: serde_json::Value =
            serde_json::from_str(&envelope_without_pagination_keys()).unwrap();
        envelope["payload"]["set"] = serde_json::json!([
            {
                "column": "name",
                "value": {
                    "kind": "literal",
                    "value": {"kind": "string", "value": "first"}
                }
            },
            {
                "column": "name",
                "value": {
                    "kind": "literal",
                    "value": {"kind": "string", "value": "second"}
                }
            }
        ]);
        let plan = query_plan_from_ir_json(&envelope.to_string()).unwrap();

        pyo3::Python::attach(|py| {
            let err = validate_set_shape(&plan, "update")
                .expect_err("an update column may only be assigned once");
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            assert!(err.to_string().contains("duplicate"));
            assert!(err.to_string().contains("name"));
        });
    }

    #[test]
    fn guard_rejects_empty_update_set() {
        let plan = query_plan_from_ir_json(&envelope_without_pagination_keys()).unwrap();
        pyo3::Python::attach(|py| {
            let err = validate_set_shape(&plan, "update")
                .expect_err("update payloads must carry at least one SET assignment");
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            assert!(err.to_string().contains("SET"));
        });
    }

    #[test]
    fn query_ir_rejects_unknown_value_expr_kind() {
        let mut envelope: serde_json::Value =
            serde_json::from_str(&envelope_without_pagination_keys()).unwrap();
        envelope["payload"]["set"] = serde_json::json!([{
            "column": "bonus",
            "value": {"kind": "concat", "left": {"kind": "column", "column": "score"}}
        }]);
        let err = query_plan_from_ir_json(&envelope.to_string())
            .expect_err("unknown value-expr kind must fail at the trust boundary");
        assert!(
            err.to_string().contains("concat"),
            "error must name the unknown kind: {err}"
        );
    }
}

#[cfg(test)]
mod query_ir_version_gate_tests {
    use super::query_plan_from_ir_json;

    fn v16_envelope() -> serde_json::Value {
        serde_json::json!({
            "ir_kind": "query",
            "ir_version": 16,
            "payload": {
                "set": [],
                "model_name": "Widget",
                "where": [],
                "order_by": [],
                "limit": null,
                "offset": null,
                "m2m": null,
                "joins": [],
                "materialization": {"kind": "root_instances"}
            }
        })
    }

    /// Assert a rejected envelope's message names the received version, this
    /// build's supported version (16), and the one-wheel fix — the actionable
    /// shape pinned since the v1-at-v2 bump (#269), re-pinned at v3 (#278),
    /// v4 (#285), v5 (#292), v6 (#310), v7 (#314), v8 (#376), v9 (#377), v10 (#378), v11 (#379), v12 (#392), v13 (#393), v14 (#395), v15 (#1099), and v16 (#1147).
    fn assert_actionable_version_rejection(err: pyo3::PyErr, received: char) {
        pyo3::Python::attach(|py| {
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
        });
        let msg = err.to_string();
        assert!(
            msg.contains(received),
            "message should name the received version: {msg}"
        );
        assert!(
            msg.contains("16"),
            "message should name the supported version: {msg}"
        );
        assert!(
            msg.to_lowercase().contains("one wheel"),
            "message should explain Python/Rust ship in one wheel: {msg}"
        );
        assert!(
            msg.to_lowercase().contains("reinstall") || msg.to_lowercase().contains("rebuild"),
            "message should tell the caller how to fix a mismatch: {msg}"
        );
    }

    #[test]
    fn accepts_version_16() {
        query_plan_from_ir_json(&v16_envelope().to_string())
            .expect("a well-formed v16 envelope must be accepted");
    }

    #[test]
    fn rejects_v8_payload_without_set_section() {
        let mut envelope = v16_envelope();
        envelope["payload"]
            .as_object_mut()
            .expect("payload object")
            .remove("set");

        let err = query_plan_from_ir_json(&envelope.to_string())
            .expect_err("a v16 payload without its required SET section must be rejected");
        assert!(
            err.to_string().contains("set"),
            "must name the missing section: {err}"
        );
    }

    #[test]
    fn rejects_v7_envelope_with_actionable_message() {
        let mut envelope = v16_envelope();
        envelope["ir_version"] = serde_json::json!(7);
        envelope["payload"]
            .as_object_mut()
            .expect("payload object")
            .remove("set");

        let err = query_plan_from_ir_json(&envelope.to_string())
            .expect_err("a v7 envelope must be rejected before payload parsing");
        assert_actionable_version_rejection(err, '7');
    }

    #[test]
    fn rejects_v16_envelope_with_actionable_message() {
        let mut envelope = v16_envelope();
        envelope["ir_version"] = serde_json::json!(15);

        let err = query_plan_from_ir_json(&envelope.to_string())
            .expect_err("a v15 envelope must be rejected before payload parsing");
        let msg = err.to_string();
        assert!(
            msg.contains("15"),
            "message should name the received version: {msg}"
        );
        assert!(
            msg.contains("16"),
            "message should name the supported version: {msg}"
        );
        assert!(
            msg.to_lowercase().contains("one wheel"),
            "message should explain Python/Rust ship in one wheel: {msg}"
        );
    }

    #[test]
    fn rejects_unsupported_future_version() {
        let mut envelope = v16_envelope();
        envelope["ir_version"] = serde_json::json!(17);

        let err = query_plan_from_ir_json(&envelope.to_string())
            .expect_err("an unsupported future version must be rejected");
        let msg = err.to_string();
        assert!(
            msg.contains("17"),
            "message should name the received version: {msg}"
        );
    }

    /// An unknown materialization kind fails the strict payload parse loudly,
    /// naming the bad kind and the supported ones (#278).
    #[test]
    fn rejects_unknown_materialization_kind() {
        let mut envelope = v16_envelope();
        envelope["payload"]["materialization"] = serde_json::json!({"kind": "row_dicts"});

        let err = query_plan_from_ir_json(&envelope.to_string())
            .expect_err("an unknown materialization kind must be rejected");
        let msg = err.to_string();
        assert!(msg.contains("row_dicts"), "must name the bad kind: {msg}");
        assert!(
            msg.contains("root_instances"),
            "must name the supported kinds: {msg}"
        );
    }

    /// A v8 payload with NO materialization section fails the strict parse:
    /// the plan travels with the query as data (ADR-0007), never defaulted.
    #[test]
    fn rejects_v8_payload_missing_materialization() {
        let mut envelope = v16_envelope();
        envelope["payload"]
            .as_object_mut()
            .unwrap()
            .remove("materialization");

        let err = query_plan_from_ir_json(&envelope.to_string())
            .expect_err("a v8 payload without a materialization section must be rejected");
        let msg = err.to_string();
        assert!(
            msg.contains("materialization"),
            "must name the missing section: {msg}"
        );
    }
}

#[cfg(test)]
mod materialization_walker_gate_tests {
    //! Pin the runtime rejection of declared-but-unimplemented materialization
    //! kinds (#278): the types deserialize, the walkers refuse.

    use super::{query_plan_from_ir_json, reject_unsupported_materialization};

    fn plan_with_kind(kind: serde_json::Value) -> crate::query::QueryPlan {
        query_plan_from_ir_json(
            &serde_json::json!({
                "ir_kind": "query",
                "ir_version": 16,
                "payload": {
                    "set": [],
                    "model_name": "Widget",
                    "where": [],
                    "order_by": [],
                    "limit": null,
                    "offset": null,
                    "m2m": null,
                    "joins": [],
                    "materialization": kind
                }
            })
            .to_string(),
        )
        .expect("envelope parses")
    }

    #[test]
    fn root_instances_passes_every_walker_gate() {
        let plan = plan_with_kind(serde_json::json!({"kind": "root_instances"}));
        for operation in ["fetch_filtered", "count_filtered", "update", "delete"] {
            assert!(reject_unsupported_materialization(&plan, operation).is_ok());
        }
    }

    #[test]
    fn record_kind_is_rejected_loudly_by_non_projecting_walkers() {
        let plan = plan_with_kind(serde_json::json!({
            "kind": "record",
            "fields": [{"name": "id", "column": "id", "path": []}]
        }));
        pyo3::Python::attach(|py| {
            let err = reject_unsupported_materialization(&plan, "count_filtered")
                .expect_err("record must be rejected");
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            let msg = err.to_string();
            assert!(msg.contains("record"), "must name the kind: {msg}");
            assert!(
                msg.contains("count_filtered"),
                "must name the operation: {msg}"
            );
        });
    }

    #[test]
    fn instances_kind_is_rejected_loudly() {
        let plan = plan_with_kind(serde_json::json!({
            "kind": "instances",
            "paths": [[
                {"relation": "account", "from_column": "account_id",
                 "to_table": "account", "to_column": "id"}
            ]]
        }));
        pyo3::Python::attach(|py| {
            let err = reject_unsupported_materialization(&plan, "fetch_filtered")
                .expect_err("instances must be rejected");
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            let msg = err.to_string();
            assert!(msg.contains("instances"), "must name the kind: {msg}");
            assert!(
                msg.contains("joined-row hydration"),
                "must name what the kind is reserved for: {msg}"
            );
        });
    }
}

#[cfg(test)]
mod record_select_list_tests {
    //! Pin the record plan's SELECT-list resolution and rendering
    //! (#279/#293/#294/#295): every field renders under its output name in
    //! selection order — root-qualified for plain fields,
    //! join-alias-qualified for traversed ones (sharing the path's join with
    //! `where()`, ADR-0006), aggregate functions over their sources — with
    //! GROUP BY derived from the plain fields of an aggregate plan and the
    //! #295 ORDER BY scoping rules.

    use super::{
        apply_relation_joins, apply_select_list, projected_record_fields, query_join_plan,
        query_plan_from_ir_json, record_order_by_expr,
    };
    use crate::query::JoinPlan;
    use sea_query::{Alias, PostgresQueryBuilder, Query, SqliteQueryBuilder};

    fn plan_from_payload_parts(
        joins: serde_json::Value,
        where_nodes: serde_json::Value,
        materialization: serde_json::Value,
    ) -> crate::query::QueryPlan {
        query_plan_from_ir_json(
            &serde_json::json!({
                "ir_kind": "query",
                "ir_version": 16,
                "payload": {
                    "set": [],
                    "model_name": "Transaction",
                    "where": where_nodes,
                    "order_by": [],
                    "limit": null,
                    "offset": null,
                    "m2m": null,
                    "joins": joins,
                    "materialization": materialization
                }
            })
            .to_string(),
        )
        .expect("envelope parses")
    }

    fn plan_with_materialization(materialization: serde_json::Value) -> crate::query::QueryPlan {
        plan_from_payload_parts(
            serde_json::json!([]),
            serde_json::json!([]),
            materialization,
        )
    }

    fn record_fields(fields: serde_json::Value) -> serde_json::Value {
        serde_json::json!({"kind": "record", "fields": fields})
    }

    fn account_joins() -> serde_json::Value {
        serde_json::json!([{
            "join_type": "inner",
            "path": [
                {"relation": "account", "from_column": "account_id",
                 "to_table": "account", "to_column": "id"}
            ]
        }])
    }

    #[test]
    fn record_plan_renders_aliased_subset_select_in_selection_order_on_both_dialects() {
        let plan = plan_with_materialization(record_fields(serde_json::json!([
            {"name": "id", "column": "id", "path": []},
            {"name": "amount", "column": "amount", "path": []}
        ])));
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");

        let mut select = Query::select();
        apply_select_list(
            &mut select,
            "transaction",
            &[],
            Some(&projected),
            &JoinPlan::default(),
        )
        .expect("root fields render");
        select.from(Alias::new("transaction"));

        // Every field renders under its output name (#293) — `AS "id"` here,
        // so the result column names are the record field names uniformly.
        let pg = select.to_string(PostgresQueryBuilder);
        assert_eq!(
            pg,
            "SELECT \"transaction\".\"id\" AS \"id\", \
             \"transaction\".\"amount\" AS \"amount\" FROM \"transaction\""
        );
        let sqlite = select.to_string(SqliteQueryBuilder).to_lowercase();
        assert!(
            !sqlite.contains('*'),
            "record plan must not render an asterisk: {sqlite}"
        );
        let id_pos = sqlite.find("\"id\"").expect("id rendered");
        let amount_pos = sqlite.find("\"amount\"").expect("amount rendered");
        assert!(id_pos < amount_pos, "selection order preserved: {sqlite}");
    }

    #[test]
    fn root_instances_plan_names_the_registration_columns() {
        // ADR-0053: the root fetch names the mapped columns, never `*`, so a
        // retired column the table still holds never reaches the instance.
        let plan = plan_with_materialization(serde_json::json!({"kind": "root_instances"}));
        let projected = projected_record_fields(&plan).expect("root plan resolves");
        assert!(projected.is_none());

        let mut select = Query::select();
        let columns = ["id".to_string(), "amount".to_string()];
        apply_select_list(
            &mut select,
            "transaction",
            &columns,
            None,
            &JoinPlan::default(),
        )
        .expect("root columns render");
        select.from(Alias::new("transaction"));
        let sql = select.to_string(PostgresQueryBuilder);
        assert_eq!(
            sql,
            "SELECT \"transaction\".\"id\", \"transaction\".\"amount\" FROM \"transaction\""
        );
    }

    #[test]
    fn aliased_root_field_renders_under_its_output_name() {
        // An output alias is pure rendering: same source column, new result
        // column name (#293).
        let plan = plan_with_materialization(record_fields(serde_json::json!([
            {"name": "total", "column": "amount", "path": []}
        ])));
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");

        let mut select = Query::select();
        apply_select_list(
            &mut select,
            "transaction",
            &[],
            Some(&projected),
            &JoinPlan::default(),
        )
        .expect("aliased field renders");
        select.from(Alias::new("transaction"));
        let sql = select.to_string(PostgresQueryBuilder);
        assert_eq!(
            sql,
            "SELECT \"transaction\".\"amount\" AS \"total\" FROM \"transaction\""
        );
    }

    #[test]
    fn traversed_field_renders_join_alias_qualified_under_its_output_name() {
        // A traversed field reads through its path's JOIN alias — the same
        // join `where()` traversal of the path would render (ADR-0006: the
        // path is the join identity).
        let plan = plan_from_payload_parts(
            account_joins(),
            serde_json::json!([]),
            record_fields(serde_json::json!([
                {"name": "id", "column": "id", "path": []},
                {"name": "account_name", "column": "name", "path": ["account"]}
            ])),
        );
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");

        let mut select = Query::select();
        apply_select_list(
            &mut select,
            "transaction",
            &[],
            Some(&projected),
            &join_plan,
        )
        .expect("traversed field renders");
        apply_relation_joins(&mut select, &join_plan).expect("joins render");
        select.from(Alias::new("transaction"));

        let sql = select.to_string(PostgresQueryBuilder);
        assert!(
            sql.contains("\"j1_account\".\"name\" AS \"account_name\""),
            "traversed field must render join-alias-qualified: {sql}"
        );
        assert!(
            sql.contains("INNER JOIN \"account\" AS \"j1_account\""),
            "the path's join must render: {sql}"
        );
    }

    #[test]
    fn a_presence_field_renders_is_not_null_and_never_the_key() {
        // A nested reader's presence flag (#1099) asks whether the joined
        // key is null; the key's value never reaches the select list.
        let plan = plan_from_payload_parts(
            account_joins(),
            serde_json::json!([]),
            record_fields(serde_json::json!([
                {"name": "id", "column": "id", "path": []},
                {"name": "0", "column": "id", "path": ["account"], "present": true},
                {"name": "0.0", "column": "name", "path": ["account"]}
            ])),
        );
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");

        let mut select = Query::select();
        apply_select_list(
            &mut select,
            "transaction",
            &[],
            Some(&projected),
            &join_plan,
        )
        .expect("presence field renders");
        select.from(Alias::new("transaction"));

        let sql = select.to_string(PostgresQueryBuilder);
        assert!(
            sql.contains("\"j1_account\".\"id\" IS NOT NULL AS \"0\""),
            "presence must render as IS NOT NULL: {sql}"
        );
        assert!(
            !sql.contains("\"j1_account\".\"id\" AS"),
            "the joined key's value must not be selected: {sql}"
        );
    }

    #[test]
    fn presence_decodes_a_boolean_or_sqlites_integer_and_refuses_anything_else() {
        use crate::backend::EngineValue;
        use crate::operations::decode_presence;
        use crate::state::RustValue;
        assert!(matches!(
            decode_presence("0", EngineValue::Bool(false)),
            Ok(RustValue::Bool(false))
        ));
        assert!(matches!(
            decode_presence("0", EngineValue::I64(1)),
            Ok(RustValue::Bool(true))
        ));
        assert!(decode_presence("0", EngineValue::Null).is_err());
    }

    #[test]
    fn projection_and_where_share_one_join_for_the_same_path() {
        // Shared-path join identity visible in rendered SQL (#293): a
        // projected field and a WHERE leaf traversing the same path render
        // exactly one JOIN.
        let plan = plan_from_payload_parts(
            account_joins(),
            serde_json::json!([{
                "node_kind": "leaf",
                "operator": "==",
                "column": "label",
                "value": {"kind": "string", "value": "a1"},
                "path": ["account"]
            }]),
            record_fields(serde_json::json!([
                {"name": "account_name", "column": "name", "path": ["account"]}
            ])),
        );
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");

        let mut select = Query::select();
        apply_select_list(
            &mut select,
            "transaction",
            &[],
            Some(&projected),
            &join_plan,
        )
        .expect("traversed field renders");
        apply_relation_joins(&mut select, &join_plan).expect("joins render");
        select.from(Alias::new("transaction"));

        let sql = select.to_string(PostgresQueryBuilder);
        assert_eq!(
            sql.matches("JOIN").count(),
            1,
            "one path, one join — shared by projection and predicate: {sql}"
        );
    }

    #[test]
    fn traversed_field_without_join_entry_errors_loudly() {
        // Defense-in-depth: the Python builder always registers a projection
        // path's join, so a missing entry is a loud error, never a silently
        // unqualified column.
        let plan = plan_with_materialization(record_fields(serde_json::json!([
            {"name": "account_name", "column": "name", "path": ["account"]}
        ])));
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");

        let mut select = Query::select();
        let err = apply_select_list(
            &mut select,
            "transaction",
            &[],
            Some(&projected),
            &JoinPlan::default(),
        )
        .expect_err("a pathed field with no join entry must error");
        let msg = err.to_string();
        assert!(
            msg.contains("account_name") && msg.contains("account"),
            "must name the field and its path: {msg}"
        );
    }

    #[test]
    fn global_aggregates_render_under_their_output_names() {
        // The five aggregate functions render `<FN>(<root>.<col>) AS "<name>"`
        // (#294) — no GROUP BY on an aggregate-only plan (a global aggregate
        // collapses to one row).
        let plan = plan_with_materialization(record_fields(serde_json::json!([
            {"name": "n", "path": [],
             "expr": {"fn": "count", "column": "id", "path": []}},
            {"name": "total", "path": [],
             "expr": {"fn": "sum", "column": "amount", "path": []}},
            {"name": "mean", "path": [],
             "expr": {"fn": "avg", "column": "amount", "path": []}},
            {"name": "lo", "path": [],
             "expr": {"fn": "min", "column": "amount", "path": []}},
            {"name": "hi", "path": [],
             "expr": {"fn": "max", "column": "amount", "path": []}}
        ])));
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");

        let mut select = Query::select();
        apply_select_list(
            &mut select,
            "transaction",
            &[],
            Some(&projected),
            &JoinPlan::default(),
        )
        .expect("aggregates render");
        select.from(Alias::new("transaction"));
        let sql = select.to_string(PostgresQueryBuilder);
        assert_eq!(
            sql,
            "SELECT COUNT(\"transaction\".\"id\") AS \"n\", \
             SUM(\"transaction\".\"amount\") AS \"total\", \
             AVG(\"transaction\".\"amount\") AS \"mean\", \
             MIN(\"transaction\".\"amount\") AS \"lo\", \
             MAX(\"transaction\".\"amount\") AS \"hi\" FROM \"transaction\""
        );
        assert!(
            !sql.contains("GROUP BY"),
            "no grouping on a global aggregate: {sql}"
        );
    }

    #[test]
    fn traversed_aggregate_source_renders_through_its_paths_join() {
        // An expr field's traversal is self-contained on the wire (hop facts,
        // ADR-0009): with an EMPTY joins section, build_join_plan unions the
        // source path in with traversal semantics (INNER), and the aggregate
        // reads through that alias.
        let plan = plan_with_materialization(record_fields(serde_json::json!([
            {"name": "avg_balance", "path": [],
             "expr": {"fn": "avg", "column": "balance", "path": [
                 {"relation": "account", "from_column": "account_id",
                  "to_table": "account", "to_column": "id"}
             ]}}
        ])));
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");

        let mut select = Query::select();
        apply_select_list(
            &mut select,
            "transaction",
            &[],
            Some(&projected),
            &join_plan,
        )
        .expect("traversed aggregate renders");
        apply_relation_joins(&mut select, &join_plan).expect("joins render");
        select.from(Alias::new("transaction"));

        let sql = select.to_string(PostgresQueryBuilder);
        assert!(
            sql.contains("AVG(\"j1_account\".\"balance\") AS \"avg_balance\""),
            "aggregate must read through the path's join alias: {sql}"
        );
        assert!(
            sql.contains("INNER JOIN \"account\" AS \"j1_account\""),
            "the source path must render INNER (traversal semantics): {sql}"
        );
    }

    #[test]
    fn mixed_plan_derives_group_by_from_the_plain_fields() {
        // The grouped query (#295, ADR-0009): GROUP BY never travels on the
        // wire — the renderer derives it from the plan, one key per plain
        // field in selection order, qualified like the SELECT list. Pins the
        // rendered SQL for the wire shape golden-vectored in
        // query_transaction_aggregate_v6.json.
        let plan = plan_from_payload_parts(
            account_joins(),
            serde_json::json!([]),
            record_fields(serde_json::json!([
                {"name": "account_name", "column": "name", "path": ["account"]},
                {"name": "acct", "column": "account_id", "path": []},
                {"name": "total", "path": [],
                 "expr": {"fn": "sum", "column": "amount", "path": []}}
            ])),
        );
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");

        let mut select = Query::select();
        apply_select_list(
            &mut select,
            "transaction",
            &[],
            Some(&projected),
            &join_plan,
        )
        .expect("grouped plan renders");
        apply_relation_joins(&mut select, &join_plan).expect("joins render");
        select.from(Alias::new("transaction"));

        let sql = select.to_string(PostgresQueryBuilder);
        assert!(
            sql.contains("GROUP BY \"j1_account\".\"name\", \"transaction\".\"account_id\""),
            "every plain field is a group key, in selection order: {sql}"
        );
        assert!(
            sql.contains("SUM(\"transaction\".\"amount\") AS \"total\""),
            "the aggregate renders alongside the keys: {sql}"
        );
    }

    #[test]
    fn order_by_output_field_name_renders_the_bare_alias() {
        // #295 rule 1 in the renderer: an empty-path ORDER BY term matching
        // an output field name renders unqualified — SQL's own output-column
        // scoping resolves it, aggregates included.
        let plan = plan_with_materialization(record_fields(serde_json::json!([
            {"name": "acct", "column": "account_id", "path": []},
            {"name": "total", "path": [],
             "expr": {"fn": "sum", "column": "amount", "path": []}}
        ])));
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");

        let order = ferro_schema_ir::QueryOrderBy {
            column: "total".to_string(),
            direction: "desc".to_string(),
            path: vec![],
            nulls: "last".to_string(),
        };
        let expr = record_order_by_expr(&order, &projected, "transaction", &JoinPlan::default())
            .expect("output-name term resolves");
        let mut select = Query::select();
        select.expr(expr);
        select.from(Alias::new("transaction"));
        let sql = select.to_string(PostgresQueryBuilder);
        assert!(
            sql.starts_with("SELECT \"total\" "),
            "output-name term must render bare: {sql}"
        );
    }

    #[test]
    fn order_by_group_key_source_column_qualifies_as_usual() {
        // A term that is no output name falls back to the qualified source —
        // allowed on an aggregate plan when it is a group key's source.
        let plan = plan_with_materialization(record_fields(serde_json::json!([
            {"name": "acct", "column": "account_id", "path": []},
            {"name": "total", "path": [],
             "expr": {"fn": "sum", "column": "amount", "path": []}}
        ])));
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");

        let order = ferro_schema_ir::QueryOrderBy {
            column: "account_id".to_string(),
            direction: "asc".to_string(),
            path: vec![],
            nulls: "last".to_string(),
        };
        let expr = record_order_by_expr(&order, &projected, "transaction", &JoinPlan::default())
            .expect("group-key source term resolves");
        let mut select = Query::select();
        select.expr(expr);
        select.from(Alias::new("transaction"));
        let sql = select.to_string(PostgresQueryBuilder);
        assert!(
            sql.contains("\"transaction\".\"account_id\""),
            "source term must stay qualified: {sql}"
        );
    }

    #[test]
    fn order_by_ungrouped_column_on_aggregate_plan_errors_loudly() {
        // Boundary defense for #295 rule 3 (the Python builder rejects this
        // at build time): an ORDER BY term that is neither an output field
        // nor a group key's source would make SQLite answer with an
        // arbitrary row's value.
        let plan = plan_with_materialization(record_fields(serde_json::json!([
            {"name": "acct", "column": "account_id", "path": []},
            {"name": "total", "path": [],
             "expr": {"fn": "sum", "column": "amount", "path": []}}
        ])));
        let projected = projected_record_fields(&plan)
            .expect("record plan resolves")
            .expect("record plan projects fields");

        let order = ferro_schema_ir::QueryOrderBy {
            column: "note".to_string(),
            direction: "asc".to_string(),
            path: vec![],
            nulls: "last".to_string(),
        };
        let err = record_order_by_expr(&order, &projected, "transaction", &JoinPlan::default())
            .expect_err("an ungrouped bare term must be rejected");
        let msg = err.to_string();
        assert!(
            msg.contains("note") && msg.contains("group key"),
            "must name the term and the rule: {msg}"
        );
    }

    #[test]
    fn record_plan_with_no_fields_is_rejected() {
        let plan = plan_with_materialization(record_fields(serde_json::json!([])));
        let err = projected_record_fields(&plan).expect_err("empty projection must be rejected");
        assert!(err.to_string().contains("at least one"), "got {err}");
    }

    #[test]
    fn instances_plan_is_rejected() {
        let plan = plan_with_materialization(serde_json::json!({
            "kind": "instances",
            "paths": [[
                {"relation": "account", "from_column": "account_id",
                 "to_table": "account", "to_column": "id"}
            ]]
        }));
        let err = projected_record_fields(&plan).expect_err("instances must be rejected");
        assert!(
            err.to_string().contains("joined-row hydration"),
            "got {err}"
        );
    }
}

#[cfg(test)]
mod instances_select_list_tests {
    //! Pin the instances plan's widened SELECT (#286): the root asterisk plus
    //! every included hop's complete column list, aliased `{alias}__{col}` so
    //! a hop column can never collide with a same-named root column in the
    //! result set — and the include edge rendered LEFT via the edge union.

    use super::{
        apply_include_select_list, apply_relation_joins, apply_select_list,
        instances_rows_to_parsed_data, query_join_plan, query_plan_from_ir_json,
        resolve_include_hops,
    };
    use crate::backend::{EngineRow, EngineValue};
    use sea_query::{Alias, PostgresQueryBuilder, Query};

    /// `Transaction.select().include(lambda t: t.account)` as it arrives on
    /// the wire: empty `joins`, a one-path instances plan.
    fn include_plan() -> crate::query::QueryPlan {
        let mut plan = query_plan_from_ir_json(
            &serde_json::json!({
                "ir_kind": "query",
                "ir_version": 16,
                "payload": {
                    "set": [],
                    "model_name": "Transaction",
                    "where": [], "order_by": [], "limit": null, "offset": null,
                    "m2m": null,
                    "joins": [],
                    "materialization": {"kind": "instances", "paths": [[
                        {"relation": "account", "from_column": "account_id",
                         "to_table": "account", "to_column": "id"}
                    ]]}
                }
            })
            .to_string(),
        )
        .expect("envelope parses");
        // The walkers resolve each included table's registration before
        // hydrating; mirror that (columns sort alphabetically here: id, label).
        plan.hop_registrations.insert(
            "account".to_string(),
            crate::state::RegisteredModel::new_for_test(
                serde_json::json!({
                    "properties": {
                        "id": {"type": "integer", "primary_key": true},
                        "label": {"type": "string"}
                    }
                }),
                "account".to_string(),
            ),
        );
        plan
    }

    #[test]
    fn an_included_table_without_a_primary_key_says_loading_runs_the_identity_protocol() {
        let mut plan = include_plan();
        plan.hop_registrations.insert(
            "account".to_string(),
            crate::state::RegisteredModel::new_for_test(
                serde_json::json!({"properties": {"label": {"type": "string"}}}),
                "account".to_string(),
            ),
        );
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");
        let ferro_schema_ir::Materialization::Instances { paths } = &plan.materialization else {
            panic!("include plan expected");
        };
        let Err(err) = resolve_include_hops(paths, &join_plan, &plan) else {
            panic!("a table without a primary key must be refused");
        };
        assert!(
            err.to_string()
                .contains("loading runs the identity protocol per hop"),
            "msg: {err}"
        );
    }

    #[test]
    fn rendered_select_widens_with_aliased_hop_columns_and_left_join() {
        let plan = include_plan();
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");
        let ferro_schema_ir::Materialization::Instances { paths } = &plan.materialization else {
            panic!("include plan expected");
        };
        let hops = resolve_include_hops(paths, &join_plan, &plan).expect("hops resolve");
        assert_eq!(hops.len(), 1);
        assert_eq!(hops[0].relation, "account");
        assert_eq!(hops[0].alias, "j1_account");
        assert!(hops[0].parent_path.is_empty());

        let mut select = Query::select();
        let root = ["id".to_string(), "account_id".to_string()];
        apply_select_list(&mut select, "transaction", &root, None, &join_plan)
            .expect("root columns render");
        apply_include_select_list(&mut select, &hops);
        select.from(Alias::new("transaction"));
        apply_relation_joins(&mut select, &join_plan).expect("joins render");

        let sql = select.to_string(PostgresQueryBuilder);
        assert_eq!(
            sql,
            "SELECT \"transaction\".\"id\", \"transaction\".\"account_id\", \
             \"j1_account\".\"id\" AS \"j1_account__id\", \
             \"j1_account\".\"label\" AS \"j1_account__label\" \
             FROM \"transaction\" \
             LEFT JOIN \"account\" AS \"j1_account\" ON \
             \"transaction\".\"account_id\" = \"j1_account\".\"id\""
        );
    }

    #[test]
    fn instances_rows_partition_and_decode_root_and_hop_independently() {
        // One fetched row splits into the root's unaliased columns (decoded by
        // the root plan) and the hop's aliased columns (decoded by the HOP
        // model's own codec plan), with the hop PK extracted for the identity
        // protocol.
        let plan = include_plan();
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");
        let ferro_schema_ir::Materialization::Instances { paths } = &plan.materialization else {
            panic!("include plan expected");
        };
        let hops = resolve_include_hops(paths, &join_plan, &plan).expect("hops resolve");
        let root = crate::state::RegisteredModel::new_for_test(
            serde_json::json!({
                "properties": {
                    "amount": {"type": "integer"},
                    "id": {"type": "integer", "primary_key": true}
                }
            }),
            "transaction".to_string(),
        );

        let rows = vec![EngineRow {
            values: vec![
                ("id".to_string(), EngineValue::I64(7)),
                ("amount".to_string(), EngineValue::I64(120)),
                ("account_id".to_string(), EngineValue::I64(3)),
                ("j1_account__id".to_string(), EngineValue::I64(3)),
                (
                    "j1_account__label".to_string(),
                    EngineValue::String("a1".to_string()),
                ),
            ],
        }];
        let parsed = instances_rows_to_parsed_data(rows, &root, Some("id"), &hops);
        assert_eq!(parsed.len(), 1);
        let (root_row, hop_rows) = &parsed[0];
        assert_eq!(root_row.0.as_deref(), Some("7"));
        assert_eq!(root_row.1.len(), 3, "root keeps its unaliased columns");
        assert_eq!(hop_rows.len(), 1);
        assert_eq!(hop_rows[0].0.as_deref(), Some("3"), "hop PK extracted");
        // Hop columns arrive under their BARE names (alias prefix stripped).
        let hop_cols: Vec<&str> = hop_rows[0].1.iter().map(|(c, _)| c.as_str()).collect();
        assert_eq!(hop_cols, vec!["id", "label"]);
    }

    #[test]
    fn left_missed_hop_row_decodes_to_pk_none() {
        // A LEFT join that matched no row (NULL FK) yields a hop slice whose
        // PK is None — the graph hydrator's loaded-`None` signal.
        let plan = include_plan();
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");
        let ferro_schema_ir::Materialization::Instances { paths } = &plan.materialization else {
            panic!("include plan expected");
        };
        let hops = resolve_include_hops(paths, &join_plan, &plan).expect("hops resolve");
        let root = crate::state::RegisteredModel::new_for_test(
            serde_json::json!({
                "properties": {"id": {"type": "integer", "primary_key": true}}
            }),
            "transaction".to_string(),
        );

        let rows = vec![EngineRow {
            values: vec![
                ("id".to_string(), EngineValue::I64(9)),
                ("account_id".to_string(), EngineValue::Null),
                ("j1_account__id".to_string(), EngineValue::Null),
                ("j1_account__label".to_string(), EngineValue::Null),
            ],
        }];
        let parsed = instances_rows_to_parsed_data(rows, &root, Some("id"), &hops);
        let (root_row, hop_rows) = &parsed[0];
        assert_eq!(root_row.0.as_deref(), Some("9"), "root row retained");
        assert!(hop_rows[0].0.is_none(), "missed hop has no PK");
    }
}

#[cfg(test)]
mod mutation_qualification_tests {
    //! Pin root-alias qualification in mutating WHERE clauses (#269).
    //!
    //! `update_filtered`/`delete_filtered` assemble their statements inside async
    //! pyfunctions with no directly callable seam, so these tests rebuild the same
    //! statement shape (`Query::delete()` / `UpdateStatement` +
    //! `query_condition_for_backend(.., Some(&table_name))`) and assert the rendered
    //! SQL qualifies the WHERE column on both dialects.

    use super::{
        delete_statement, query_condition_for_backend, query_join_plan, query_plan_from_ir_json,
    };
    use crate::state::Dialect;
    use sea_query::{Alias, PostgresQueryBuilder, Query, SqliteQueryBuilder, UpdateStatement};

    fn widget_plan() -> crate::query::QueryPlan {
        query_plan_from_ir_json(
            &serde_json::json!({
                "ir_kind": "query",
                "ir_version": 16,
                "payload": {
                    "set": [],
                    "model_name": "Widget",
                    "where": [{
                        "node_kind": "leaf",
                        "operator": "==",
                        "column": "name",
                        "value": {"kind": "string", "value": "a"},
                        "path": []
                    }],
                    "order_by": [],
                    "m2m": null, "materialization": {"kind": "root_instances"},
                    "joins": []
                }
            })
            .to_string(),
        )
        .expect("v2 envelope parses")
    }

    #[test]
    fn delete_where_column_is_root_qualified_on_both_dialects() {
        let plan = widget_plan();
        for backend in [Dialect::Sqlite, Dialect::Postgres] {
            let mut delete = Query::delete();
            delete
                .from_table(Alias::new("widget"))
                .cond_where(query_condition_for_backend(&plan, backend, Some("widget")).unwrap());
            let sql = match backend {
                Dialect::Postgres => delete.to_string(PostgresQueryBuilder),
                Dialect::Sqlite => delete.to_string(SqliteQueryBuilder),
            };
            assert!(
                sql.contains("\"widget\".\"name\"") || sql.contains("`widget`.`name`"),
                "DELETE WHERE column must be root-qualified on {backend:?}: {sql}"
            );
        }
    }

    /// A `transaction` delete whose `where` reads `memo` and the relation
    /// paths of `joins`, with each table it reaches registered the way the
    /// walker resolves it before rendering.
    fn related_delete_plan(
        predicate: serde_json::Value,
        joins: serde_json::Value,
    ) -> crate::query::QueryPlan {
        let mut plan = query_plan_from_ir_json(
            &serde_json::json!({
                "ir_kind": "query",
                "ir_version": 16,
                "payload": {
                    "set": [],
                    "model_name": "Transaction",
                    "where": predicate,
                    "order_by": [],
                    "limit": null, "offset": null, "m2m": null,
                    "materialization": {"kind": "root_instances"},
                    "joins": joins
                }
            })
            .to_string(),
        )
        .expect("v2 envelope parses");
        for table in ["account", "owner"] {
            plan.hop_registrations.insert(
                table.to_string(),
                crate::state::RegisteredModel::new_for_test(
                    serde_json::json!({
                        "properties": {"label": {"type": "string"}, "name": {"type": "string"}}
                    }),
                    table.to_string(),
                ),
            );
            plan.hop_enum_udt
                .insert(table.to_string(), std::collections::HashMap::new());
        }
        plan
    }

    fn leaf(column: &str, value: &str, path: &[&str]) -> serde_json::Value {
        serde_json::json!({
            "node_kind": "leaf", "operator": "==", "column": column,
            "value": {"kind": "string", "value": value}, "path": path
        })
    }

    fn rendered_delete(plan: &crate::query::QueryPlan, backend: Dialect) -> (String, usize) {
        let join_plan = query_join_plan(plan, "transaction", &[]).expect("join plan");
        let (sql, values) =
            delete_statement(plan, "transaction", Some(&join_plan), backend).expect("renders");
        (sql, values.0.len())
    }

    /// A two-hop path is an `EXISTS` whose first hop is correlated on the
    /// deleted row's foreign key and whose second is joined to the first;
    /// the root's own column stays on the deleted row.
    #[test]
    fn delete_reading_a_two_hop_path_is_a_correlated_exists_on_both_dialects() {
        let plan = related_delete_plan(
            serde_json::json!([
                leaf("memo", "rent", &[]),
                leaf("name", "Ada", &["account", "owner"])
            ]),
            serde_json::json!([{"join_type": "inner", "path": [
                {"relation": "account", "from_column": "account_id",
                 "to_table": "account", "to_column": "id"},
                {"relation": "owner", "from_column": "owner_id",
                 "to_table": "owner", "to_column": "id"}
            ]}]),
        );
        let shape = "DELETE FROM \"transaction\" WHERE \"transaction\".\"memo\" = {1} AND \
             EXISTS(SELECT 1 FROM \"account\" AS \"j1_account\" \
             INNER JOIN \"owner\" AS \"j2_owner\" ON \"j2_owner\".\"id\" = \"j1_account\".\"owner_id\" \
             WHERE \"j1_account\".\"id\" = \"transaction\".\"account_id\" AND \"j2_owner\".\"name\" = {2})";
        for (backend, first, second) in
            [(Dialect::Postgres, "$1", "$2"), (Dialect::Sqlite, "?", "?")]
        {
            assert_eq!(
                rendered_delete(&plan, backend),
                (shape.replace("{1}", first).replace("{2}", second), 2),
                "{backend:?}"
            );
        }
    }

    /// An `or` that reads a root column and a related one moves whole into
    /// the `EXISTS`, the root column still read from the deleted row.
    #[test]
    fn delete_with_an_or_of_a_root_and_a_related_column_is_one_exists_on_both_dialects() {
        let plan = related_delete_plan(
            serde_json::json!([{
                "node_kind": "compound", "operator": "OR",
                "left": leaf("memo", "rent", &[]),
                "right": leaf("label", "a1", &["account"])
            }]),
            serde_json::json!([{"join_type": "inner", "path": [
                {"relation": "account", "from_column": "account_id",
                 "to_table": "account", "to_column": "id"}
            ]}]),
        );
        let shape = "DELETE FROM \"transaction\" WHERE \
             EXISTS(SELECT 1 FROM \"account\" AS \"j1_account\" \
             WHERE \"j1_account\".\"id\" = \"transaction\".\"account_id\" \
             AND (\"transaction\".\"memo\" = {1} OR \"j1_account\".\"label\" = {2}))";
        for (backend, first, second) in
            [(Dialect::Postgres, "$1", "$2"), (Dialect::Sqlite, "?", "?")]
        {
            assert_eq!(
                rendered_delete(&plan, backend),
                (shape.replace("{1}", first).replace("{2}", second), 2),
                "{backend:?}"
            );
        }
    }

    #[test]
    fn update_where_column_is_root_qualified_on_both_dialects() {
        let plan = widget_plan();
        for backend in [Dialect::Sqlite, Dialect::Postgres] {
            let mut update = UpdateStatement::new()
                .table(Alias::new("widget"))
                .cond_where(query_condition_for_backend(&plan, backend, Some("widget")).unwrap())
                .to_owned();
            update.value(Alias::new("name"), "b");
            let sql = match backend {
                Dialect::Postgres => update.to_string(PostgresQueryBuilder),
                Dialect::Sqlite => update.to_string(SqliteQueryBuilder),
            };
            assert!(
                sql.contains("\"widget\".\"name\" =") || sql.contains("`widget`.`name` ="),
                "UPDATE WHERE column must be root-qualified on {backend:?}: {sql}"
            );
            // SET assignment column must stay bare (SQL forbids qualified SET targets).
            assert!(
                sql.contains("SET \"name\"") || sql.contains("SET `name`"),
                "UPDATE SET column must stay unqualified on {backend:?}: {sql}"
            );
        }
    }
}

#[cfg(test)]
mod select_join_render_tests {
    //! Pin the FULL rendered SELECT SQL for a joined query (#271) — including the
    //! `INNER JOIN <table> AS <alias> ON <prev>.<from_column> = <alias>.<to_column>`
    //! clause text `apply_relation_joins` renders. Task 3 (#270) only pinned the
    //! `JoinPlan` struct's alias fields at the unit level; the reviewer flagged the
    //! missing rendered-SQL pin, closed here since this slice extends the exact
    //! same SELECT-walker seam to `ORDER BY`.

    use super::{
        apply_relation_joins, query_condition_with_joins, query_join_plan, query_plan_from_ir_json,
    };
    use crate::state::Dialect;
    use sea_query::{Alias, Order, PostgresQueryBuilder, SelectStatement};

    /// `Transaction -> account` traversed by BOTH a `where()` leaf and an
    /// `order_by` term on the same path — the one-join acceptance criterion.
    fn shared_path_plan() -> crate::query::QueryPlan {
        query_plan_from_ir_json(
            &serde_json::json!({
                "ir_kind": "query",
                "ir_version": 16,
                "payload": {
                    "set": [],
                    "model_name": "Transaction",
                    "where": [{
                        "node_kind": "leaf",
                        "operator": "==",
                        "column": "label",
                        "value": {"kind": "string", "value": "a1"},
                        "path": ["account"]
                    }],
                    "order_by": [{"column": "name", "direction": "asc", "path": ["account"], "nulls": "last"}],
                    "limit": null, "offset": null, "m2m": null, "materialization": {"kind": "root_instances"},
                    "joins": [
                        {"join_type": "inner", "path": [
                            {"relation": "account", "from_column": "account_id",
                             "to_table": "account", "to_column": "id"}
                        ]}
                    ]
                }
            })
            .to_string(),
        )
        .expect("v2 envelope parses")
    }

    #[test]
    fn rendered_select_pins_join_clause_and_dedups_shared_where_order_by_path() {
        let mut plan = shared_path_plan();
        // The walkers resolve each joined table's registration + enum catalog
        // before building conditions; mirror that for the traversed `label` leaf
        // (path [account] -> table "account").
        plan.hop_registrations.insert(
            "account".to_string(),
            crate::state::RegisteredModel::new_for_test(
                serde_json::json!({
                    "properties": {"label": {"type": "string"}, "name": {"type": "string"}}
                }),
                "account".to_string(),
            ),
        );
        plan.hop_enum_udt
            .insert("account".to_string(), std::collections::HashMap::new());
        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");

        let mut select = SelectStatement::new();
        select
            .column((Alias::new("transaction"), sea_query::Asterisk))
            .from(Alias::new("transaction"));
        apply_relation_joins(&mut select, &join_plan).expect("joins render");
        select.cond_where(
            query_condition_with_joins(&plan, Dialect::Postgres, "transaction", &join_plan)
                .expect("condition builds"),
        );
        for order in &plan.order_by {
            let col = crate::query::qualify_column_with_joins(
                "transaction",
                &join_plan,
                &order.column,
                &order.path,
            )
            .expect("order_by column qualifies by its join alias");
            select.order_by_expr(col.into(), Order::Asc);
        }

        let sql = select.to_string(PostgresQueryBuilder);

        let expected_join = "INNER JOIN \"account\" AS \"j1_account\" ON \
             \"transaction\".\"account_id\" = \"j1_account\".\"id\"";
        assert!(
            sql.contains(expected_join),
            "expected the exact rendered JOIN clause, got: {sql}"
        );
        // Same relation path referenced by both the WHERE leaf and the order_by
        // term must still render exactly ONE join (#270/#271 acceptance).
        assert_eq!(
            sql.matches("INNER JOIN").count(),
            1,
            "shared where()/order_by path must render exactly one JOIN: {sql}"
        );
        assert!(
            sql.contains("WHERE \"j1_account\".\"label\""),
            "WHERE leaf must qualify by the shared join alias: {sql}"
        );
        assert!(
            sql.contains("ORDER BY \"j1_account\".\"name\""),
            "ORDER BY must qualify by the shared join alias: {sql}"
        );
    }

    /// Build a plain `SELECT * FROM <root>` with the plan's relation joins
    /// rendered — the exact seam both `fetch_filtered` and `count_filtered`
    /// call (`apply_relation_joins`), so a rendered-SQL pin here covers both.
    fn render_joined_select(plan: &crate::query::QueryPlan, root_table: &str) -> String {
        let join_plan = query_join_plan(plan, root_table, &[]).expect("join plan");
        let mut select = SelectStatement::new();
        select
            .column((Alias::new(root_table), sea_query::Asterisk))
            .from(Alias::new(root_table));
        apply_relation_joins(&mut select, &join_plan).expect("joins render");
        select.to_string(PostgresQueryBuilder)
    }

    fn joined_plan(joins: serde_json::Value, model_name: &str) -> crate::query::QueryPlan {
        query_plan_from_ir_json(
            &serde_json::json!({
                "ir_kind": "query",
                "ir_version": 16,
                "payload": {
                    "set": [],
                    "model_name": model_name,
                    "where": [], "order_by": [],
                    "limit": null, "offset": null, "m2m": null, "materialization": {"kind": "root_instances"},
                    "joins": joins
                }
            })
            .to_string(),
        )
        .expect("v2 envelope parses")
    }

    /// `t.account == instance` desugars to a foreign-key column leaf (`account_id`) with
    /// an EMPTY path and NO joins entry — the join-free proof (#273). The
    /// rendered SELECT must contain no JOIN and a WHERE qualified by the ROOT
    /// table's `account_id`, never a relation alias.
    #[test]
    fn rendered_select_instance_equality_is_join_free() {
        let plan = query_plan_from_ir_json(
            &serde_json::json!({
                "ir_kind": "query",
                "ir_version": 16,
                "payload": {
                    "set": [],
                    "model_name": "Transaction",
                    "where": [{
                        "node_kind": "leaf",
                        "operator": "==",
                        "column": "account_id",
                        "value": {"kind": "int", "value": 7},
                        "path": []
                    }],
                    "order_by": [], "limit": null, "offset": null, "m2m": null, "materialization": {"kind": "root_instances"},
                    "joins": []
                }
            })
            .to_string(),
        )
        .expect("v2 envelope parses");

        let join_plan = query_join_plan(&plan, "transaction", &[]).expect("join plan");
        let mut select = SelectStatement::new();
        select
            .column((Alias::new("transaction"), sea_query::Asterisk))
            .from(Alias::new("transaction"));
        apply_relation_joins(&mut select, &join_plan).expect("joins render");
        select.cond_where(
            query_condition_with_joins(&plan, Dialect::Postgres, "transaction", &join_plan)
                .expect("condition builds"),
        );
        let sql = select.to_string(PostgresQueryBuilder);

        assert!(
            !sql.contains("JOIN"),
            "instance equality must be join-free: {sql}"
        );
        assert!(
            sql.contains("WHERE \"transaction\".\"account_id\""),
            "WHERE must filter the ROOT-qualified foreign-key column: {sql}"
        );
    }

    /// A `.left_join(t.account)` renders a LEFT JOIN clause (#272 NULL retention).
    #[test]
    fn rendered_select_pins_left_join_clause() {
        let plan = joined_plan(
            serde_json::json!([
                {"join_type": "left", "path": [
                    {"relation": "account", "from_column": "account_id",
                     "to_table": "account", "to_column": "id"}
                ]}
            ]),
            "Note",
        );
        let sql = render_joined_select(&plan, "note");
        let expected = "LEFT JOIN \"account\" AS \"j1_account\" ON \
             \"note\".\"account_id\" = \"j1_account\".\"id\"";
        assert!(
            sql.contains(expected),
            "expected LEFT JOIN clause, got: {sql}"
        );
        assert_eq!(sql.matches("LEFT JOIN").count(), 1, "one LEFT JOIN: {sql}");
        assert_eq!(sql.matches("INNER JOIN").count(), 0, "no INNER JOIN: {sql}");
    }

    /// Whole-path LEFT: a 2-hop `.left_join` renders BOTH edges LEFT (#272).
    #[test]
    fn rendered_select_whole_path_left_renders_both_hops_left() {
        let plan = joined_plan(
            serde_json::json!([
                {"join_type": "left", "path": [
                    {"relation": "account", "from_column": "account_id",
                     "to_table": "account", "to_column": "id"},
                    {"relation": "owner", "from_column": "owner_id",
                     "to_table": "owner", "to_column": "id"}
                ]}
            ]),
            "Transaction",
        );
        let sql = render_joined_select(&plan, "transaction");
        assert!(
            sql.contains("LEFT JOIN \"account\" AS \"j1_account\""),
            "hop-1 LEFT JOIN: {sql}"
        );
        assert!(
            sql.contains(
                "LEFT JOIN \"owner\" AS \"j2_owner\" ON \
                 \"j1_account\".\"owner_id\" = \"j2_owner\".\"id\""
            ),
            "hop-2 LEFT JOIN chained off hop-1 alias: {sql}"
        );
        assert_eq!(sql.matches("LEFT JOIN").count(), 2, "two LEFT JOINs: {sql}");
        assert_eq!(sql.matches("INNER JOIN").count(), 0, "no INNER JOIN: {sql}");
    }

    /// Mixed case (#272 pin): a `"left"` `[account]` entry and an `"inner"`
    /// `[account, owner]` entry render TWO joins (shared prefix dedups) — the
    /// account edge LEFT, the owner edge INNER — regardless of entry order.
    #[test]
    fn rendered_select_mixed_left_prefix_inner_suffix_is_order_independent() {
        let left_first = serde_json::json!([
            {"join_type": "left", "path": [
                {"relation": "account", "from_column": "account_id",
                 "to_table": "account", "to_column": "id"}
            ]},
            {"join_type": "inner", "path": [
                {"relation": "account", "from_column": "account_id",
                 "to_table": "account", "to_column": "id"},
                {"relation": "owner", "from_column": "owner_id",
                 "to_table": "owner", "to_column": "id"}
            ]}
        ]);
        let inner_first = serde_json::json!([
            {"join_type": "inner", "path": [
                {"relation": "account", "from_column": "account_id",
                 "to_table": "account", "to_column": "id"},
                {"relation": "owner", "from_column": "owner_id",
                 "to_table": "owner", "to_column": "id"}
            ]},
            {"join_type": "left", "path": [
                {"relation": "account", "from_column": "account_id",
                 "to_table": "account", "to_column": "id"}
            ]}
        ]);
        for joins in [left_first, inner_first] {
            let plan = joined_plan(joins, "Transaction");
            let sql = render_joined_select(&plan, "transaction");
            assert_eq!(
                sql.matches(" JOIN ").count(),
                2,
                "shared prefix dedups to exactly two joins: {sql}"
            );
            assert!(
                sql.contains("LEFT JOIN \"account\" AS \"j1_account\""),
                "account edge LEFT: {sql}"
            );
            assert!(
                sql.contains("INNER JOIN \"owner\" AS \"j2_owner\""),
                "owner edge INNER: {sql}"
            );
        }
    }
}

#[cfg(test)]
mod order_by_nulls_render_tests {
    //! #392: required `order_by[].nulls` renders native NULLS FIRST/LAST or
    //! plain ASC/DESC when `native`. Missing key fails at IR decode.

    use super::apply_order_by_term;
    use sea_query::{Alias, Expr, PostgresQueryBuilder, Query, SqliteQueryBuilder};

    fn order_term(column: &str, direction: &str, nulls: &str) -> ferro_schema_ir::QueryOrderBy {
        ferro_schema_ir::QueryOrderBy {
            column: column.to_string(),
            direction: direction.to_string(),
            path: vec![],
            nulls: nulls.to_string(),
        }
    }

    fn render_order_sql(
        order: &ferro_schema_ir::QueryOrderBy,
        postgres: bool,
    ) -> Result<String, String> {
        let mut select = Query::select();
        select
            .column(Alias::new("pinned_at"))
            .from(Alias::new("item"));
        let col = Expr::col((Alias::new("item"), Alias::new(order.column.as_str())));
        apply_order_by_term(&mut select, col.into(), order).map_err(|e| e.to_string())?;
        Ok(if postgres {
            select.to_string(PostgresQueryBuilder)
        } else {
            select.to_string(SqliteQueryBuilder)
        })
    }

    #[test]
    fn nulls_last_with_desc_emits_native_clause_on_both_dialects() {
        let order = order_term("pinned_at", "desc", "last");
        for (postgres, label) in [(true, "postgres"), (false, "sqlite")] {
            let sql = render_order_sql(&order, postgres).expect(label);
            assert!(
                sql.contains("ORDER BY") && sql.contains("DESC") && sql.contains("NULLS LAST"),
                "{label} must emit native NULLS LAST: {sql}"
            );
            assert!(
                !sql.contains("IS NULL"),
                "{label} must not emulate with IS NULL: {sql}"
            );
        }
    }

    #[test]
    fn nulls_first_emits_native_clause_on_both_dialects() {
        let order = order_term("pinned_at", "asc", "first");
        for (postgres, label) in [(true, "postgres"), (false, "sqlite")] {
            let sql = render_order_sql(&order, postgres).expect(label);
            assert!(
                sql.contains("ASC") && sql.contains("NULLS FIRST"),
                "{label} must emit native NULLS FIRST: {sql}"
            );
        }
    }

    #[test]
    fn native_nulls_keeps_plain_direction_without_nulls_clause() {
        let order = order_term("pinned_at", "desc", "native");
        for (postgres, label) in [(true, "postgres"), (false, "sqlite")] {
            let sql = render_order_sql(&order, postgres).expect(label);
            assert!(sql.contains("DESC"), "{label} must still emit DESC: {sql}");
            assert!(
                !sql.contains("NULLS"),
                "{label} must omit NULLS for native: {sql}"
            );
        }
    }

    #[test]
    fn nulls_token_is_case_insensitive() {
        for token in ["LAST", "Last", "FIRST", "First", "NATIVE", "Native"] {
            let order = order_term("pinned_at", "desc", token);
            let sql = render_order_sql(&order, true).unwrap_or_else(|e| panic!("{token}: {e}"));
            let expected = if token.eq_ignore_ascii_case("last") {
                "NULLS LAST"
            } else if token.eq_ignore_ascii_case("first") {
                "NULLS FIRST"
            } else {
                continue;
            };
            assert!(
                sql.contains(expected),
                "case-insensitive {token:?} must emit {expected}: {sql}"
            );
        }
        let native = order_term("pinned_at", "desc", "NATIVE");
        let sql = render_order_sql(&native, true).expect("native");
        assert!(
            !sql.contains("NULLS"),
            "case-insensitive NATIVE must omit NULLS clause: {sql}"
        );
    }

    #[test]
    fn junk_nulls_errors_loudly_not_silently() {
        let order = order_term("pinned_at", "desc", "sideways");
        let err = render_order_sql(&order, true).expect_err("junk nulls must fail");
        assert!(
            err.contains("sideways"),
            "error must name the bad value: {err}"
        );
        assert!(
            err.contains("first") && err.contains("last") && err.contains("native"),
            "error must name the accepted tokens: {err}"
        );
    }
}

#[cfg(test)]
mod save_mode_sql_tests {
    use super::{
        BindInput, SaveMode, UpdateByPkSql, build_save_sql, build_update_by_pk_sql, parse_save_mode,
    };
    use crate::state::Dialect;
    use std::collections::{HashMap, HashSet};

    fn widget_schema() -> serde_json::Value {
        serde_json::json!({
            "properties": {
                "id": {"type": "integer", "primary_key": true, "autoincrement": true},
                "name": {"type": "string"}
            }
        })
    }

    fn widget_inputs(id: serde_json::Value, name: &str) -> Vec<(String, BindInput)> {
        vec![
            ("id".to_string(), BindInput::Json(id)),
            ("name".to_string(), BindInput::Json(serde_json::json!(name))),
        ]
    }

    fn build_save(
        inputs: &[(String, BindInput)],
        pk_is_auto: bool,
        mode: SaveMode,
        backend: Dialect,
    ) -> (String, sea_query::Values, Vec<String>) {
        build_save_sql(
            &crate::state::RegisteredModel::new_for_test(widget_schema(), "widget".to_string()),
            "widget",
            inputs,
            Some("id"),
            pk_is_auto,
            mode,
            backend,
            &HashMap::new(),
            &HashSet::new(),
            &HashMap::new(),
        )
        .expect("build_save_sql should succeed")
    }

    fn build_update(
        schema: &serde_json::Value,
        inputs: &[(String, BindInput)],
        pk_col: Option<&str>,
        backend: Dialect,
    ) -> super::PyResult<UpdateByPkSql> {
        build_update_by_pk_sql(
            &crate::state::RegisteredModel::new_for_test(schema.clone(), "test_table".to_string()),
            "widget",
            inputs,
            pk_col,
            backend,
            &HashMap::new(),
            &HashSet::new(),
            &HashMap::new(),
        )
    }

    #[test]
    fn parse_save_mode_accepts_insert_and_upsert() {
        assert_eq!(parse_save_mode("insert").unwrap(), SaveMode::Insert);
        assert_eq!(parse_save_mode("upsert").unwrap(), SaveMode::Upsert);
    }

    #[test]
    fn parse_save_mode_rejects_unknown_mode_with_pyvalueerror() {
        pyo3::Python::attach(|py| {
            let err = parse_save_mode("update").expect_err("unknown mode must be rejected");
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            let msg = err.to_string();
            assert!(
                msg.contains("insert") && msg.contains("upsert") && msg.contains("update"),
                "message should name the accepted modes and the offender: {msg}"
            );
        });
    }

    #[test]
    fn insert_mode_renders_no_on_conflict_even_with_pk_provided() {
        for backend in [Dialect::Sqlite, Dialect::Postgres] {
            let (sql, _, _) = build_save(
                &widget_inputs(serde_json::json!(1), "a"),
                true,
                SaveMode::Insert,
                backend,
            );
            assert!(
                !sql.contains("ON CONFLICT"),
                "insert mode must render a plain INSERT on {backend:?}: {sql}"
            );
        }
    }

    #[test]
    fn upsert_mode_renders_on_conflict_do_update_when_pk_provided() {
        for backend in [Dialect::Sqlite, Dialect::Postgres] {
            let (sql, _, _) = build_save(
                &widget_inputs(serde_json::json!(1), "a"),
                true,
                SaveMode::Upsert,
                backend,
            );
            let conflict_clause = sql.split("ON CONFLICT").nth(1).unwrap_or_else(|| {
                panic!("upsert with provided PK must ON CONFLICT on {backend:?}: {sql}")
            });
            assert!(
                conflict_clause.contains("\"name\""),
                "non-PK column must be in the update list on {backend:?}: {sql}"
            );
            assert!(
                !conflict_clause.contains("\"id\" ="),
                "PK must not be reassigned in the update list on {backend:?}: {sql}"
            );
        }
    }

    #[test]
    fn upsert_mode_without_pk_on_auto_pk_is_plain_insert() {
        let (sql, _, _) = build_save(
            &widget_inputs(serde_json::Value::Null, "a"),
            true,
            SaveMode::Upsert,
            Dialect::Sqlite,
        );
        assert!(
            !sql.contains("ON CONFLICT"),
            "unset auto PK has nothing to conflict on: {sql}"
        );
        let (insert, returning) = sql.split_once(" RETURNING ").expect("reads the key back");
        assert!(
            !insert.contains("\"id\""),
            "unset auto PK must be omitted from the column list: {sql}"
        );
        assert_eq!(returning, "\"id\"");
    }

    #[test]
    fn insert_mode_preserves_postgres_returning_for_auto_pk() {
        for backend in [Dialect::Postgres, Dialect::Sqlite] {
            let (sql, _, returning) = build_save(
                &widget_inputs(serde_json::Value::Null, "a"),
                true,
                SaveMode::Insert,
                backend,
            );
            assert_eq!(
                returning,
                ["id"],
                "auto PK left unset reads back on {backend:?}"
            );
            assert!(sql.ends_with(" RETURNING \"id\""), "sql: {sql}");

            let (sql, _, returning) = build_save(
                &widget_inputs(serde_json::json!(4), "a"),
                true,
                SaveMode::Insert,
                backend,
            );
            assert!(returning.is_empty(), "a given key reads nothing back");
            assert!(!sql.contains("RETURNING"), "sql: {sql}");
        }
    }

    fn ledger_schema() -> serde_json::Value {
        serde_json::json!({
            "properties": {
                "id": {"type": "integer", "primary_key": true, "autoincrement": true},
                "amount_minor": {"type": "integer"},
                "direction": {
                    "type": "integer",
                    "generated": {
                        "kind": "func",
                        "name": "sign",
                        "args": [{"kind": "column", "name": "amount_minor"}]
                    }
                }
            }
        })
    }

    #[test]
    fn a_generated_column_is_read_back_by_insert_and_update_on_both_dialects() {
        let model =
            crate::state::RegisteredModel::new_for_test(ledger_schema(), "ledger".to_string());
        let inputs = vec![
            ("id".to_string(), BindInput::Json(serde_json::Value::Null)),
            (
                "amount_minor".to_string(),
                BindInput::Json(serde_json::json!(-5)),
            ),
        ];
        for backend in [Dialect::Postgres, Dialect::Sqlite] {
            let (sql, _, returning) = build_save_sql(
                &model,
                "ledger",
                &inputs,
                Some("id"),
                true,
                SaveMode::Insert,
                backend,
                &HashMap::new(),
                &HashSet::new(),
                &HashMap::new(),
            )
            .expect("insert");
            assert_eq!(returning, ["id", "direction"]);
            assert!(
                sql.ends_with(" RETURNING \"id\", \"direction\""),
                "sql: {sql}"
            );

            let update_inputs = vec![
                ("id".to_string(), BindInput::Json(serde_json::json!(1))),
                (
                    "amount_minor".to_string(),
                    BindInput::Json(serde_json::json!(7)),
                ),
            ];
            let UpdateByPkSql::Update(sql, _) = build_update_by_pk_sql(
                &model,
                "ledger",
                &update_inputs,
                Some("id"),
                backend,
                &HashMap::new(),
                &HashSet::new(),
                &HashMap::new(),
            )
            .expect("update") else {
                panic!("expected an UPDATE");
            };
            assert!(sql.ends_with(" RETURNING \"direction\""), "sql: {sql}");
        }
    }

    #[test]
    fn update_by_pk_sets_non_pk_columns_and_filters_on_pk() {
        let result = build_update(
            &widget_schema(),
            &widget_inputs(serde_json::json!(1), "a"),
            Some("id"),
            Dialect::Sqlite,
        )
        .expect("update build should succeed");
        let UpdateByPkSql::Update(sql, values) = result else {
            panic!("expected an UPDATE statement");
        };
        assert_eq!(sql, "UPDATE \"widget\" SET \"name\" = ? WHERE \"id\" = ?");
        assert_eq!(values.0.len(), 2, "one SET bind + one WHERE bind");

        let result = build_update(
            &widget_schema(),
            &widget_inputs(serde_json::json!(1), "a"),
            Some("id"),
            Dialect::Postgres,
        )
        .expect("update build should succeed");
        let UpdateByPkSql::Update(sql, _) = result else {
            panic!("expected an UPDATE statement");
        };
        assert_eq!(sql, "UPDATE \"widget\" SET \"name\" = $1 WHERE \"id\" = $2");
    }

    #[test]
    fn update_by_pk_requires_pk_value() {
        pyo3::Python::attach(|py| {
            let err = build_update(
                &widget_schema(),
                &widget_inputs(serde_json::Value::Null, "a"),
                Some("id"),
                Dialect::Sqlite,
            )
            .expect_err("null PK value must be rejected");
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            assert!(err.to_string().contains("primary key"), "msg: {err}");
        });
    }

    #[test]
    fn update_by_pk_on_pk_only_model_renders_existence_check() {
        let schema = serde_json::json!({
            "properties": {
                "id": {"type": "integer", "primary_key": true, "autoincrement": false}
            }
        });
        let inputs = vec![("id".to_string(), BindInput::Json(serde_json::json!(7)))];
        let result = build_update(&schema, &inputs, Some("id"), Dialect::Sqlite)
            .expect("pk-only build should succeed");
        let UpdateByPkSql::ExistenceCheck(sql, values) = result else {
            panic!("expected an existence check for a PK-only model");
        };
        assert!(
            sql.starts_with("SELECT COUNT(") && sql.contains("WHERE \"id\" = ?"),
            "sql: {sql}"
        );
        assert_eq!(values.0.len(), 1);
    }

    #[test]
    fn update_by_pk_without_pk_column_errors() {
        pyo3::Python::attach(|py| {
            let schema = serde_json::json!({"properties": {"name": {"type": "string"}}});
            let inputs = vec![("name".to_string(), BindInput::Json(serde_json::json!("a")))];
            let err = build_update(&schema, &inputs, None, Dialect::Sqlite)
                .expect_err("a model without a PK cannot be updated by PK");
            assert!(err.is_instance_of::<pyo3::exceptions::PyValueError>(py));
            assert!(err.to_string().contains("primary key"), "msg: {err}");
        });
    }
}

#[cfg(test)]
mod executor_tests {
    use super::Executor;
    use crate::backend::{EngineBindValue, EngineHandle};
    use crate::state::{ConnectionSlot, TransactionConnection};
    use sqlx::sqlite::SqlitePoolOptions;
    use std::sync::Arc;

    /// max_connections(1): one shared in-memory database, and any query the
    /// executor wrongly routed to the pool while the tx holds the only
    /// connection would hang instead of silently passing.
    async fn sqlite_engine() -> EngineHandle {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .expect("sqlite memory pool");
        EngineHandle::new_sqlite(pool)
    }

    #[tokio::test]
    async fn pool_variant_executes_and_fetches() {
        let engine = sqlite_engine().await;
        let exec = Executor::new(None, &engine);
        exec.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)", &[])
            .await
            .unwrap();
        let n = exec
            .execute(
                "INSERT INTO t (v) VALUES (?)",
                &[EngineBindValue::String("x".to_string())],
            )
            .await
            .unwrap();
        assert_eq!(n, 1);
        let res = exec
            .execute_result(
                "INSERT INTO t (v) VALUES (?)",
                &[EngineBindValue::String("y".to_string())],
            )
            .await
            .unwrap();
        assert_eq!(res.rows_affected, 1);
        assert_eq!(res.last_insert_id, Some(2));
        let rows = exec
            .fetch_all("SELECT v FROM t ORDER BY id", &[])
            .await
            .unwrap();
        assert_eq!(rows.len(), 2);
    }

    #[tokio::test]
    async fn tx_variant_routes_through_the_transaction_connection() {
        let engine = sqlite_engine().await;
        Executor::new(None, &engine)
            .execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)", &[])
            .await
            .unwrap();

        let conn = engine
            .begin_transaction_connection()
            .await
            .expect("begin transaction connection");
        let tx: TransactionConnection = Arc::new(ConnectionSlot::new(conn));
        let exec = Executor::new(Some(&tx), &engine);
        exec.execute(
            "INSERT INTO t (v) VALUES (?)",
            &[EngineBindValue::String("x".to_string())],
        )
        .await
        .unwrap();
        let rows = exec.fetch_all("SELECT v FROM t", &[]).await.unwrap();
        assert_eq!(rows.len(), 1, "tx must see its own uncommitted write");

        tx.lock().await.live().unwrap().rollback().await.unwrap();
        drop(tx);

        let rows = Executor::new(None, &engine)
            .fetch_all("SELECT v FROM t", &[])
            .await
            .unwrap();
        assert!(rows.is_empty(), "rolled-back insert must not be visible");
    }
}
