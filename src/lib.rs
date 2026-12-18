//! Ferro: High-Performance Rust-Backed Python ORM.
//!
//! This crate provides the core Rust engine for Ferro, handling
//! database connectivity, schema management, and high-speed object
//! hydration using PyO3 and SQLx.

mod backend;
mod codec;
mod codec_plan;
mod connection;
mod ddl_exec;
mod errors;
mod hydration;
mod introspect;
mod live_ir;
mod migrate;
mod migrations_ffi;
mod naming_ffi;
mod operations;
mod query;
mod run;
mod schema;
mod schema_bind;
mod session_settings;
mod sql_log;
mod state;

use pyo3::prelude::*;

/// Logs a debug message through Python's logging system.
///
/// This function imports the `ferro` logger and calls its `debug()` method.
/// All Ferro engine messages are logged at DEBUG level.
///
/// This can be called from async contexts by acquiring the GIL.
pub fn log_debug(message: String) {
    // Use with_gil to safely access Python from async contexts
    Python::attach(|py| {
        if let Err(_e) = (|| -> PyResult<()> {
            let logging = py.import("logging")?;
            let get_logger = logging.getattr("getLogger")?;
            let logger = get_logger.call1(("ferro",))?;
            let debug_method = logger.getattr("debug")?;
            debug_method.call1((message,))?;
            Ok(())
        })() {
            // If logging fails, silently continue (don't break the application)
            // In production, we might want to log this to stderr, but for now we'll be silent
        }
    });
}

/// Emits a Python `UserWarning` through the `warnings` module.
///
/// Used by auto-migrate for conditions that are not errors but that the user
/// must see (e.g. SQLite type drift it cannot reconcile). Safe to call from
/// async contexts; failures to warn are swallowed so a logging problem can
/// never break a migration.
pub fn emit_user_warning(message: &str) {
    let message = format!("ferro auto-migrate: {}", message);
    Python::attach(|py| {
        let _ = (|| -> PyResult<()> {
            let warnings = py.import("warnings")?;
            warnings.call_method1(
                "warn",
                (message, py.get_type::<pyo3::exceptions::PyUserWarning>()),
            )?;
            Ok(())
        })();
    });
}

/// Emits a Python `UserWarning` that the warning registry can never swallow.
///
/// `warnings.warn` records each (message, category, module, lineno) it has
/// already shown and stays quiet the second time. That is right for advisory
/// noise and wrong for a statement about the CURRENT connect: a declaration
/// ferro did not apply is still not applied on the fourth boot, and a process
/// that connects repeatedly would hear about it once and then be reassured by
/// silence. `warn_explicit` with `registry=None` skips the bookkeeping
/// entirely, so this warning fires every single time the condition holds.
///
/// Reserved for conditions where silence would be misread as safety.
pub fn emit_user_warning_always(message: &str) {
    let message = format!("ferro auto-migrate: {}", message);
    Python::attach(|py| {
        let _ = (|| -> PyResult<()> {
            let warnings = py.import("warnings")?;
            let kwargs = pyo3::types::PyDict::new(py);
            kwargs.set_item("registry", py.None())?;
            warnings.call_method(
                "warn_explicit",
                (
                    message,
                    py.get_type::<pyo3::exceptions::PyUserWarning>(),
                    "<ferro>",
                    0,
                ),
                Some(&kwargs),
            )?;
            Ok(())
        })();
    });
}

/// Returns the current version of the Ferro core (`CARGO_PKG_VERSION`).
#[pyfunction]
fn version() -> String {
    env!("CARGO_PKG_VERSION").to_string()
}

/// The longest run lock wait, in seconds, any `_core` entry point accepts:
/// one year. Exposed only so a test can pin it to
/// `ferro.settings.MAX_LOCK_TIMEOUT_S`.
#[pyfunction]
fn _max_lock_timeout_s() -> f64 {
    ddl_exec::RUN_LOCK_BOUND.seconds
}

/// The longest DDL lock timeout, in seconds, any `_core` entry point
/// accepts: 2147483647 ms, the longest `lock_timeout` Postgres accepts.
/// Exposed only so a test can pin it to
/// `ferro.settings.MAX_DDL_LOCK_TIMEOUT_S`.
#[pyfunction]
fn _max_ddl_lock_timeout_s() -> f64 {
    ddl_exec::DDL_LOCK_BOUND.seconds
}

/// Clears the global model registry, the SchemaIR modelset, and the recorded
/// modelset fingerprint — the whole installed registration, under one lock
/// scope (#244) so the fingerprint can never outlive the schema it names.
///
/// Primarily used for cleaning up state between tests.
///
/// # Errors
/// Returns a `PyErr` if any registration lock cannot be acquired.
#[pyfunction]
fn clear_registry() -> PyResult<()> {
    state::clear_registration()
}

/// The main Python module bridge for Ferro.
///
/// This module exposes the Rust-backed core functions to Python.
#[pymodule]
fn _core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    hydration::verify_pydantic_slot_abi(m.py())?;
    m.add_class::<state::RouteHandle>()?;
    m.add_function(wrap_pyfunction!(schema::register_model_schema, m)?)?;
    m.add_function(wrap_pyfunction!(connection::connect, m)?)?;
    m.add_function(wrap_pyfunction!(connection::_redact_url, m)?)?;
    m.add_function(wrap_pyfunction!(operations::fetch_filtered, m)?)?;
    m.add_function(wrap_pyfunction!(operations::count_filtered, m)?)?;
    m.add_function(wrap_pyfunction!(operations::render_fetch, m)?)?;
    m.add_function(wrap_pyfunction!(operations::render_count, m)?)?;
    m.add_function(wrap_pyfunction!(operations::render_update, m)?)?;
    m.add_function(wrap_pyfunction!(operations::render_delete, m)?)?;
    m.add_function(wrap_pyfunction!(operations::register_instance, m)?)?;
    m.add_function(wrap_pyfunction!(operations::evict_instance, m)?)?;
    m.add_function(wrap_pyfunction!(operations::unloaded_instance, m)?)?;
    m.add_function(wrap_pyfunction!(hydration::prune_stale_relations, m)?)?;
    m.add_function(wrap_pyfunction!(operations::identity_map_len, m)?)?;
    m.add_function(wrap_pyfunction!(operations::identity_map_stats, m)?)?;
    m.add_function(wrap_pyfunction!(operations::save_record, m)?)?;
    m.add_function(wrap_pyfunction!(operations::update_record, m)?)?;
    m.add_function(wrap_pyfunction!(operations::save_bulk_records, m)?)?;
    m.add_function(wrap_pyfunction!(operations::delete_record, m)?)?;
    m.add_function(wrap_pyfunction!(operations::delete_filtered, m)?)?;
    m.add_function(wrap_pyfunction!(operations::delete_reading_relations, m)?)?;
    m.add_function(wrap_pyfunction!(operations::update_filtered, m)?)?;
    m.add_function(wrap_pyfunction!(operations::add_m2m_links, m)?)?;
    m.add_function(wrap_pyfunction!(operations::remove_m2m_links, m)?)?;
    m.add_function(wrap_pyfunction!(operations::clear_m2m_links, m)?)?;
    m.add_function(wrap_pyfunction!(operations::begin_transaction, m)?)?;
    m.add_function(wrap_pyfunction!(operations::refuse_deferred_write_root, m)?)?;
    m.add_function(wrap_pyfunction!(operations::commit_transaction, m)?)?;
    m.add_function(wrap_pyfunction!(
        operations::transaction_connection_name,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(operations::rollback_transaction, m)?)?;
    m.add_function(wrap_pyfunction!(operations::open_session, m)?)?;
    m.add_function(wrap_pyfunction!(operations::close_session, m)?)?;
    m.add_function(wrap_pyfunction!(operations::set_session_config, m)?)?;
    m.add_function(wrap_pyfunction!(operations::session_settings_snapshot, m)?)?;
    m.add_function(wrap_pyfunction!(
        session_settings::delay_next_settings_redelivery_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        session_settings::delay_next_set_config_delivery_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        session_settings::delay_next_transaction_registration_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(operations::raw_execute, m)?)?;
    m.add_function(wrap_pyfunction!(operations::raw_fetch_all, m)?)?;
    m.add_function(wrap_pyfunction!(operations::raw_fetch_one, m)?)?;
    m.add_function(wrap_pyfunction!(
        operations::_catalog_query_count_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(connection::reset_engine, m)?)?;
    m.add_function(wrap_pyfunction!(connection::disconnect, m)?)?;
    m.add_function(wrap_pyfunction!(connection::set_default_connection, m)?)?;
    m.add_function(wrap_pyfunction!(connection::connection_backend, m)?)?;
    m.add_function(wrap_pyfunction!(connection::default_connection_name, m)?)?;
    m.add_function(wrap_pyfunction!(
        connection::report_server_version_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(clear_registry, m)?)?;
    m.add_function(wrap_pyfunction!(version, m)?)?;
    m.add_function(wrap_pyfunction!(_max_lock_timeout_s, m)?)?;
    m.add_function(wrap_pyfunction!(_max_ddl_lock_timeout_s, m)?)?;
    m.add_function(wrap_pyfunction!(schema::create_tables, m)?)?;
    m.add_function(wrap_pyfunction!(migrate::migrate, m)?)?;
    m.add_function(wrap_pyfunction!(migrate::_install_registration, m)?)?;
    m.add_function(wrap_pyfunction!(migrate::_bulk_install_count_for_test, m)?)?;
    m.add_function(wrap_pyfunction!(
        migrate::_rust_model_registry_count_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        migrate::_clear_schema_ir_modelset_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        schema::_render_create_table_sql_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        migrate::_render_migration_sql_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(migrate::_plan_from_ir, m)?)?;
    m.add_function(wrap_pyfunction!(migrate::_plan_revision, m)?)?;
    m.add_function(wrap_pyfunction!(migrate::_plan_drift, m)?)?;
    m.add_function(wrap_pyfunction!(migrate::_declared_index, m)?)?;
    m.add_function(wrap_pyfunction!(live_ir::_live_schema_ir, m)?)?;
    migrations_ffi::register(m)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_value_function_table, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_value_expr_type, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_value_expr_failing_step, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_value_expr_columns, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_value_column_family, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_value_family_annotations, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_value_family_fits, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_generated_storage_refusal, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_ddl_single_index_name, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_ddl_single_unique_name, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_ddl_composite_index_name, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_ddl_composite_unique_name, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_ddl_check_constraint_name, m)?)?;
    m.add_function(wrap_pyfunction!(
        naming_ffi::_ddl_table_check_constraint_name,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_ddl_fk_name, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_resolve_storage_type, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_render_check_body, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_render_table_check_body, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_plan_enum_type_provenance, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_tracking_table_names, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_ddl_row_policy_name, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_rls_command_matrix, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_rls_shorthand_cast, m)?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_normalize_row_policy_expr, m)?)?;
    m.add_function(wrap_pyfunction!(
        naming_ffi::_row_policy_command_from_catalog_code,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(naming_ffi::_is_ferro_row_policy_name, m)?)?;
    m.add_function(wrap_pyfunction!(
        introspect::_live_table_checks_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        introspect::_live_row_security_for_test,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        hydration::_verify_hydration_abi_for_test,
        m
    )?)?;

    Ok(())
}
