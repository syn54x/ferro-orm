//! SQLx-backed database engine: pools, connections, typed binds, and row fetch.
//!
//! [`EngineHandle`] is the per-connection runtime entry point. All SQL execution flows through
//! it so pool refresh, identity-map policy, and shadow-runtime hooks stay centralized.

use crate::session_settings::SettingsDelivery;
use ferro_ddl_lowering::Dialect;
use sqlx::ColumnIndex;
use sqlx::pool::PoolConnection;
use sqlx::postgres::{PgConnectOptions, PgPoolOptions};
use sqlx::sqlite::SqlitePoolOptions;
use sqlx::{
    Column, ConnectOptions, Connection, PgPool, Postgres, Row, Sqlite, SqlitePool, ValueRef,
};
use std::collections::{HashMap, HashSet};
use std::fmt;
use std::str::FromStr;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, RwLock};
use std::time::Instant;

/// Infer the SQL dialect / backend from a connection-URL scheme.
pub fn dialect_from_url(url: &str) -> Result<Dialect, UnsupportedDatabaseUrl> {
    if url.starts_with("sqlite:") {
        Ok(Dialect::Sqlite)
    } else if url.starts_with("postgres://") || url.starts_with("postgresql://") {
        Ok(Dialect::Postgres)
    } else {
        Err(UnsupportedDatabaseUrl::from_url(url))
    }
}

/// Everything needed to (re)build a connection pool. Owned by `EngineHandle`
/// so the engine can atomically replace its pool after schema-changing DDL
/// (see [`EngineHandle::refresh_pool`]).
#[derive(Clone, Debug)]
pub struct PoolSpec {
    /// Classified backend for pool construction.
    pub backend: Dialect,
    /// Connection URL passed to SQLx (`sqlite:…`, `postgres://…`).
    pub url: String,
    /// Postgres `SET search_path` applied to every new connection
    /// (the `ferro_search_path` URL parameter).
    pub search_path: Option<String>,
    /// Maximum pool size.
    pub max_connections: u32,
    /// Minimum idle connections kept warm.
    pub min_connections: u32,
    /// How this pool delivers session settings (`PoolConfig(settings_delivery=)`).
    /// Never inferred: a transaction pooler is invisible to its clients, so
    /// `connection` is only ever the operator's explicit promise that this
    /// pool talks to Postgres directly.
    pub settings_delivery: SettingsDelivery,
    /// How many settings-bearing sessions currently hold a pinned connection
    /// on this pool. Shared with the pool's `after_release` hook and with
    /// every [`crate::session_settings::PinnedConnection`], and rebuilt pools
    /// keep the same gauge.
    pub pins: Arc<AtomicUsize>,
}

impl PoolSpec {
    /// Build a fresh pool from this spec.
    async fn build(&self) -> Result<BackendPool, sqlx::Error> {
        match self.backend {
            Dialect::Sqlite => {
                let pool = SqlitePoolOptions::new()
                    .max_connections(self.max_connections)
                    .min_connections(self.min_connections)
                    .connect(&self.url)
                    .await?;
                Ok(BackendPool::Sqlite(Arc::new(pool)))
            }
            Dialect::Postgres => {
                let mut pool_options = PgPoolOptions::new()
                    .max_connections(self.max_connections)
                    .min_connections(self.min_connections);
                if let Some(search_path) = &self.search_path {
                    let set_search_path_sql =
                        Arc::new(format!("SET search_path TO {}", search_path));
                    pool_options = pool_options.after_connect(move |conn, _meta| {
                        let set_search_path_sql = set_search_path_sql.clone();
                        Box::pin(async move {
                            sqlx::query(set_search_path_sql.as_str())
                                .execute(conn)
                                .await?;
                            Ok(())
                        })
                    });
                }
                if self.settings_delivery == SettingsDelivery::Connection {
                    pool_options = pool_options.after_release(release_guard(self.pins.clone()));
                }
                // The pool retries a refused connection for its whole acquire
                // timeout (30 s) and then reports a pool timeout; one direct
                // connection fails at once with the refusal itself.
                PgConnectOptions::from_str(&self.url)?
                    .connect()
                    .await?
                    .close()
                    .await?;
                let pool = pool_options.connect(&self.url).await?;
                Ok(BackendPool::Postgres(Arc::new(pool)))
            }
        }
    }

    /// In-memory SQLite databases live inside their connections: replacing the
    /// pool would discard the database itself, so refresh must clear statement
    /// caches in place instead of rebuilding.
    fn is_ephemeral_sqlite(&self) -> bool {
        if self.backend != Dialect::Sqlite {
            return false;
        }
        let url = self.url.to_ascii_lowercase();
        url.contains(":memory:") || url.contains("mode=memory")
    }
}

/// The `after_release` safety net for a `connection`-delivery pool: a
/// connection still carrying a session's settings never goes back into
/// rotation.
///
/// Ferro's primary guarantee is upstream of this hook. A pinned connection
/// lives in a slot whose owner discards it — detaching it from the pool
/// synchronously — on every path other than a clean, reset-first release
/// (`session_settings::PinnedConnection`). So a dirty connection reaching this
/// hook means something bypassed that owner, and the right answer is not to
/// reason about how: it is to refuse it.
///
/// **What it costs, plainly.** The hook runs on every connection this pool
/// releases. With no pin outstanding — every moment on a
/// `transaction`-delivery pool, and every moment a `connection`-delivery pool
/// is serving only settings-less work — it reads one atomic and returns,
/// adding nothing. But while *any* session on this pool holds a pin, every
/// connection release pool-wide pays one `SELECT current_setting(...)`,
/// including releases by settings-less sessions and by sessionless
/// operations. That cost is stated where the mode is documented
/// (`ferro.PoolConfig`) rather than buried here.
///
/// Returning `Ok(false)` tells sqlx to close the connection instead of pooling
/// it. The replacement it opens runs `after_connect` again, so pool-level
/// state such as `search_path` comes back with it.
type ReleaseFuture<'a> =
    std::pin::Pin<Box<dyn std::future::Future<Output = Result<bool, sqlx::Error>> + Send + 'a>>;

fn release_guard(
    pins: Arc<AtomicUsize>,
) -> impl for<'a> Fn(&'a mut sqlx::PgConnection, sqlx::pool::PoolConnectionMetadata) -> ReleaseFuture<'a>
+ Send
+ Sync
+ 'static {
    move |conn, _meta| {
        let pins = pins.clone();
        Box::pin(async move {
            if pins.load(Ordering::SeqCst) == 0 {
                return Ok(true);
            }
            let marker: String =
                sqlx::query_scalar("SELECT coalesce(current_setting($1, true), '')")
                    .bind(crate::session_settings::PIN_MARKER_KEY)
                    .fetch_one(conn)
                    .await?;
            Ok(!crate::session_settings::pinned_marker_is_dirty(&marker))
        })
    }
}

/// One table's Postgres catalog snapshot: everything the bind layer needs to
/// emit OID-correct parameters against columns whose SQL type differs from
/// the bound value's wire type.
///
/// Bind casting must follow **DB truth**, not the model's declared storage —
/// Postgres has no assignment-context coercion for typed (TEXT-OID)
/// parameters, so a column that is a native enum / `uuid` / temporal in the
/// database needs an explicit cast even when the model declares plain `str`
/// (and conversely, a TEXT column must NOT be cast to a type that doesn't
/// exist). See `docs/plans/2026-07-02-004-ff-c-c2-catalog-cache-design.md`.
#[derive(Debug, Default)]
pub struct TableCatalog {
    /// Native enum (`typtype = 'e'`) UDT name by column.
    pub enum_udt: HashMap<String, String>,
    /// Columns whose SQL type is `uuid`.
    pub uuid_columns: HashSet<String>,
    /// `CAST` target (`timestamp`, `timestamptz`, `date`) by temporal column.
    pub ts_cast: HashMap<String, String>,
    /// Live storage class by column, for the text and binary columns only
    /// (a column absent here is [`StorageClass::Other`]).
    pub storage_class: HashMap<String, StorageClass>,
    /// Live type name (`varchar`, `bytea`, ...) of each column in
    /// `storage_class`, for the refusal message.
    pub storage_type: HashMap<String, String>,
}

/// Whether a live Postgres column holds text or bytes. Moving bytes across
/// that boundary succeeds through the server's I/O coercion and corrupts the
/// value (`\xff006b` for `b"\xff\x00k"`), so an operation refuses it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StorageClass {
    /// A string-category type (`varchar`, `text`, `bpchar`, `citext`, ...).
    Text,
    /// `bytea`.
    Binary,
    /// Everything else.
    Other,
}

/// `SHOW server_version_num` on `pool`, over the simple protocol so it never
/// enters a statement cache.
async fn read_server_version_num(pool: &PgPool) -> Result<u32, sqlx::Error> {
    let row = sqlx::raw_sql("SHOW server_version_num")
        .fetch_one(pool)
        .await?;
    let shown: String = row.try_get(0)?;
    shown.trim().parse().map_err(|_| {
        sqlx::Error::Protocol(format!(
            "the server reported server_version_num {shown:?}, which is not a number"
        ))
    })
}

/// Persistent runtime engine state for the currently connected backend.
///
/// The pool lives behind a shared `RwLock` so [`EngineHandle::refresh_pool`]
/// can atomically swap in a fresh pool after schema-changing DDL; clones of a
/// handle observe the swap because they share the same slot.
#[derive(Clone, Debug)]
pub struct EngineHandle {
    backend: Dialect,
    pool: Arc<RwLock<BackendPool>>,
    /// How to rebuild the pool. `None` for handles wrapped around an
    /// externally built pool (test-only constructors), which cannot refresh.
    spec: Option<PoolSpec>,
    /// When false, Ferro skips the identity map for this connection (no lookup/register on load).
    identity_map_enabled: bool,
    /// Lifetime count of catalog-introspection queries this engine has issued.
    /// Shared across clones (like `pool`) so the statement-count exit gate for
    /// FF-C C2 can be asserted from tests via `_catalog_query_count_for_test`.
    catalog_queries: Arc<AtomicU64>,
    /// Per-table [`TableCatalog`] snapshots, populated lazily on a table's
    /// first operation and valid for one schema epoch: [`Self::refresh_pool`]
    /// — the engine's only epoch boundary — clears the map. Shared across
    /// clones (like `pool`).
    catalog_cache: Arc<RwLock<HashMap<String, Arc<TableCatalog>>>>,
    /// How this pool delivers session settings; see [`PoolSpec`].
    settings_delivery: SettingsDelivery,
    /// Settings-bearing sessions currently holding a pinned connection here.
    pins: Arc<AtomicUsize>,
    /// The URL this engine was opened with, its secrets masked by `***`:
    /// what `ferro migrate status` reports it works on. Empty for a handle
    /// wrapped around an externally built pool.
    shown_url: Arc<str>,
    /// The Postgres server's `server_version_num`, read once at connect.
    /// `None` on SQLite and for a handle wrapped around an externally built pool.
    server_version_num: Option<u32>,
}

#[derive(Clone, Debug)]
enum BackendPool {
    Sqlite(Arc<SqlitePool>),
    Postgres(Arc<PgPool>),
}

impl BackendPool {
    async fn close(&self) {
        match self {
            BackendPool::Sqlite(pool) => pool.close().await,
            BackendPool::Postgres(pool) => pool.close().await,
        }
    }
}

/// A checked-out pool connection participating in a transaction or session.
///
/// Wrapped by [`crate::state::TransactionHandle`] and guarded by an async `Mutex`.
#[allow(dead_code)]
pub enum EngineConnection {
    /// SQLite pool connection.
    Sqlite(PoolConnection<Sqlite>),
    /// Postgres pool connection.
    Postgres(PoolConnection<Postgres>),
}

/// A connection the pool has given up on, on its way to being closed.
///
/// [`EngineConnection::detach`] produces one *synchronously*, which is the
/// whole point: severing the pool's claim must not need an `await`, so a code
/// path that cannot await — a `Drop` running after a cancelled operation — can
/// still guarantee the connection is never handed to another caller. The
/// close handshake ([`Self::close`]) is the part that needs a runtime; skipping
/// it costs a polite goodbye, never a leaked connection, because the pool has
/// already opened a replacement and dropping this value shuts the socket.
pub enum DetachedConnection {
    /// Detached SQLite connection.
    Sqlite(sqlx::SqliteConnection),
    /// Detached Postgres connection.
    Postgres(sqlx::PgConnection),
}

impl DetachedConnection {
    /// Say goodbye to the server properly.
    ///
    /// # Errors
    /// The `sqlx::Error` from the close handshake. Callers are already on an
    /// error or cancellation path — the connection is gone either way.
    pub async fn close(self) -> Result<(), sqlx::Error> {
        match self {
            DetachedConnection::Sqlite(conn) => conn.close().await,
            DetachedConnection::Postgres(conn) => conn.close().await,
        }
    }
}

/// Type tag carried by `EngineBindValue::Null` so the bind layer can emit a
/// type-correct `NULL` parameter on backends that perform strict OID
/// validation (notably PostgreSQL).
///
/// Schema-driven emission paths (INSERT/UPDATE values, query-filter
/// predicates, M2M target IDs) infer the kind from column metadata and emit
/// the matching variant. The raw-SQL bind path has no schema context and
/// emits `Untyped` — see `docs/solutions/patterns/typed-null-binds.md`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum NullKind {
    Bool,
    I64,
    F64,
    String,
    Bytes,
    Uuid,
    /// Used by the raw-SQL bind path and as the documented fallback for any
    /// SeaQuery `Value` variant not yet mapped in `engine_bind_values_from_sea`.
    Untyped,
}

/// One bind parameter with optional SQL type tag for `NULL`.
#[derive(Clone, Debug, PartialEq)]
pub enum EngineBindValue {
    /// Boolean bind.
    Bool(bool),
    /// 64-bit integer bind.
    I64(i64),
    /// Floating-point bind.
    F64(f64),
    /// Text bind.
    String(String),
    /// Binary bind.
    Bytes(Vec<u8>),
    /// Typed UUID bind. Required so non-null UUIDs reach Postgres with the
    /// correct OID instead of being coerced to `text` (which fails since PG
    /// has no implicit `text -> uuid` cast). See `engine_bind_values_from_sea`.
    Uuid(sqlx::types::Uuid),
    /// A `NULL` bind tagged with its intended SQL type. See [`NullKind`].
    Null(NullKind),
}

/// One fetched row as ordered `(column_name, value)` pairs.
#[derive(Clone, Debug, PartialEq)]
pub struct EngineRow {
    /// Column values in result-set order.
    pub values: Vec<(String, EngineValue)>,
}

/// Result metadata from `INSERT`/`UPDATE`/`DELETE` execution.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct EngineExecuteResult {
    /// Rows reported by the driver.
    pub rows_affected: u64,
    /// SQLite `last_insert_rowid()` when available.
    pub last_insert_id: Option<i64>,
}

/// Scalar value on the engine wire before schema-aware decoding.
///
/// SQLite produces only the first five variants (its wire really is
/// int/real/text/blob/bool). Postgres decodes rich types natively (FF-C C3):
/// the typed variants come straight from the binary wire format, so they are
/// independent of any session rendering settings (notably `TimeZone`).
#[derive(Clone, Debug, PartialEq)]
pub enum EngineValue {
    /// Boolean column.
    Bool(bool),
    /// Integer column.
    I64(i64),
    /// Floating-point column.
    F64(f64),
    /// Text or text-cast column.
    String(String),
    /// Binary column.
    Bytes(Vec<u8>),
    /// Native `uuid` column (Postgres).
    Uuid(sqlx::types::Uuid),
    /// Native `timestamptz`: an absolute instant, session-`TimeZone`-independent.
    TimestampTz(sqlx::types::chrono::DateTime<sqlx::types::chrono::Utc>),
    /// Native `timestamp` (naive, no zone).
    Timestamp(sqlx::types::chrono::NaiveDateTime),
    /// Native `date`.
    Date(sqlx::types::chrono::NaiveDate),
    /// Native `time`.
    Time(sqlx::types::chrono::NaiveTime),
    /// Native `numeric`, transported as its plain-decimal string. PG `numeric`
    /// is arbitrary-precision, so the string (via `BigDecimal`) is the only
    /// lossless transport; scale/trailing zeros are preserved.
    Decimal(String),
    /// Native `json` / `jsonb`: the document's text as Postgres sent it, the
    /// text `<column>::text` returns. Kept as text so no number is rounded
    /// before the one parse that reads it.
    Json(String),
    /// SQL `NULL`.
    Null,
}

impl EngineValue {
    /// Coerce to `i64` when the wire value is numeric or a parseable decimal string.
    ///
    /// # Returns
    /// `Some(i64)` for `I64` variants and parseable `String` values; otherwise `None`.
    pub fn as_i64(&self) -> Option<i64> {
        match self {
            Self::I64(value) => Some(*value),
            Self::String(value) => value.parse().ok(),
            _ => None,
        }
    }
}

impl EngineHandle {
    /// Connect a new engine from a [`PoolSpec`]. This is the canonical
    /// constructor: handles built this way know how to rebuild their pool and
    /// therefore support [`EngineHandle::refresh_pool`].
    pub async fn connect(spec: PoolSpec) -> Result<Self, sqlx::Error> {
        let backend = spec.backend;
        let settings_delivery = spec.settings_delivery;
        let pins = spec.pins.clone();
        let shown_url = Arc::from(crate::connection::redact_connection_url(&spec.url));
        let pool = spec.build().await?;
        let server_version_num = match &pool {
            BackendPool::Sqlite(_) => None,
            BackendPool::Postgres(pool) => Some(read_server_version_num(pool).await?),
        };
        Ok(Self {
            backend,
            pool: Arc::new(RwLock::new(pool)),
            spec: Some(spec),
            identity_map_enabled: true,
            catalog_queries: Arc::new(AtomicU64::new(0)),
            catalog_cache: Arc::new(RwLock::new(HashMap::new())),
            settings_delivery,
            pins,
            shown_url,
            server_version_num,
        })
    }

    /// Wrap an externally built SQLite pool. The handle cannot rebuild the
    /// pool, so `refresh_pool` fails loudly. Test-only: production code must
    /// construct engines via [`EngineHandle::connect`].
    #[cfg(test)]
    pub fn new_sqlite(pool: SqlitePool) -> Self {
        Self {
            backend: Dialect::Sqlite,
            pool: Arc::new(RwLock::new(BackendPool::Sqlite(Arc::new(pool)))),
            spec: None,
            identity_map_enabled: true,
            catalog_queries: Arc::new(AtomicU64::new(0)),
            catalog_cache: Arc::new(RwLock::new(HashMap::new())),
            settings_delivery: SettingsDelivery::Transaction,
            pins: Arc::new(AtomicUsize::new(0)),
            shown_url: Arc::from(""),
            server_version_num: None,
        }
    }

    /// Wrap an externally built Postgres pool. The handle cannot rebuild the
    /// pool, so `refresh_pool` fails loudly. Test-only: production code must
    /// construct engines via [`EngineHandle::connect`].
    #[cfg(test)]
    pub fn new_postgres(pool: PgPool) -> Self {
        Self {
            backend: Dialect::Postgres,
            pool: Arc::new(RwLock::new(BackendPool::Postgres(Arc::new(pool)))),
            spec: None,
            identity_map_enabled: true,
            catalog_queries: Arc::new(AtomicU64::new(0)),
            catalog_cache: Arc::new(RwLock::new(HashMap::new())),
            settings_delivery: SettingsDelivery::Transaction,
            pins: Arc::new(AtomicUsize::new(0)),
            shown_url: Arc::from(""),
            server_version_num: None,
        }
    }

    /// Snapshot the current pool. Cheap: `sqlx::Pool` is a reference-counted
    /// handle. Poisoning is recovered rather than propagated — the pool value
    /// itself is always valid (writers only ever replace it wholesale) and
    /// panicking here would cross the FFI boundary (AGENTS.md § I-3).
    fn pool_snapshot(&self) -> BackendPool {
        match self.pool.read() {
            Ok(guard) => guard.clone(),
            Err(poisoned) => poisoned.into_inner().clone(),
        }
    }

    /// Atomically swap in a freshly built pool and gracefully close the old
    /// one. After this returns, no future query can be served by a connection
    /// whose statement cache predates the swap — the engine-level guarantee
    /// that makes DDL on a live engine safe (sqlx's SQLite worker panics and
    /// silently returns zero rows on stale cached statements; Postgres raises
    /// "cached plan must not change result type").
    ///
    /// In-memory SQLite databases live inside their connections, so the pool
    /// cannot be replaced without losing the database. For those, every
    /// connection is acquired (waiting for outstanding work to drain) and its
    /// statement cache cleared in place — the same guarantee, data intact.
    pub async fn refresh_pool(&self) -> Result<(), sqlx::Error> {
        let Some(spec) = &self.spec else {
            return Err(sqlx::Error::Configuration(
                "this EngineHandle wraps an externally built pool and cannot rebuild it; \
                 construct it via EngineHandle::connect to enable refresh_pool"
                    .into(),
            ));
        };

        if spec.is_ephemeral_sqlite() {
            self.clear_all_statement_caches(spec).await?;
            self.clear_catalog_cache();
            return Ok(());
        }

        let new_pool = spec.build().await?;
        let old_pool = {
            let mut guard = match self.pool.write() {
                Ok(guard) => guard,
                Err(poisoned) => poisoned.into_inner(),
            };
            std::mem::replace(&mut *guard, new_pool)
        };
        // After the swap, so a concurrent operation cannot re-populate the
        // cache from the old pool between clear and swap.
        self.clear_catalog_cache();
        self.warn_if_pins_block_refresh();
        old_pool.close().await;
        Ok(())
    }

    /// Warn before a pool refresh waits on connections a pinned session owns.
    ///
    /// Closing the old pool waits for every connection to come back, and a
    /// session under `connection` settings delivery holds one until it closes
    /// — which may be for the length of a request, or longer. So a schema
    /// change in one task can sit behind a tenant-scoped session in another,
    /// with nothing on screen to say why. This says why.
    ///
    /// A warning rather than an error: waiting is correct (a refreshed pool
    /// must not leave stale connections behind), and the operator, not Ferro,
    /// decides whether to run migrations against a live tenant workload.
    fn warn_if_pins_block_refresh(&self) {
        let pinned = self.pins.load(Ordering::SeqCst);
        if pinned == 0 {
            return;
        }
        crate::emit_user_warning_always(&format!(
            "refreshing the connection pool while {pinned} settings-bearing session(s) \
             hold a pinned connection (settings_delivery=\"connection\"). Closing the \
             old pool waits for those connections, and they are not released until \
             those sessions close — so this will block until they do. Run schema \
             changes before opening tenant-scoped sessions, or on a connection \
             configured for the default `transaction` delivery."
        ));
    }

    /// Acquire every pool connection and clear its statement cache. Holding
    /// all connections simultaneously guarantees none escapes the sweep;
    /// acquisition waits for checked-out connections to be returned, so
    /// outstanding work drains before the caches are cleared.
    async fn clear_all_statement_caches(&self, spec: &PoolSpec) -> Result<(), sqlx::Error> {
        match &self.pool_snapshot() {
            BackendPool::Sqlite(pool) => {
                let mut held = Vec::with_capacity(spec.max_connections as usize);
                for _ in 0..spec.max_connections {
                    held.push(pool.acquire().await?);
                }
                for conn in &mut held {
                    conn.clear_cached_statements().await?;
                }
            }
            BackendPool::Postgres(pool) => {
                let mut held = Vec::with_capacity(spec.max_connections as usize);
                for _ in 0..spec.max_connections {
                    held.push(pool.acquire().await?);
                }
                for conn in &mut held {
                    conn.clear_cached_statements().await?;
                }
            }
        }
        Ok(())
    }

    /// Returns whether this connection uses the identity map (singleton instances per PK).
    #[must_use]
    pub fn is_identity_map_enabled(&self) -> bool {
        self.identity_map_enabled
    }

    /// Sets identity-map behavior for this handle (used by `connect(identity_map=...)`).
    #[must_use]
    pub fn with_identity_map_enabled(mut self, enabled: bool) -> Self {
        self.identity_map_enabled = enabled;
        self
    }

    /// Names the URL this engine was opened with, as `connect(url)` was
    /// given it (a `ferro_search_path` included), its secrets masked.
    #[must_use]
    pub fn with_shown_url(mut self, url: &str) -> Self {
        self.shown_url = Arc::from(crate::connection::redact_connection_url(url));
        self
    }

    pub fn backend(&self) -> Dialect {
        self.backend
    }

    /// The URL this engine was opened with, its secrets masked by `***`.
    #[must_use]
    pub fn shown_url(&self) -> &str {
        &self.shown_url
    }

    /// The Postgres server's `server_version_num` (`170004` for 17.4), read
    /// once when the engine connected; `None` on SQLite.
    #[must_use]
    pub fn server_version_num(&self) -> Option<u32> {
        self.server_version_num
    }

    /// How this connection's pool delivers session settings.
    #[must_use]
    pub fn settings_delivery(&self) -> SettingsDelivery {
        self.settings_delivery
    }

    /// The pool's outstanding-pin gauge, shared with its `after_release` hook.
    #[must_use]
    pub fn pin_gauge(&self) -> Arc<AtomicUsize> {
        self.pins.clone()
    }

    /// Check out a pool connection for a session to pin (`connection`
    /// settings delivery).
    ///
    /// Deliberately not a transaction: the session applies its settings at
    /// database-session scope on this connection and then runs its statements
    /// bare. The connection is the session's until it closes, so this call is
    /// also where a settings-bearing session waits when every pool connection
    /// is already pinned — the mode's concurrency cap, surfacing as an
    /// ordinary pool checkout.
    ///
    /// # Errors
    /// The `sqlx::Error` from the checkout.
    pub async fn acquire_pinned_connection(&self) -> Result<EngineConnection, sqlx::Error> {
        self.acquire_nontx_connection().await
    }

    /// Maximum bind parameters one statement may carry on this backend.
    ///
    /// SQLite: `SQLITE_MAX_VARIABLE_NUMBER`, 32,766 by default since 3.32.
    /// Postgres: the wire protocol's `Bind` message carries an `int16`
    /// parameter count, so 65,535 is a hard protocol ceiling.
    #[must_use]
    pub fn max_bind_params(&self) -> usize {
        match self.backend {
            Dialect::Sqlite => 32_766,
            Dialect::Postgres => 65_535,
        }
    }

    /// Record one catalog-introspection round-trip (called at the single
    /// choke point that executes catalog SQL).
    pub fn record_catalog_query(&self) {
        self.catalog_queries.fetch_add(1, Ordering::Relaxed);
    }

    /// Lifetime catalog-introspection query count for this engine.
    #[must_use]
    pub fn catalog_query_count(&self) -> u64 {
        self.catalog_queries.load(Ordering::Relaxed)
    }

    /// Cached [`TableCatalog`] snapshot for `table_name`, if this schema epoch
    /// has one. Poisoning is recovered like [`Self::pool_snapshot`].
    #[must_use]
    pub fn cached_table_catalog(&self, table_name: &str) -> Option<Arc<TableCatalog>> {
        let guard = match self.catalog_cache.read() {
            Ok(guard) => guard,
            Err(poisoned) => poisoned.into_inner(),
        };
        guard.get(table_name).cloned()
    }

    /// Store a freshly introspected snapshot for `table_name`. Concurrent
    /// first operations may race here; both snapshots come from the same
    /// epoch, so last-write-wins is harmless.
    pub fn store_table_catalog(&self, table_name: &str, catalog: Arc<TableCatalog>) {
        let mut guard = match self.catalog_cache.write() {
            Ok(guard) => guard,
            Err(poisoned) => poisoned.into_inner(),
        };
        guard.insert(table_name.to_string(), catalog);
    }

    /// Drop every cached [`TableCatalog`] snapshot. Called from
    /// [`Self::refresh_pool`] so catalog state and prepared-statement caches
    /// share one epoch boundary.
    fn clear_catalog_cache(&self) {
        let mut guard = match self.catalog_cache.write() {
            Ok(guard) => guard,
            Err(poisoned) => poisoned.into_inner(),
        };
        guard.clear();
    }

    #[allow(dead_code)]
    pub fn sqlite_pool(&self) -> Option<Arc<SqlitePool>> {
        match &self.pool_snapshot() {
            BackendPool::Sqlite(pool) => Some(pool.clone()),
            BackendPool::Postgres(_) => None,
        }
    }

    #[allow(dead_code)]
    pub fn postgres_pool(&self) -> Option<Arc<PgPool>> {
        match &self.pool_snapshot() {
            BackendPool::Postgres(pool) => Some(pool.clone()),
            BackendPool::Sqlite(_) => None,
        }
    }

    /// Acquire a pool connection for one statement with no caller-managed
    /// transaction — the single seam every non-transactional `execute_*` /
    /// `fetch_*` method below funnels through.
    ///
    /// Acquiring explicitly here (instead of handing sqlx `&Pool` to
    /// `.execute()`/`.fetch_all()` as the executor, which acquires and
    /// releases a connection internally) is behaviorally identical for one
    /// statement, and it is what proved every non-transactional statement
    /// funnels through one place.
    ///
    /// The per-operation settings wrap (#410) ended up one level above this,
    /// in `session_settings::OperationScope`, and this method is deliberately
    /// unchanged by it: the wrap must cover a whole ORM operation, and a
    /// statement-level seam cannot see where one operation ends and the next
    /// begins. So an operation that needs a wrap never reaches here — it runs
    /// on the transaction connection its scope opened — and everything that
    /// does reach here is genuinely unwrapped work.
    async fn acquire_nontx_connection(&self) -> Result<EngineConnection, sqlx::Error> {
        match &self.pool_snapshot() {
            BackendPool::Sqlite(pool) => Ok(EngineConnection::Sqlite(pool.acquire().await?)),
            BackendPool::Postgres(pool) => Ok(EngineConnection::Postgres(pool.acquire().await?)),
        }
    }

    /// Execute `sql` on a pooled connection through the prepared path. The
    /// unit tests seed and inspect databases with it; runtime code uses the
    /// unprepared or bound executors below.
    #[cfg(test)]
    pub async fn execute_sql(&self, sql: &str) -> Result<u64, sqlx::Error> {
        self.acquire_nontx_connection()
            .await?
            .execute_sql(sql)
            .await
    }

    /// Execute without entering any connection's prepared-statement cache.
    /// Migration DDL and schema introspection must use this: caching a
    /// statement against a schema that the very same migration is about to
    /// change would poison the connection it ran on.
    pub async fn execute_sql_unprepared(&self, sql: &str) -> Result<u64, sqlx::Error> {
        self.acquire_nontx_connection()
            .await?
            .execute_sql_unprepared(sql)
            .await
    }

    /// Fetch without entering any connection's prepared-statement cache.
    /// See [`EngineHandle::execute_sql_unprepared`].
    pub async fn fetch_all_sql_unprepared(&self, sql: &str) -> Result<Vec<EngineRow>, sqlx::Error> {
        self.fetch_all_sql_unprepared_with_binds(sql, &[]).await
    }

    /// Bind-supporting variant of [`EngineHandle::fetch_all_sql_unprepared`].
    pub async fn fetch_all_sql_unprepared_with_binds(
        &self,
        sql: &str,
        values: &[EngineBindValue],
    ) -> Result<Vec<EngineRow>, sqlx::Error> {
        self.acquire_nontx_connection()
            .await?
            .fetch_all_sql_unprepared_with_binds(sql, values)
            .await
    }

    pub async fn execute_sql_with_binds(
        &self,
        sql: &str,
        values: &[EngineBindValue],
    ) -> Result<u64, sqlx::Error> {
        Ok(self
            .execute_sql_with_binds_result(sql, values)
            .await?
            .rows_affected)
    }

    pub async fn execute_sql_with_binds_result(
        &self,
        sql: &str,
        values: &[EngineBindValue],
    ) -> Result<EngineExecuteResult, sqlx::Error> {
        self.acquire_nontx_connection()
            .await?
            .execute_sql_with_binds_result(sql, values)
            .await
    }

    pub async fn fetch_all_sql_with_binds(
        &self,
        sql: &str,
        values: &[EngineBindValue],
    ) -> Result<Vec<EngineRow>, sqlx::Error> {
        self.acquire_nontx_connection()
            .await?
            .fetch_all_sql_with_binds(sql, values)
            .await
    }

    pub async fn begin_transaction_connection(&self) -> Result<EngineConnection, sqlx::Error> {
        self.begin_transaction_connection_with(false).await
    }

    /// Begin a transaction on a fresh pool connection. With `immediate`, a
    /// SQLite transaction opens with `BEGIN IMMEDIATE`: it holds the
    /// database's write lock from its first statement, so a read-then-write
    /// transaction never meets `SQLITE_BUSY` upgrading its lock (another
    /// writer waits on `busy_timeout` at the `BEGIN` instead). Postgres has
    /// no such mode and needs none (row locks are taken per statement), so
    /// `immediate` changes nothing there: it is a plain `BEGIN`.
    pub async fn begin_transaction_connection_with(
        &self,
        immediate: bool,
    ) -> Result<EngineConnection, sqlx::Error> {
        match &self.pool_snapshot() {
            BackendPool::Sqlite(pool) => {
                let mut conn = pool.acquire().await?;
                let begin = if immediate {
                    "BEGIN IMMEDIATE"
                } else {
                    "BEGIN"
                };
                let started = Instant::now();
                let result = sqlx::query(begin)
                    .execute(&mut *conn)
                    .await
                    .map(|done| done.rows_affected());
                observe_rows(begin, Dialect::Sqlite, started, &result);
                result?;
                Ok(EngineConnection::Sqlite(conn))
            }
            BackendPool::Postgres(pool) => {
                let mut conn = pool.acquire().await?;
                let started = Instant::now();
                let result = sqlx::query("BEGIN")
                    .execute(&mut *conn)
                    .await
                    .map(|done| done.rows_affected());
                observe_rows("BEGIN", Dialect::Postgres, started, &result);
                result?;
                Ok(EngineConnection::Postgres(conn))
            }
        }
    }
}

#[allow(dead_code)]
impl EngineConnection {
    /// This connection's dialect — which pool variant it was checked out
    /// from, not a query against the server. Used by callers that must
    /// refuse to send dialect-specific SQL (e.g. Postgres `set_config`) down
    /// a connection they did not resolve the dialect for themselves.
    pub fn dialect(&self) -> Dialect {
        match self {
            EngineConnection::Sqlite(_) => Dialect::Sqlite,
            EngineConnection::Postgres(_) => Dialect::Postgres,
        }
    }

    pub async fn execute_sql(&mut self, sql: &str) -> Result<u64, sqlx::Error> {
        self.execute_sql_with_binds(sql, &[]).await
    }

    /// Execute without entering the connection's prepared-statement cache —
    /// the transactional counterpart of [`EngineHandle::execute_sql_unprepared`].
    /// Migration DDL must use this: caching a statement against a schema the
    /// same migration is about to change would poison the connection.
    pub async fn execute_sql_unprepared(&mut self, sql: &str) -> Result<u64, sqlx::Error> {
        let dialect = self.dialect();
        let started = Instant::now();
        let result = match self {
            EngineConnection::Sqlite(conn) => sqlx::query(sql)
                .persistent(false)
                .execute(&mut **conn)
                .await
                .map(|done| done.rows_affected()),
            EngineConnection::Postgres(conn) => sqlx::query(sql)
                .persistent(false)
                .execute(&mut **conn)
                .await
                .map(|done| done.rows_affected()),
        };
        observe_rows(sql, dialect, started, &result);
        result
    }

    /// Fetch without entering the connection's prepared-statement cache — the
    /// transactional counterpart of
    /// [`EngineHandle::fetch_all_sql_unprepared_with_binds`].
    pub async fn fetch_all_sql_unprepared_with_binds(
        &mut self,
        sql: &str,
        values: &[EngineBindValue],
    ) -> Result<Vec<EngineRow>, sqlx::Error> {
        let dialect = self.dialect();
        let started = Instant::now();
        let result = match self {
            EngineConnection::Sqlite(conn) => {
                let mut query = sqlx::query(sql).persistent(false);
                for value in values {
                    query = bind_engine_value(query, value);
                }
                query
                    .fetch_all(&mut **conn)
                    .await
                    .map(|rows| rows.iter().map(materialize_engine_row).collect())
            }
            EngineConnection::Postgres(conn) => fetch_all_pg_unprepared(conn, sql, values).await,
        };
        observe_fetch(sql, values, dialect, started, &result);
        result
    }

    pub async fn execute_sql_with_binds(
        &mut self,
        sql: &str,
        values: &[EngineBindValue],
    ) -> Result<u64, sqlx::Error> {
        Ok(self
            .execute_sql_with_binds_result(sql, values)
            .await?
            .rows_affected)
    }

    pub async fn execute_sql_with_binds_result(
        &mut self,
        sql: &str,
        values: &[EngineBindValue],
    ) -> Result<EngineExecuteResult, sqlx::Error> {
        let dialect = self.dialect();
        let started = Instant::now();
        let result = match self {
            EngineConnection::Sqlite(conn) => {
                let mut query = sqlx::query(sql);
                for value in values {
                    query = bind_engine_value(query, value);
                }
                query
                    .execute(&mut **conn)
                    .await
                    .map(|done| EngineExecuteResult {
                        rows_affected: done.rows_affected(),
                        last_insert_id: Some(done.last_insert_rowid()),
                    })
            }
            EngineConnection::Postgres(conn) => {
                let mut query = sqlx::query(sql);
                for value in values {
                    query = bind_engine_value(query, value);
                }
                query
                    .execute(&mut **conn)
                    .await
                    .map(|done| EngineExecuteResult {
                        rows_affected: done.rows_affected(),
                        last_insert_id: None,
                    })
            }
        };
        crate::sql_log::observe(
            sql,
            values,
            dialect,
            started,
            result.as_ref().map(|done| Some(done.rows_affected)),
        );
        result
    }

    pub async fn fetch_all_sql_with_binds(
        &mut self,
        sql: &str,
        values: &[EngineBindValue],
    ) -> Result<Vec<EngineRow>, sqlx::Error> {
        let dialect = self.dialect();
        let started = Instant::now();
        let result = match self {
            EngineConnection::Sqlite(conn) => {
                let mut query = sqlx::query(sql);
                for value in values {
                    query = bind_engine_value(query, value);
                }
                query
                    .fetch_all(&mut **conn)
                    .await
                    .map(|rows| rows.iter().map(materialize_engine_row).collect())
            }
            EngineConnection::Postgres(conn) => {
                let mut query = sqlx::query(sql);
                for value in values {
                    query = bind_engine_value(query, value);
                }
                query
                    .fetch_all(&mut **conn)
                    .await
                    .and_then(|rows| rows.iter().map(materialize_pg_row).collect())
            }
        };
        observe_fetch(sql, values, dialect, started, &result);
        result
    }

    pub async fn commit(&mut self) -> Result<(), sqlx::Error> {
        self.execute_sql("COMMIT").await?;
        Ok(())
    }

    pub async fn rollback(&mut self) -> Result<(), sqlx::Error> {
        self.execute_sql("ROLLBACK").await?;
        Ok(())
    }

    /// Sever the pool's claim on this connection, synchronously.
    ///
    /// For the connection whose state we can no longer vouch for: one whose
    /// `ROLLBACK` failed, or one abandoned mid-statement when its operation was
    /// cancelled. Either may be sitting idle-in-transaction, and sqlx only
    /// pings on release, so simply dropping it would hand that state — an open
    /// transaction, and with it another tenant's `SET LOCAL` scope — to the
    /// next checkout. Detaching makes the pool open a fresh connection in its
    /// place instead.
    ///
    /// No `await`: this is what a `Drop` can call. Await [`DetachedConnection::close`]
    /// afterwards when there is a runtime to do it on.
    #[must_use]
    pub fn detach(self) -> DetachedConnection {
        match self {
            EngineConnection::Sqlite(conn) => DetachedConnection::Sqlite(conn.detach()),
            EngineConnection::Postgres(conn) => DetachedConnection::Postgres(conn.detach()),
        }
    }

    /// Take this connection out of its pool and close it — [`Self::detach`]
    /// followed by the close handshake, for callers that can await.
    ///
    /// # Errors
    /// The `sqlx::Error` from the close handshake. Callers are already on an
    /// error path — the point is that the connection is gone either way.
    pub async fn detach_and_close(self) -> Result<(), sqlx::Error> {
        self.detach().close().await
    }
}

/// Fetch on a Postgres connection the pool no longer owns, without entering
/// its prepared-statement cache, and write the statement to the statement
/// log: the run lock's own session (`crate::run::RunLock`) sends its
/// `pg_try_advisory_lock`, its held-by-this-session check and its
/// `pg_advisory_unlock` through here, so they are records like any other.
///
/// # Errors
/// The `sqlx::Error` the database returned; it is in the record too.
pub async fn fetch_all_detached_pg_unprepared(
    conn: &mut sqlx::PgConnection,
    sql: &str,
    values: &[EngineBindValue],
) -> Result<Vec<EngineRow>, sqlx::Error> {
    let started = Instant::now();
    let result = fetch_all_pg_unprepared(conn, sql, values).await;
    observe_fetch(sql, values, Dialect::Postgres, started, &result);
    result
}

/// The Postgres fetch both an [`EngineConnection`] and a detached connection
/// send; the caller writes the record.
async fn fetch_all_pg_unprepared(
    conn: &mut sqlx::PgConnection,
    sql: &str,
    values: &[EngineBindValue],
) -> Result<Vec<EngineRow>, sqlx::Error> {
    let mut query = sqlx::query(sql).persistent(false);
    for value in values {
        query = bind_engine_value(query, value);
    }
    query
        .fetch_all(conn)
        .await
        .and_then(|rows| rows.iter().map(materialize_pg_row).collect())
}

/// The statement log's record of an unbound execute that returned `result`'s
/// rows affected.
fn observe_rows(sql: &str, dialect: Dialect, started: Instant, result: &Result<u64, sqlx::Error>) {
    crate::sql_log::observe(
        sql,
        &[],
        dialect,
        started,
        result.as_ref().map(|n| Some(*n)),
    );
}

/// The statement log's record of a fetch: it reports no rows affected.
fn observe_fetch(
    sql: &str,
    binds: &[EngineBindValue],
    dialect: Dialect,
    started: Instant,
    result: &Result<Vec<EngineRow>, sqlx::Error>,
) {
    crate::sql_log::observe(sql, binds, dialect, started, result.as_ref().map(|_| None));
}

fn materialize_engine_row<R>(row: &R) -> EngineRow
where
    R: Row,
    for<'r> i32: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> i64: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> f64: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> Vec<u8>: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> String: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> bool: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    usize: ColumnIndex<R>,
{
    let values = row
        .columns()
        .iter()
        .map(|column| {
            let name = column.name().to_string();
            let ordinal = column.ordinal();
            // SQLite (and some drivers) let `try_get::<i64>` succeed with 0 on SQL
            // NULL when the column has INTEGER/NUMERIC affinity (including Alembic
            // `DATETIME`). Always consult the raw value before typed decode.
            let value = match row.try_get_raw(ordinal) {
                Ok(raw) if raw.is_null() => EngineValue::Null,
                Ok(_) | Err(_) => decode_non_null_engine_value(row, ordinal),
            };
            (name, value)
        })
        .collect();

    EngineRow { values }
}

/// Materialize one Postgres row with native typed decode (FF-C C3).
///
/// Unlike the generic ladder, each value is decoded by its declared pg column
/// type — the physical truth of the wire. Rich types (`uuid`, temporal,
/// `numeric`, `json`) come out as typed [`EngineValue`] variants straight from
/// the binary protocol, so no session rendering setting (notably `TimeZone`)
/// can influence them. Schema-aware shaping against the compiled codec plan
/// happens later in `codec::decode_engine_value`.
///
/// # Errors
/// A `json` / `jsonb` value that is not a document Ferro can read (see
/// [`pg_json_text`]), as `sqlx::Error::ColumnDecode` naming the column.
fn materialize_pg_row(row: &sqlx::postgres::PgRow) -> Result<EngineRow, sqlx::Error> {
    let values = row
        .columns()
        .iter()
        .map(|column| {
            let name = column.name().to_string();
            let ordinal = column.ordinal();
            let value = match row.try_get_raw(ordinal) {
                Ok(raw) if raw.is_null() => EngineValue::Null,
                Ok(_) | Err(_) => decode_non_null_pg_value(row, ordinal).map_err(|source| {
                    sqlx::Error::ColumnDecode {
                        index: format!("{name:?}"),
                        source: source.into(),
                    }
                })?,
            };
            Ok((name, value))
        })
        .collect::<Result<_, sqlx::Error>>()?;

    Ok(EngineRow { values })
}

/// The text of a Postgres `json` / `jsonb` value as the server sent it.
///
/// Binary `jsonb` is a format version byte, 1, then the document's text;
/// `json`, and either type in text format, is the text alone. The text is
/// what `<column>::text` returns, so a reader parses the document once and
/// keeps every number exact.
///
/// # Errors
/// A binary `jsonb` payload that is empty or names another format version,
/// or a document that is not UTF-8.
fn pg_json_text(bytes: &[u8], binary_jsonb: bool) -> Result<String, String> {
    let text = if binary_jsonb {
        match bytes.split_first() {
            Some((1, text)) => text,
            Some((version, _)) => {
                return Err(format!(
                    "jsonb format version {version} is not one Ferro reads; it reads version 1"
                ));
            }
            None => return Err("an empty jsonb payload has no format version".to_string()),
        }
    } else {
        bytes
    };
    String::from_utf8(text.to_vec()).map_err(|e| format!("a json document is not UTF-8: {e}"))
}

fn decode_non_null_pg_value(
    row: &sqlx::postgres::PgRow,
    ordinal: usize,
) -> Result<EngineValue, String> {
    use sqlx::TypeInfo;
    use sqlx::types::chrono::{DateTime, NaiveDate, NaiveDateTime, NaiveTime, Utc};

    let type_name = row.columns()[ordinal].type_info().name();
    if matches!(type_name, "JSON" | "JSONB") {
        let raw = row.try_get_raw(ordinal).map_err(|e| e.to_string())?;
        let binary_jsonb =
            type_name == "JSONB" && raw.format() == sqlx::postgres::PgValueFormat::Binary;
        let bytes = raw.as_bytes().map_err(|e| e.to_string())?;
        return pg_json_text(bytes, binary_jsonb).map(EngineValue::Json);
    }
    let decoded = match type_name {
        "BOOL" => row.try_get::<bool, _>(ordinal).map(EngineValue::Bool),
        "INT2" => row
            .try_get::<i16, _>(ordinal)
            .map(|v| EngineValue::I64(v.into())),
        "INT4" => row
            .try_get::<i32, _>(ordinal)
            .map(|v| EngineValue::I64(v.into())),
        "INT8" => row.try_get::<i64, _>(ordinal).map(EngineValue::I64),
        "FLOAT4" => row
            .try_get::<f32, _>(ordinal)
            .map(|v| EngineValue::F64(v.into())),
        "FLOAT8" => row.try_get::<f64, _>(ordinal).map(EngineValue::F64),
        "NUMERIC" => row
            .try_get::<sqlx::types::BigDecimal, _>(ordinal)
            .map(|v| EngineValue::Decimal(v.to_string())),
        "UUID" => row
            .try_get::<sqlx::types::Uuid, _>(ordinal)
            .map(EngineValue::Uuid),
        "TIMESTAMPTZ" => row
            .try_get::<DateTime<Utc>, _>(ordinal)
            .map(EngineValue::TimestampTz),
        "TIMESTAMP" => row
            .try_get::<NaiveDateTime, _>(ordinal)
            .map(EngineValue::Timestamp),
        "DATE" => row.try_get::<NaiveDate, _>(ordinal).map(EngineValue::Date),
        "TIME" => row.try_get::<NaiveTime, _>(ordinal).map(EngineValue::Time),
        "TEXT" | "VARCHAR" | "BPCHAR" | "NAME" | "CHAR" => {
            row.try_get::<String, _>(ordinal).map(EngineValue::String)
        }
        "BYTEA" => row.try_get::<Vec<u8>, _>(ordinal).map(EngineValue::Bytes),
        // Custom types (enum UDTs foremost): the wire payload is the label
        // text in both text and binary format; decode without the type check.
        _ => row
            .try_get_unchecked::<String, _>(ordinal)
            .map(EngineValue::String),
    };
    // Never error across the FFI boundary for an exotic wire value (AGENTS.md
    // I-3): anything undecodable takes the generic ladder, as before C3.
    Ok(decoded.unwrap_or_else(|_| decode_non_null_engine_value(row, ordinal)))
}

fn decode_non_null_engine_value<R>(row: &R, ordinal: usize) -> EngineValue
where
    R: Row,
    for<'r> i32: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> i64: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> f64: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> Vec<u8>: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> String: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    for<'r> bool: sqlx::Decode<'r, R::Database> + sqlx::Type<R::Database>,
    usize: ColumnIndex<R>,
{
    if let Ok(value) = row.try_get::<i64, _>(ordinal) {
        EngineValue::I64(value)
    } else if let Ok(value) = row.try_get::<i32, _>(ordinal) {
        EngineValue::I64(i64::from(value))
    } else if let Ok(value) = row.try_get::<f64, _>(ordinal) {
        EngineValue::F64(value)
    } else if let Ok(value) = row.try_get::<String, _>(ordinal) {
        EngineValue::String(value)
    } else if let Ok(value) = row.try_get::<Vec<u8>, _>(ordinal) {
        EngineValue::Bytes(value)
    } else if let Ok(value) = row.try_get::<bool, _>(ordinal) {
        EngineValue::Bool(value)
    } else {
        EngineValue::Null
    }
}

fn bind_engine_value<'q, DB>(
    query: sqlx::query::Query<'q, DB, <DB as sqlx::Database>::Arguments<'q>>,
    value: &'q EngineBindValue,
) -> sqlx::query::Query<'q, DB, <DB as sqlx::Database>::Arguments<'q>>
where
    DB: sqlx::Database,
    bool: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    i64: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    f64: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    String: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    Vec<u8>: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    sqlx::types::Uuid: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    Option<bool>: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    Option<i64>: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    Option<f64>: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    Option<String>: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    Option<Vec<u8>>: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
    Option<sqlx::types::Uuid>: sqlx::Encode<'q, DB> + sqlx::Type<DB>,
{
    match value {
        EngineBindValue::Bool(v) => query.bind(*v),
        EngineBindValue::I64(v) => query.bind(*v),
        EngineBindValue::F64(v) => query.bind(*v),
        EngineBindValue::String(v) => query.bind(v.clone()),
        EngineBindValue::Bytes(v) => query.bind(v.clone()),
        EngineBindValue::Uuid(v) => query.bind(*v),
        EngineBindValue::Null(NullKind::Bool) => query.bind(Option::<bool>::None),
        EngineBindValue::Null(NullKind::I64) => query.bind(Option::<i64>::None),
        EngineBindValue::Null(NullKind::F64) => query.bind(Option::<f64>::None),
        EngineBindValue::Null(NullKind::String) => query.bind(Option::<String>::None),
        EngineBindValue::Null(NullKind::Bytes) => query.bind(Option::<Vec<u8>>::None),
        EngineBindValue::Null(NullKind::Uuid) => query.bind(Option::<sqlx::types::Uuid>::None),
        // Raw-SQL path has no schema context; legacy text-typed null preserves
        // pre-refactor behavior. Schema-driven paths never construct this.
        EngineBindValue::Null(NullKind::Untyped) => query.bind(Option::<String>::None),
    }
}

/// Error returned when a connection URL scheme is not `sqlite:` or `postgres`/`postgresql`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UnsupportedDatabaseUrl {
    scheme: String,
}

impl UnsupportedDatabaseUrl {
    fn from_url(url: &str) -> Self {
        let scheme = url.split(':').next().unwrap_or_default().to_string();
        Self { scheme }
    }
}

impl fmt::Display for UnsupportedDatabaseUrl {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "Unsupported database URL scheme '{}'. Supported schemes: sqlite, postgres, postgresql",
            self.scheme
        )
    }
}

#[cfg(test)]
mod tests {
    use super::EngineBindValue;
    use super::EngineHandle;
    use super::EngineValue;
    use super::PoolSpec;
    use super::dialect_from_url;
    use crate::session_settings::SettingsDelivery;
    use ferro_ddl_lowering::Dialect;
    use sqlx::postgres::PgPoolOptions;
    use sqlx::sqlite::SqlitePoolOptions;
    use std::sync::Arc;
    use std::sync::atomic::AtomicUsize;

    #[test]
    fn pg_json_text_strips_the_jsonb_version_byte() {
        let document = r#"{"big": 12345678901234567890123}"#;
        let mut binary = vec![1];
        binary.extend_from_slice(document.as_bytes());
        assert_eq!(super::pg_json_text(&binary, true).unwrap(), document);
        assert_eq!(
            super::pg_json_text(document.as_bytes(), false).unwrap(),
            document
        );
    }

    #[test]
    fn pg_json_text_refuses_another_jsonb_version_without_panicking() {
        let error = super::pg_json_text(b"\x02{}", true).unwrap_err();
        assert!(error.contains("version 2"), "{error}");
        assert!(super::pg_json_text(b"", true).is_err());
    }

    #[test]
    fn classifies_sqlite_urls() {
        assert_eq!(
            dialect_from_url("sqlite::memory:").unwrap(),
            Dialect::Sqlite
        );
        assert_eq!(
            dialect_from_url("sqlite:test.db?mode=rwc").unwrap(),
            Dialect::Sqlite
        );
    }

    #[test]
    fn classifies_postgres_urls() {
        assert_eq!(
            dialect_from_url("postgres://user:pass@localhost/db").unwrap(),
            Dialect::Postgres
        );
        assert_eq!(
            dialect_from_url("postgresql://user:pass@localhost/db").unwrap(),
            Dialect::Postgres
        );
    }

    #[test]
    fn rejects_unsupported_schemes() {
        let error = dialect_from_url("mysql://user:pass@localhost/db").unwrap_err();
        assert_eq!(
            error.to_string(),
            "Unsupported database URL scheme 'mysql'. Supported schemes: sqlite, postgres, postgresql"
        );
    }

    #[tokio::test]
    async fn engine_handle_preserves_typed_sqlite_pool() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();

        let engine = EngineHandle::new_sqlite(pool);

        assert_eq!(engine.backend(), Dialect::Sqlite);
        assert!(engine.sqlite_pool().is_some());
        assert!(engine.postgres_pool().is_none());
    }

    #[tokio::test]
    async fn engine_handle_preserves_typed_postgres_pool() {
        let pool = PgPoolOptions::new()
            .max_connections(1)
            .connect_lazy("postgresql://example.invalid/postgres")
            .unwrap();

        let engine = EngineHandle::new_postgres(pool);

        assert_eq!(engine.backend(), Dialect::Postgres);
        assert!(engine.sqlite_pool().is_none());
        assert!(engine.postgres_pool().is_some());
    }

    #[tokio::test]
    async fn engine_handle_executes_sqlite_sql_without_legacy_pool() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        engine
            .execute_sql("CREATE TABLE typed_exec_check (id integer primary key)")
            .await
            .unwrap();
        engine
            .execute_sql("INSERT INTO typed_exec_check (id) VALUES (1)")
            .await
            .unwrap();

        assert_eq!(
            engine
                .execute_sql("UPDATE typed_exec_check SET id = 2")
                .await
                .unwrap(),
            1
        );
    }

    /// The non-transactional execution seam (`acquire_nontx_connection`)
    /// acquires a connection explicitly and hands it back to callers to run
    /// their own statement, rather than opening a transaction itself. This
    /// pins that contract: a statement run through the seam autocommits with
    /// no `BEGIN` wrapping it, exactly as `pool.as_ref()` execution did
    /// before the refactor — and it stayed that way through #410, which put
    /// the settings wrap a level above the seam (per operation, not per
    /// statement). Everything that reaches the seam is unwrapped work.
    #[tokio::test]
    async fn nontx_seam_autocommits_without_wrapping_transaction() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        engine
            .execute_sql("CREATE TABLE nontx_seam_autocommit (id integer primary key)")
            .await
            .unwrap();

        // Run one statement directly through the seam and drop the
        // connection it returns without ever issuing COMMIT.
        let mut conn = engine.acquire_nontx_connection().await.unwrap();
        conn.execute_sql("INSERT INTO nontx_seam_autocommit (id) VALUES (1)")
            .await
            .unwrap();
        drop(conn);

        // A fresh statement through the public API must see the insert: if
        // the seam had implicitly wrapped it in an uncommitted transaction,
        // this would come back empty.
        let rows = engine
            .fetch_all_sql_with_binds(
                "SELECT id FROM nontx_seam_autocommit WHERE id = ?",
                &[EngineBindValue::I64(1)],
            )
            .await
            .unwrap();
        assert_eq!(rows.len(), 1);
    }

    /// Every seam call acquires a connection and must release it back to the
    /// pool once its statement completes — it does not linger holding the
    /// slot. A single-connection pool makes that concrete: two statements
    /// issued one after another through the seam only succeed if the first
    /// connection was actually returned.
    #[tokio::test]
    async fn nontx_seam_releases_connection_back_to_pool() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        engine
            .execute_sql("CREATE TABLE nontx_seam_release (id integer primary key)")
            .await
            .unwrap();
        engine
            .execute_sql_unprepared("INSERT INTO nontx_seam_release (id) VALUES (1)")
            .await
            .unwrap();
        let rows = engine
            .fetch_all_sql_unprepared_with_binds(
                "SELECT id FROM nontx_seam_release WHERE id = ?",
                &[EngineBindValue::I64(1)],
            )
            .await
            .unwrap();

        assert_eq!(rows.len(), 1);
    }

    #[tokio::test]
    async fn engine_handle_executes_sqlite_sql_with_bound_values() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        engine
            .execute_sql("CREATE TABLE typed_bind_check (id integer primary key, name text)")
            .await
            .unwrap();

        let inserted = engine
            .execute_sql_with_binds(
                "INSERT INTO typed_bind_check (id, name) VALUES (?, ?)",
                &[
                    EngineBindValue::I64(7),
                    EngineBindValue::String("ferro".to_string()),
                ],
            )
            .await
            .unwrap();

        assert_eq!(inserted, 1);
    }

    #[tokio::test]
    async fn engine_handle_fetches_sqlite_null_columns_as_null_not_zero() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        for (table, ddl) in [
            ("null_int", "CREATE TABLE null_int (v INTEGER)"),
            ("null_real", "CREATE TABLE null_real (v REAL)"),
            ("null_text", "CREATE TABLE null_text (v TEXT)"),
            ("null_datetime", "CREATE TABLE null_datetime (v DATETIME)"),
        ] {
            engine.execute_sql(ddl).await.unwrap();
            engine
                .execute_sql(&format!("INSERT INTO {table} DEFAULT VALUES"))
                .await
                .unwrap();
            let rows = engine
                .fetch_all_sql_with_binds(&format!("SELECT v FROM {table}"), &[])
                .await
                .unwrap();
            assert_eq!(
                rows[0].values[0].1,
                EngineValue::Null,
                "SQL NULL in {table} must not decode as integer zero"
            );
        }
    }

    #[tokio::test]
    async fn engine_handle_fetches_sqlite_non_null_zero_integer() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        engine
            .execute_sql("CREATE TABLE zero_int (v INTEGER NOT NULL)")
            .await
            .unwrap();
        engine
            .execute_sql("INSERT INTO zero_int (v) VALUES (0)")
            .await
            .unwrap();

        let rows = engine
            .fetch_all_sql_with_binds("SELECT v FROM zero_int", &[])
            .await
            .unwrap();

        assert_eq!(rows[0].values[0].1, EngineValue::I64(0));
    }

    #[tokio::test]
    async fn engine_handle_fetches_sqlite_rows_with_bound_values() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        engine
            .execute_sql("CREATE TABLE typed_fetch_check (id integer primary key, name text)")
            .await
            .unwrap();
        engine
            .execute_sql_with_binds(
                "INSERT INTO typed_fetch_check (id, name) VALUES (?, ?)",
                &[
                    EngineBindValue::I64(7),
                    EngineBindValue::String("ferro".to_string()),
                ],
            )
            .await
            .unwrap();

        let rows = engine
            .fetch_all_sql_with_binds(
                "SELECT id, name FROM typed_fetch_check WHERE id = ?",
                &[EngineBindValue::I64(7)],
            )
            .await
            .unwrap();

        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].values[0], ("id".to_string(), EngineValue::I64(7)));
        assert_eq!(
            rows[0].values[1],
            ("name".to_string(), EngineValue::String("ferro".to_string()))
        );
    }

    #[tokio::test]
    async fn engine_handle_execute_result_includes_sqlite_last_insert_id() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        engine
            .execute_sql("CREATE TABLE typed_insert_result (id integer primary key, name text)")
            .await
            .unwrap();

        let result = engine
            .execute_sql_with_binds_result(
                "INSERT INTO typed_insert_result (name) VALUES (?)",
                &[EngineBindValue::String("ferro".to_string())],
            )
            .await
            .unwrap();

        assert_eq!(result.rows_affected, 1);
        assert_eq!(result.last_insert_id, Some(1));
    }

    #[tokio::test]
    async fn engine_handle_commits_sqlite_transaction_connection() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        engine
            .execute_sql("CREATE TABLE typed_tx_check (id integer primary key, name text)")
            .await
            .unwrap();

        let mut tx = engine.begin_transaction_connection().await.unwrap();
        tx.execute_sql_with_binds(
            "INSERT INTO typed_tx_check (name) VALUES (?)",
            &[EngineBindValue::String("ferro".to_string())],
        )
        .await
        .unwrap();
        tx.commit().await.unwrap();
        drop(tx);

        let rows = engine
            .fetch_all_sql_with_binds("SELECT name FROM typed_tx_check", &[])
            .await
            .unwrap();
        assert_eq!(
            rows[0].values[0],
            ("name".to_string(), EngineValue::String("ferro".to_string()))
        );
    }

    #[tokio::test]
    async fn engine_handle_rolls_back_sqlite_transaction_connection() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        engine
            .execute_sql("CREATE TABLE typed_tx_rollback_check (id integer primary key, name text)")
            .await
            .unwrap();

        let mut tx = engine.begin_transaction_connection().await.unwrap();
        tx.execute_sql_with_binds(
            "INSERT INTO typed_tx_rollback_check (name) VALUES (?)",
            &[EngineBindValue::String("ferro".to_string())],
        )
        .await
        .unwrap();
        tx.rollback().await.unwrap();
        drop(tx);

        let rows = engine
            .fetch_all_sql_with_binds("SELECT name FROM typed_tx_rollback_check", &[])
            .await
            .unwrap();
        assert!(rows.is_empty());
    }

    /// Two connections to one SQLite file, waiting on no lock.
    async fn two_connection_sqlite(name: &str) -> (EngineHandle, std::path::PathBuf) {
        use sqlx::sqlite::SqliteConnectOptions;
        let path = std::env::temp_dir().join(format!("{name}-{}.db", uuid::Uuid::new_v4()));
        let options = SqliteConnectOptions::new()
            .filename(&path)
            .create_if_missing(true)
            .busy_timeout(std::time::Duration::ZERO);
        let pool = SqlitePoolOptions::new()
            .max_connections(2)
            .connect_with(options)
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);
        engine
            .execute_sql("CREATE TABLE claim (id integer primary key)")
            .await
            .unwrap();
        (engine, path)
    }

    #[tokio::test]
    async fn an_immediate_sqlite_transaction_holds_the_write_lock_from_begin() {
        let (engine, path) = two_connection_sqlite("ferro-immediate").await;

        // Not one statement has run in it, yet another writer is refused.
        let mut tx = engine
            .begin_transaction_connection_with(true)
            .await
            .unwrap();
        let other = engine
            .execute_sql("INSERT INTO claim (id) VALUES (1)")
            .await;
        let err = other.expect_err("the immediate transaction holds the write lock");
        assert!(err.to_string().contains("locked"), "{err}");
        tx.rollback().await.unwrap();
        drop(tx);

        // A deferred BEGIN takes no lock until its first statement.
        let mut tx = engine
            .begin_transaction_connection_with(false)
            .await
            .unwrap();
        engine
            .execute_sql("INSERT INTO claim (id) VALUES (2)")
            .await
            .unwrap();
        tx.rollback().await.unwrap();
        drop(tx);
        drop(engine);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn engine_value_converts_integer_like_values_to_i64() {
        assert_eq!(EngineValue::I64(42).as_i64(), Some(42));
        assert_eq!(EngineValue::String("42".to_string()).as_i64(), Some(42));
        assert_eq!(EngineValue::Null.as_i64(), None);
    }

    #[test]
    fn null_kind_variants_are_distinct() {
        use super::NullKind;

        assert_ne!(NullKind::I64, NullKind::Bool);
        assert_ne!(NullKind::I64, NullKind::F64);
        assert_ne!(NullKind::I64, NullKind::String);
        assert_ne!(NullKind::I64, NullKind::Bytes);
        assert_ne!(NullKind::I64, NullKind::Uuid);
        assert_ne!(NullKind::I64, NullKind::Untyped);
        assert_ne!(NullKind::Untyped, NullKind::Bool);
        assert_ne!(NullKind::Untyped, NullKind::Uuid);
    }

    #[test]
    fn engine_bind_value_carries_null_kind() {
        use super::NullKind;

        let typed = EngineBindValue::Null(NullKind::I64);
        let untyped = EngineBindValue::Null(NullKind::Untyped);

        assert_eq!(typed, EngineBindValue::Null(NullKind::I64));
        assert_ne!(typed, untyped);
        assert_ne!(typed, EngineBindValue::Null(NullKind::Bool));
    }

    #[test]
    fn engine_bind_value_null_debug_output_includes_kind() {
        use super::NullKind;

        let typed = EngineBindValue::Null(NullKind::I64);
        let debug_repr = format!("{typed:?}");

        assert!(
            debug_repr.contains("Null"),
            "Debug should mention Null variant: {debug_repr}"
        );
        assert!(
            debug_repr.contains("I64"),
            "Debug should mention NullKind::I64: {debug_repr}"
        );
    }

    fn file_backed_spec(path: &std::path::Path) -> PoolSpec {
        PoolSpec {
            backend: Dialect::Sqlite,
            url: format!("sqlite://{}?mode=rwc", path.display()),
            search_path: None,
            max_connections: 2,
            min_connections: 0,
            settings_delivery: SettingsDelivery::Transaction,
            pins: Arc::new(AtomicUsize::new(0)),
        }
    }

    #[tokio::test]
    async fn refresh_pool_survives_alter_table_on_file_backed_sqlite() {
        let dir = std::env::temp_dir().join(format!("ferro_refresh_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let db_path = dir.join("refresh_swap.db");
        let _ = std::fs::remove_file(&db_path);

        let engine = EngineHandle::connect(file_backed_spec(&db_path))
            .await
            .unwrap();
        engine
            .execute_sql("CREATE TABLE swap_check (id INTEGER PRIMARY KEY, a TEXT)")
            .await
            .unwrap();
        engine
            .execute_sql("INSERT INTO swap_check (id, a) VALUES (1, 'x')")
            .await
            .unwrap();

        // Prepare (and cache) a statement against the pre-DDL schema.
        let rows = engine
            .fetch_all_sql_with_binds("SELECT * FROM swap_check", &[])
            .await
            .unwrap();
        assert_eq!(rows.len(), 1);

        // Widen the table, then refresh. The same SELECT * must now see the
        // new column instead of panicking on a stale cached statement.
        engine
            .execute_sql_unprepared("ALTER TABLE swap_check ADD COLUMN b TEXT")
            .await
            .unwrap();
        engine.refresh_pool().await.unwrap();

        let rows = engine
            .fetch_all_sql_with_binds("SELECT * FROM swap_check", &[])
            .await
            .unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(
            rows[0].values.len(),
            3,
            "post-refresh row must include the added column"
        );

        let _ = std::fs::remove_file(&db_path);
    }

    #[tokio::test]
    async fn refresh_pool_preserves_in_memory_database() {
        let spec = PoolSpec {
            backend: Dialect::Sqlite,
            url: "sqlite::memory:".to_string(),
            search_path: None,
            max_connections: 1,
            min_connections: 0,
            settings_delivery: SettingsDelivery::Transaction,
            pins: Arc::new(AtomicUsize::new(0)),
        };
        let engine = EngineHandle::connect(spec).await.unwrap();
        engine
            .execute_sql("CREATE TABLE mem_check (id INTEGER PRIMARY KEY)")
            .await
            .unwrap();
        engine
            .execute_sql("INSERT INTO mem_check (id) VALUES (1)")
            .await
            .unwrap();

        // Must clear statement caches in place rather than swapping the pool,
        // which would discard the in-memory database.
        engine.refresh_pool().await.unwrap();

        let rows = engine
            .fetch_all_sql_with_binds("SELECT id FROM mem_check", &[])
            .await
            .unwrap();
        assert_eq!(rows.len(), 1, "in-memory data must survive refresh_pool");
        assert_eq!(
            engine.server_version_num(),
            None,
            "SQLite has no server version"
        );
    }

    #[tokio::test]
    async fn refresh_pool_fails_loudly_for_externally_built_pools() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        let engine = EngineHandle::new_sqlite(pool);

        let err = engine.refresh_pool().await.unwrap_err();
        assert!(
            err.to_string().contains("externally built pool"),
            "unexpected error: {err}"
        );
    }
}
