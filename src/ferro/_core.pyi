from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any, Literal, Optional

class RouteHandle:
    """Opaque, immutable route for one operation (FF-D D3).

    Resolved exactly once by ``ferro.state.resolve_operation_scope`` /
    ``resolve_transaction_scope`` and threaded by value through every FFI
    operation. ``connection_name`` is never ``None`` — a routeless handle is
    unrepresentable, not an error branch.
    """

    def __init__(
        self,
        connection_name: str,
        tx_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> None: ...
    @property
    def connection_name(self) -> str: ...
    @property
    def tx_id(self) -> Optional[str]: ...
    @property
    def session_id(self) -> Optional[str]: ...

def register_model_schema(name: str, schema: str, table_name: str) -> None: ...
async def connect(
    url: str,
    auto_migrate: bool = False,
    name: Optional[str] = None,
    default: bool = False,
    max_connections: int = 5,
    min_connections: int = 0,
    *,
    identity_map: bool = True,
    migrate_updates: bool = False,
    migrate_destructive: bool = False,
    settings_delivery: str = "transaction",
    tracking_schemas: list[str] = ...,
    ddl_lock_timeout_s: float = 5.0,
    lock_timeout_s: float = 30.0,
) -> None: ...
async def create_tables(
    using: Optional[str] = None,
    tracking_schemas: list[str] = ...,
    ddl_lock_timeout_s: float = 5.0,
    lock_timeout_s: float = 30.0,
) -> str:
    """The create pass alone. Resolves to the pass's report as JSON (see
    ``migrate``); a failed pass's error carries it as ``_ferro_pass_report``."""
    ...

async def migrate(
    using: Optional[str] = None,
    updates: bool = True,
    destructive: bool = False,
    tracking_schemas: list[str] = ...,
    ddl_lock_timeout_s: float = 5.0,
    lock_timeout_s: float = 30.0,
) -> str:
    """Run the auto-migrate pass against a connected engine.

    Creates missing tables, then (with ``updates``, the default) adds missing
    model columns to existing tables and reconciles type/nullability drift on
    Postgres; with ``destructive`` it also drops live columns no longer on the
    model. ``destructive`` implies ``updates``. The pool is refreshed after any
    DDL so no cached statement observes the pre-migration schema. On Postgres
    each reconciliation statement waits for a table lock under
    ``ddl_lock_timeout_s`` seconds (``0`` disables; ADR-0044), and the pass
    waits for the run lock up to ``lock_timeout_s`` seconds (ADR-0038).

    Resolves to the pass's report as JSON, ``{"statements": [{"subject",
    "sql", "role"}], "warnings": [{"kind", "subject", "text", "recurs",
    "blocks"}]}``, which ``ferro.migrate`` reads into a ``PassReport``; a
    failed pass's error carries the same JSON (what committed before the
    failure) as ``_ferro_pass_report``.
    """
    ...

def _render_create_table_sql_for_test(
    name: str, schema_json: str, dialect: str
) -> tuple[str, list[str], list[str]]:
    """Test-only: render CREATE TABLE SQL + post-create + pre-create fragments
    (``(create_sql, post_create_sqls, pre_create_sqls)``) without executing.
    Pre-create carries the idempotent native-enum ``CREATE TYPE`` guards;
    post-create is the table's indexes and checks, then its row security.

    ``schema_json`` is a SchemaIR *payload* JSON string of the shape
    ``{"dialect_agnostic": bool, "models": [<SchemaModel>...]}`` produced by
    ``ferro.ir.compiler.compile_schema_ir_payload``; the model matching ``name``
    (or the first) is rendered through the shared ``render_create_table`` emitter
    the runtime uses. Used by the cross-emitter parity test (U5). ``dialect`` is
    ``"postgres"`` or ``"sqlite"``.
    """
    ...

def _render_migration_sql_for_test(
    name: str,
    schema_ir_json: str,
    live_columns_json: str,
    dialect: str,
    updates: bool = True,
    destructive: bool = False,
    live_indexes_json: str = "",
    live_foreign_keys_json: str = "",
    live_checks_json: str = "",
    live_row_security_json: str = "",
) -> tuple[list[str], list[str]]:
    """Test-only: render the auto-migrate diff for one table without a database.

    ``schema_ir_json`` is a compiled SchemaIR envelope (``IrEnvelope<SchemaIrPayload>``
    serialized as JSON). ``live_columns_json`` is a JSON array of objects with the
    LiveColumn shape (``name``, ``declared_type``, ``is_nullable``, ``is_primary_key``,
    ``char_max_len``, ``is_enum_udt``). ``live_indexes_json`` is a JSON array of objects
    with the LiveIndex shape (``name``, ``columns``, ``unique``);
    ``live_foreign_keys_json`` the LiveForeignKey shape (``name``, ``column``,
    ``to_table``, ``to_column``, ``on_delete``); ``live_checks_json`` the LiveCheck
    shape (``name``, ``definition``, ``ferro_owned``); ``live_row_security_json``
    the LiveRowSecurity shape (``enabled``, ``forced``, ``policies``, each with
    ``name``, ``command``, ``restrictive``, ``using``, ``with_check``,
    ``roles``, ``ferro_owned``).
    Returns ``(statements, warnings)``.
    """
    ...

def _plan_revision(
    live_ir_json: str, facts_json: str, declared_json: str, dialect: str
) -> dict[str, Any]:
    """The Alembic bridge's revision in one call (``plan_revision``, ADR-0041
    as amended by ADR-0050..0052), for the live database ``live_ir_json``
    (with the ``facts_json`` ``_live_schema_ir`` returned beside it) and the
    models ``declared_json``.

    Returns ``{"upgrade": [op, ...], "downgrade": [op, ...], "reports":
    [report, ...], "refusal": None}``. Each op is ``{"op": {"kind": ...,
    <fields>}, "statements": [...], "twin": bool, "autocommit": bool, "foreign_key": {"name", "column",
    "to_table", "to_column", "on_delete"} | None, "index": {"columns",
    "unique"} | None, "marker": {"kind", "comment"} | None, "irreversible":
    str | None}``: ``twin`` says Alembic's own op writes it (else
    ``op.execute`` of each statement), ``autocommit`` that its statements run
    committed in ``op.get_context().autocommit_block()`` (a label addition),
    ``foreign_key`` the key ``op.create_foreign_key`` writes with it (an
    ``AddForeignKey``'s, or the rider of a column added with no statement),
    ``index`` is a
    ``RedefineIndex``'s definition, ``marker`` the ``# ferro:`` comment above
    it and ``irreversible`` the reason a ``raise`` replaces it. ``reports``
    are the planner's one-off reports the upgrade writes as comments, in
    ``_plan_from_ir``'s report shape. When no revision is written, the lists
    are empty and ``refusal`` is ``{"kind", "text", "op"}``, ``text`` the
    sentence after ``ferro: autogenerate refused: `` and ``op`` the planner op
    it refuses, in ``_plan_from_ir``'s op shape (``None`` for a refusal that
    names none). A plan that cannot render
    raises ``ValueError``."""
    ...

async def _plan_drift(using: str | None, declared_json: str) -> dict[str, Any]:
    """``ferro migrate drift``'s read and plan in one call: the database behind
    connection ``using`` read for the snapshot ``declared_json`` (the tables
    the reconciliation pass would read for it, ADR-0031 / ADR-0047) and
    planned toward it by the one planner, destructive changes on.

    Returns ``{"dialect": "postgres" | "sqlite", "live": <the live schema IR
    envelope>, "operations": [{"kind": ..., <op fields>}], "reports":
    [...]}``: ``_plan_from_ir``'s ops without their verdicts (drift says what
    would change, never how it runs) but its ``replaces`` (why a generated
    column is dropped and added back: ``made_generated``, ``input_type`` or
    ``own_type``) on the two ops of such a pair, ``carried`` on an op that
    takes down or puts back what the plan carries around another change, or
    takes down a row policy whose own body changed
    (``unchanged``, ``changed`` or ``not_compared``: whether it is put back
    as it was), ``held`` on a type change no emitter runs (``{"fix": ...,
    "artifacts": [{"kind": "check" | "generated_column" | "policy",
    "name": ...}]}``: what makes the change run, and the checks, generated
    columns and policies over the column, left standing and not compared),
    and its report shape. Raises
    ``ValueError`` when ``declared_json`` is not a schema envelope, and the
    connection's error when it is not open."""
    ...

def _plan_from_ir(
    old_ir_json: str,
    new_ir_json: str,
    dialect: str,
    options_json: str,
    render: bool = False,
    facts_json: str | None = None,
) -> str:
    """The one planner: every change that turns one SchemaIR snapshot into another.

    ``old_ir_json`` / ``new_ir_json`` are ``schema`` IR envelopes (as
    ``ferro.ir.compile_registry_schema_ir()`` or ``_live_schema_ir`` return
    them); ``dialect`` is ``"postgres"`` or ``"sqlite"``; ``options_json`` is
    ``{"destructive": bool}``. ``facts_json`` is the live side-table
    ``_live_schema_ir`` returns beside a live envelope; omitted, the old
    snapshot reads as declared. Returns JSON
    ``{"operations": [{"kind": ..., <op fields>, "verdict": {...}}],
    "reports": [...]}``, ops in execution order. Each op's ``verdict`` is
    what is true of it between the two sides (ADR-0050): ``execution``
    (``"native"``, ``"rebuild"``, ``{"refused": <text>}`` or
    ``{"irreversible": <reason>}``), ``demands_values``, ``drops_data``,
    ``fails_on_rows`` (``"none"``, ``"always"``, ``"when_validated"``),
    ``recreates`` and ``goes_with`` (``null``, ``"dropped_column"``,
    ``"added_column"``, ``"removed_label"``, ``"dropped_table"``). Each report is ``{"kind", "subject", "text", "recurs",
    "blocks"}``:
    ``kind`` is its name (``"PrimaryKeyKept"``) or ``{name: fields}``
    (``{"HintRefused": {...}}``), ``subject`` is ``{"scope": "table",
    "table": ...}`` (or ``column``, ``enum_type``, ``modelset``), ``text`` the
    sentence printed, ``recurs`` whether it holds on every run until someone
    acts, ``blocks`` whether it stands in for a statement its op does not
    render (the op is left out, so a reviewed file refuses it). With ``render`` each op also carries its ``statements`` and
    ``reports`` for ``dialect`` — the byte-identical statements the
    reconciliation pass executes (I-1). After its last ``AddTable`` the plan
    holds, as its own ops, each deferred key (``AddForeignKey``: on Postgres
    a new table's key to a new table created later, left out of its
    ``CREATE TABLE``) and then each new table's row security
    (``EnableRowSecurity``, ``ForceRowSecurity``, ``AddRowPolicy``). Ahead of
    its first ``DropTable`` it holds the ``DropForeignKey`` of each deferred
    key of the tables it drops.
    """
    ...

def _redact_url(url: str) -> str:
    """``url`` with its secrets masked by ``***`` (the userinfo password and
    every secret query value); raises ``InterfaceError``, as ``connect(url)``
    does, when its scheme is not one Ferro connects to."""
    ...

def _generate_migration(
    parent_ir_json: str | None,
    target_ir_json: str,
    dialects: list[str],
    options_json: str | None = None,
) -> str | None:
    """Generate the migration that turns the head snapshot into the declared modelset.

    ``parent_ir_json`` is the head migration's ``ir.json`` text exactly as
    stored, or ``None`` before the first migration (generated against the
    empty modelset); ``target_ir_json`` is the declared ``schema`` IR
    envelope; ``dialects`` are the target dialects. Returns the JSON of the
    generated migration — ``{"steps": [{"ordinal", "name", "kind",
    "renderings": {<dialect>: {"up", "down", "headers", "down_headers"}}}],
    "snapshot": {...}, "snapshot_json", "summary": {"changes": [{"verb",
    "kind", "names"}], "text"}, "notes", "warnings"}`` — or ``None``
    when nothing renders DDL (no schema change) and no hand step is asked
    for. ``options_json`` is ``{"no_backfill": [...], "data_step": str | None,
    "sql_step": str | None, "data_only": bool, "carry": [{"name", "body",
    "kind", "down"}], "replaces": [<witness entry>]}``: the generator lays out
    the hand steps too, and a migration of hand steps alone stores the target
    snapshot (the parent's with ``data_only``). ``carry`` is the steps
    ``--replace`` and ``squash`` carry across; ``replaces`` is a squash's
    witness (``{"migration", "snapshot_checksum", "steps", "replaces"}`` per
    replaced migration, checksum in hex), stored beside the parent link, and
    refused when malformed as the snapshot loader refuses it. Raises
    ``ValueError`` naming the refusal (``not generated yet: <op> on <table>
    (ticket #N)``).
    """
    ...

def _compose_range(parent_json: str | None, range_json: list[str]) -> str:
    """Compose a squash's target from the ``ir.json`` texts of the range it
    replaces, in chain order, over the parent's (``None`` for a range from
    ``0001``).

    Returns JSON ``{"target": <schema IR envelope>, "dead_names": [{"kind",
    "name", "appeared", "vanished"}]}``: the range's last payload with its
    rename hints composed, in a current-version envelope, and every name born
    and gone inside the range (``kind`` one of ``table``, ``column``,
    ``enum_label``, ``constraint``; ``appeared`` and ``vanished`` index the
    range). Raises ``ValueError`` for a snapshot that does not load, and with
    the core's text for a range whose hints do not compose; that error carries
    ``kind`` (``uncomposable``, ``old_name_re_added``,
    ``new_name_held_by_parent``, ``refused_hint``) and ``from_index`` (the
    index into the range of the migration a squash can start from instead, or
    ``None``).
    """
    ...

def _check_migrations(directory: str, target_ir_json: str, dialects: list[str]) -> str:
    """Check a migrations directory against the declared modelset, reading files only.

    Returns JSON ``{"ok": bool, "head": str | None, "problems": [{"kind",
    "message", "changes", "headline", "notes"}]}``: a malformed directory or
    broken snapshot chain, a DDL step missing a target dialect's rendering, a
    model change no migration records (whose ``changes`` are the change
    summary's entries, ``headline`` its message without the summary and notes
    it quotes, and ``notes`` those notes; ``None`` and empty otherwise).
    """
    ...

def _step_file_role(name: str) -> str:
    """What a step file's name says it is, by the directory reader's own parse.

    Returns JSON ``{"kind": "ddl" | "data" | "portable_sql", "direction":
    "up" | "down", "dialect": "postgres" | "sqlite" | "portable"}``; raises
    ``ValueError`` for a name that is not a step file's (``ir.json`` included).
    """
    ...

def _read_migrations_dir(
    directory: str, replacing: str | None = None, range_from: str | None = None
) -> str:
    """Read and verify a migrations directory; returns the JSON of its migrations.

    ``{"path", "migrations": [{"number", "name", "dir", "steps": [{"ordinal",
    "name", "kind" ("ddl" | "data" | "portable_sql"), "files": {<step
    dialect>: {"up", "down", "up_checksum", "headers"}}}], "replaces":
    [<witness entry>], "snapshot": {"checksum", "parent_checksum",
    "replaces", "ir"}}]}``. ``replaces`` is a squash's witness (ADR-0056),
    ``[]`` for any other migration; a witness entry is ``{"migration":
    "NNNN_<name>", "snapshot_checksum": <96 hex>, "steps": [<ordinal>, ...],
    "replaces": [<witness entry>, ...]}``. A step dialect is
    ``"postgres"``, ``"sqlite"`` or ``"portable"`` (an unsuffixed file, or a
    data step, serving every dialect); ``headers`` has ``no_transaction``,
    ``foreign_keys_off``, ``destructive``, ``data_dependent``,
    ``not_applicable`` and ``nothing_to_reverse`` / ``irreversible`` (a
    reason or ``None``). Checksums are SHA-384 in lowercase hex.

    Raises ``ValueError`` naming the problem and its fix (a duplicate or
    missing number, a broken chain, an unparseable header, ...). A directory
    that does not exist holds no migrations.

    With ``replacing`` (``ferro migrate new --replace``: ``NNNN_<name>``, or
    ``NNNN`` when one migration carries the number), the directory without
    that migration, admitting the duplicate at its number only, plus the
    migration itself as the one entry of the list ``"replaced"``. Also raises
    for a target the directory does not hold, a bare number two migrations
    share, and a migration a later one chains from.

    With ``range_from`` (same target forms), the directory below that migration
    plus the range from it in chain order as ``"replaced"``, following snapshot
    links (it need not reach the head), ``"reaches_head"`` (bool),
    ``"off_range"`` (the later migrations the range leaves, each
    ``{"migration", "chains_from"}``: its ``NNNN_<name>`` and the
    ``NNNN_<name>`` its snapshot's parent link names, ``None`` when it names
    none) and
    ``"siblings"`` (the other ``NNNN_<name>`` migrations at the range's first
    number, never below it).
    Naming both ``replacing`` and ``range_from`` raises ``ValueError``.
    """
    ...

def _load_snapshot(ir_json: str) -> str:
    """Load one ``ir.json`` of any shipped ``ir_version``.

    Returns JSON ``{"checksum", "parent_checksum", "replaces", "ir"}``
    (checksums in hex; ``replaces`` the witness, ``[]`` when none).
    """
    ...

# -- the migration runner (ADR-0048) --------------------------------------------

async def _open_tracked(
    using: str | None,
    tracking_schema: str | None,
    directory: str,
    ddl_lock_timeout_s: float = 5.0,
) -> TrackedDatabase:
    """Open connection ``using``'s tracking tables (in ``tracking_schema``
    when set) and the migrations directory at ``directory``: one read of
    the records and one read of the directory, held. Creates nothing and
    takes no lock. Every SQL step a locked run executes waits for table
    locks under ``ddl_lock_timeout_s`` seconds (``0`` disables; ADR-0044)."""
    ...

class StepHandle:
    """One planned step, opaque: what Python may read of it, and the handle
    the locked run executes or records it by."""

    @property
    def migration(self) -> int: ...
    @property
    def migration_name(self) -> str: ...
    @property
    def step(self) -> int: ...
    @property
    def file(self) -> str:
        """The up file going up, the down file going down (a data step's own
        file either way)."""
        ...
    @property
    def path(self) -> str: ...
    @property
    def checksum(self) -> str:
        """SHA-384 of the file's bytes (a data step's loaded source is
        checked against it)."""
        ...
    @property
    def data(self) -> bool: ...
    @property
    def nothing_to_reverse(self) -> str | None: ...
    @property
    def edited(self) -> dict[str, Any] | None:
        """``{"recorded", "recorded_file"}`` for an accepted edit of an
        unfinished step (ADR-0030)."""
        ...
    @property
    def resumes(self) -> bool: ...
    @property
    def resume_cursor(self) -> str | None:
        """The chunked cursor this walk resumes from."""
        ...
    @property
    def rows_done(self) -> int | None: ...
    @property
    def standing(self) -> dict[str, Any] | None:
        """The step's record as it stands: going up its unfinished record,
        going down the record its down removes."""
        ...

class Plan:
    """A run's plan."""

    @property
    def steps(self) -> list[StepHandle]: ...
    @property
    def ahead(self) -> list[str]: ...
    @property
    def direction(self) -> str:
        """``"up"`` or ``"down"``."""
        ...

class BaselinePlan:
    """What ``ferro migrate baseline`` would record."""

    @property
    def target(self) -> str: ...
    @property
    def snapshot(self) -> dict[str, Any]: ...
    @property
    def recorded(self) -> list[str]: ...
    @property
    def data_steps(self) -> list[str]: ...
    @property
    def data_step_files(self) -> list[tuple[int, int, str]]: ...
    @property
    def steps(self) -> int: ...

class RerecordPlan:
    """What ``ferro migrate rerecord`` would change."""

    @property
    def migration(self) -> int: ...
    @property
    def step(self) -> int: ...
    @property
    def migration_name(self) -> str: ...
    @property
    def file(self) -> str: ...
    @property
    def path(self) -> str: ...
    @property
    def old_checksum(self) -> str: ...
    @property
    def new_checksum(self) -> str: ...
    @property
    def data(self) -> bool: ...

class TrackedDatabase:
    """A database's tracking tables and its migrations directory, each read
    once. Read-only; ``locked(...)`` is the one entry to a run's writes."""

    @property
    def dialect(self) -> str: ...
    @property
    def url(self) -> str:
        """The URL the connection was opened with, its secrets masked by ``***``."""
        ...
    @property
    def tracking_table(self) -> str: ...
    @property
    def records(self) -> list[dict[str, Any]]: ...
    @property
    def refusal(self) -> str | None:
        """The newer-format refusal every verb stops on."""
        ...
    @property
    def migrations(self) -> dict[str, Any]:
        """The held directory read; raises ``RunRefused`` when unreadable."""
        ...
    async def lock_held(self) -> bool: ...
    def status(
        self, order_keys: Any = None, *, lock_held: bool = False
    ) -> dict[str, Any]: ...
    async def plan(
        self,
        direction: dict[str, Any],
        *,
        allow_ahead: bool | Literal["expand-only"] = False,
        order_keys: Any = None,
        inheriting: Callable[[Path], str] | None = None,
    ) -> Plan:
        """A preview: its steps cannot be executed. With ``inheriting`` (a data
        step file's declared kind), planned as the run plans once it has
        inherited every squash whose witness the records hold (ADR-0056)."""
        ...
    def locked(
        self,
        timeout_s: float,
        on_wait: Callable[[str], object] | None = None,
        decides_classes: bool = True,
    ) -> LockScope:
        """The run lock, held for an ``async with`` block. With
        ``decides_classes`` false, a migration that does not regenerate leaves
        its records without a class and warns instead of refusing."""
        ...
    def _locked_unacquired_for_test(self) -> LockScope: ...

class LockScope:
    async def __aenter__(self) -> LockedDatabase: ...
    async def __aexit__(self, *exc: object) -> bool: ...

class LockedDatabase:
    """A run holding the run lock: every write verifies the lock first."""

    @property
    def dialect(self) -> str: ...
    @property
    def url(self) -> str:
        """The URL the connection was opened with, its secrets masked by ``***``."""
        ...
    @property
    def tracking_table(self) -> str: ...
    @property
    def records(self) -> list[dict[str, Any]]: ...
    @property
    def refusal(self) -> str | None: ...
    @property
    def class_warnings(self) -> list[str]: ...
    @property
    def migrations(self) -> dict[str, Any]: ...
    async def lock_held(self) -> bool: ...
    def status(
        self, order_keys: Any = None, *, lock_held: bool = False
    ) -> dict[str, Any]: ...
    async def plan(
        self,
        direction: dict[str, Any],
        *,
        allow_ahead: bool | Literal["expand-only"] = False,
        order_keys: Any = None,
    ) -> Plan: ...
    async def inherit(
        self, declared_kind: Callable[[Path], str]
    ) -> list[dict[str, Any]]:
        """Inherit every squash whose witness the records hold, in one
        transaction, running nothing (ADR-0056); ``[{"squash", "replaced"}]``.
        ``declared_kind(path)`` is an inherited data step's ``atomic`` /
        ``chunked``. A squash whose whole witness a baseline recorded is
        inherited with origin ``baseline``. Raises ``RunRefused``
        (``partial_witness``) on a squash the records hold part of, and
        (``mixed_witness``) on one part baselined and part run, writing
        nothing."""
        ...
    async def execute(
        self, step: StepHandle, on_attempt: Callable[[str], object] | None = None
    ) -> dict[str, Any]:
        """Run a SQL step from the held bytes; ``{"ok", "ms", "error", "hint",
        "message"}``."""
        ...
    async def start(self, step: StepHandle, kind: str) -> None: ...
    async def advance(
        self, step: StepHandle, cursor: str | None, rows_done: int, tx: RouteHandle
    ) -> None: ...
    async def finish(
        self,
        step: StepHandle,
        ms: int,
        tx: RouteHandle | None = None,
        *,
        cursor: str | None = None,
        rows_done: int | None = None,
    ) -> None: ...
    async def fail(
        self,
        step: StepHandle,
        ms: int,
        error: str,
        cursor: str | None = None,
        rows_done: int | None = None,
    ) -> None: ...
    async def advance_revert(
        self, step: StepHandle, cursor: str | None, rows_done: int, tx: RouteHandle
    ) -> None: ...
    async def fail_revert(
        self, step: StepHandle, error: str, cursor: str | None, rows_done: int
    ) -> None: ...
    async def remove(self, step: StepHandle, tx: RouteHandle) -> None: ...
    def plan_baseline(self, target: str | None = None) -> BaselinePlan: ...
    async def write_baseline(
        self,
        plan: BaselinePlan,
        data_kinds: dict[tuple[int, int], str] | None = None,
    ) -> None: ...
    async def remove_baseline(self) -> list[tuple[int, int]]: ...
    def plan_rerecord(
        self, target: str, mode: str, order_keys: Any = None
    ) -> RerecordPlan: ...
    async def rerecord(self, action: RerecordPlan, kind: str | None = None) -> None: ...
    async def _close_lock_connection_for_test(self) -> None: ...
    def _fail_next_refresh_for_test(self) -> None: ...

async def _tracking_tables_for(using: str | None, schema: str | None = None) -> str:
    """JSON list of the tracking tables governing ``schema``."""
    ...

def _allow_ahead(value: object) -> bool | Literal["expand-only"]:
    """``value`` when it is ``False``, ``True`` or ``"expand-only"``; the one
    parse of ``allow_ahead`` (ADR-0054). Raises ``TypeError`` naming the
    three otherwise."""
    ...

async def _disconnect(name: str) -> None:
    """Close and forget one named, non-default connection."""
    ...

async def _live_schema_ir(
    using: str | None,
    declared_json: str,
    extra_tables_json: str | None = None,
) -> tuple[str, str]:
    """Read the database behind connection ``using``, planned against
    ``declared_json`` (a schema IR envelope), into the planner's input.

    The tables read are the reconciliation pass's (ADR-0047): every declared
    table that is live, the old table of every live
    ``__ferro_renamed_from__`` hint (ADR-0032), and every live table in
    ``extra_tables_json`` (a JSON list of names; the Alembic bridge's
    dropped tables). A live table is a base table — never a view, never
    SQLite's own ``sqlite_*`` tables.

    Returns ``(ir_json, facts_json)``: a ``schema`` IR envelope with one model
    per table read and the live facts the IR cannot carry — CHECK and policy
    bodies as the catalog prints them, validity flags, enum labels, and each
    generated column (``generated``: its column, whether it is stored, the
    catalog's expression and, on Postgres, the ``printed`` pair of the
    declared rendering and the catalog's reprint as one read-only
    ``EXPLAIN`` printed them, ADR-0060).

    Raises ``ferro.exceptions.OperationalError`` (sqlstate ``42501``) naming
    ``GRANT SELECT ON "<table>" TO <role>`` when the role cannot read a
    Postgres table it compares.
    """
    ...

async def _live_table_checks_for_test(
    table: str, using: str | None = None
) -> list[dict[str, object]]:
    """Test-only: read live CHECK constraints on ``table`` from the connected engine.

    Each dict has keys ``name``, ``definition``, and ``ferro_owned``.
    """
    ...

async def _live_row_security_for_test(
    table: str, using: str | None = None
) -> dict[str, object]:
    """Test-only: read ``table``'s live row-security state from the engine.

    Returns ``{"enabled": bool, "forced": bool, "policies": [...]}``; each
    policy dict has ``name``, ``command``, ``restrictive``, ``using``,
    ``with_check`` (the catalog's own ``pg_get_expr`` text), ``roles``
    (``pg_policy.polroles`` resolved to names, ``["public"]`` for the default)
    and ``ferro_owned``.
    """
    ...

async def fetch_filtered(
    cls: object,
    query_ir_json: str,
    route: RouteHandle,
    record_cls: type | None = None,
    hop_classes: dict[str, type] | None = None,
    *,
    secret_values: Iterable[object] = ...,
    for_update: bool = False,
    no_key_update: bool = False,
) -> list[Any]: ...
async def count_filtered(
    name: str,
    query_ir_json: str,
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
    operation: Literal["count", "exists"] = "count",
) -> int: ...
async def save_record(
    name: str,
    data: dict[str, Any],
    route: RouteHandle,
    mode: str = "insert",
    *,
    secret_values: Iterable[object] = ...,
) -> dict[str, Any]: ...
async def update_record(
    name: str,
    data: dict[str, Any],
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
) -> tuple[int, dict[str, Any]]: ...
async def save_bulk_records(
    name: str,
    rows: list[dict[str, Any]],
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
) -> int: ...
async def delete_record(
    name: str,
    pk_val: str,
    route: RouteHandle,
) -> bool: ...
async def delete_filtered(
    name: str,
    query_ir_json: str,
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
) -> int: ...
async def delete_reading_relations(
    name: str,
    query_ir_json: str,
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
) -> int: ...
async def update_filtered(
    name: str,
    query_ir_json: str,
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
) -> int: ...

RenderedParts = tuple[str, tuple[object, ...], tuple[bool, ...], str]
"""A rendering entry's answer: the SQL, the parameters (`None` where
masked), the mask (`True` where the parameter is a secret) and the dialect."""

async def render_fetch(
    cls: object,
    query_ir_json: str,
    route: RouteHandle,
    record_cls: type | None = None,
    hop_classes: dict[str, type] | None = None,
    *,
    secret_values: Iterable[object] = ...,
    for_update: bool = False,
    no_key_update: bool = False,
) -> RenderedParts: ...
async def render_count(
    name: str,
    query_ir_json: str,
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
    operation: Literal["count", "exists"] = "count",
) -> RenderedParts: ...
async def render_update(
    name: str,
    query_ir_json: str,
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
) -> RenderedParts: ...
async def render_delete(
    name: str,
    query_ir_json: str,
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
) -> RenderedParts: ...
async def add_m2m_links(
    join_table: str,
    source_col: str,
    target_col: str,
    source_id: Any,
    target_ids: list[Any],
    route: RouteHandle,
    *,
    skip_linked: bool = False,
) -> None: ...
async def remove_m2m_links(
    join_table: str,
    source_col: str,
    target_col: str,
    source_id: Any,
    target_ids: list[Any],
    route: RouteHandle,
) -> None: ...
async def clear_m2m_links(
    join_table: str,
    source_col: str,
    source_id: Any,
    route: RouteHandle,
) -> None: ...
async def begin_transaction(route: RouteHandle, immediate: bool = False) -> str: ...
def refuse_deferred_write_root(route: RouteHandle, what: str, risk: str) -> None: ...
async def commit_transaction(tx_id: str, session_id: Optional[str] = None) -> None: ...
def transaction_connection_name(
    tx_id: str, session_id: Optional[str] = None
) -> str: ...
async def rollback_transaction(
    tx_id: str, session_id: Optional[str] = None
) -> None: ...
def open_session(
    using: Optional[str] = None,
    settings: Optional[list[tuple[str, str]]] = None,
    declared: Optional[list[tuple[str, str]]] = None,
) -> tuple[str, str]: ...
def close_session(session_id: str, connection_name: str) -> Awaitable[None] | None: ...
async def set_session_config(
    session_id: str,
    connection_name: str,
    key: str,
    value: str,
) -> tuple[int, list[tuple[str, str]]]: ...
def session_settings_snapshot(
    session_id: str,
) -> tuple[int, list[tuple[str, str]]] | None: ...
async def raw_execute(
    sql: str,
    args: list[Any],
    route: RouteHandle,
    autocommit: bool = False,
    *,
    secret_values: Iterable[object] = ...,
) -> int: ...
async def raw_fetch_all(
    sql: str,
    args: list[Any],
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
) -> list[dict[str, Any]]: ...
async def raw_fetch_one(
    sql: str,
    args: list[Any],
    route: RouteHandle,
    *,
    secret_values: Iterable[object] = ...,
) -> dict[str, Any] | None: ...
def register_instance(
    name: str,
    pk: str,
    obj: object,
    route: RouteHandle,
) -> None: ...
def evict_instance(name: str, pk: str, route: RouteHandle) -> None: ...
def unloaded_instance[M](
    cls: type[M],
    pk: object,
    relation: tuple[str, str],
    route: RouteHandle | None = None,
) -> M: ...
def prune_stale_relations(instance: object) -> None: ...
def identity_map_stats(session_id: str | None = None) -> tuple[int, int]:
    """The session identity map's entries, live and dead, and the sweeps it has run.

    A test diagnostic. `(0, 0)` with no session.
    """
    ...

def reset_engine() -> None: ...
def set_default_connection(name: str) -> None: ...
def connection_backend(using: str | None = None) -> str | None: ...
def clear_registry() -> None: ...
def version() -> str: ...
def _max_lock_timeout_s() -> float:
    """The longest run lock wait any entry point accepts, in seconds: one year."""
    ...

def _max_ddl_lock_timeout_s() -> float:
    """The longest DDL lock timeout any entry point accepts, in seconds."""
    ...

def _install_registration(payload_json: str, fingerprint: str) -> bool: ...
def _bulk_install_count_for_test() -> int: ...
def _rust_model_registry_count_for_test() -> int: ...
def _clear_schema_ir_modelset_for_test() -> None: ...
def _verify_hydration_abi_for_test(cls: type) -> None: ...
def _report_server_version_for_test(version_num: int | None) -> None: ...
def _delay_next_settings_redelivery_for_test(ms: int) -> None: ...
def _delay_next_set_config_delivery_for_test(ms: int) -> None: ...
def _delay_next_transaction_registration_for_test(ms: int) -> None: ...

# The value function table (JSON list of {name, signatures}); `ferro.fn` is
# pinned to its names.
def _value_function_table() -> str: ...

# The one typing of a value expression (JSON tree, JSON list of SchemaIR
# columns) -> (family, nullable); raises TypeError naming the fix.
def _value_expr_type(tree_json: str, columns_json: str) -> tuple[str, bool]: ...
def _value_expr_failing_step(tree_json: str, columns_json: str) -> str | None: ...

# The value family of one SchemaIR column (JSON), or None.
def _value_column_family(column_ir_json: str) -> str | None: ...

# Every (family, Python annotation) pair, in table order.
def _value_family_annotations() -> list[tuple[str, str]]: ...

# Whether a value of family `argument` fits a parameter of `parameter`.
def _value_family_fits(argument: str, parameter: str) -> bool: ...

# Every column a value expression (JSON tree) reads, sorted.
def _value_expr_columns(tree_json: str) -> list[str]: ...

# The refusal of a generated column's Postgres storage (JSON column IR), or None.
def _generated_storage_refusal(column_ir_json: str) -> str | None: ...

# Single-sourced DDL artifact-name builders (ferro-ddl-lowering; AGENTS.md § I-1).
# All apply the 63-char truncation guards; Python must not re-implement them.
def _ddl_single_index_name(table: str, column: str) -> str: ...
def _ddl_single_unique_name(table: str, column: str) -> str: ...
def _ddl_composite_index_name(table: str, columns: list[str]) -> str: ...
def _ddl_composite_unique_name(table: str, columns: list[str]) -> str: ...
def _ddl_check_constraint_name(table: str, column: str) -> str: ...
def _ddl_table_check_constraint_name(table: str, suffix: str) -> str: ...
def _ddl_fk_name(table: str, column: str, to_table: str) -> str: ...
def _declared_index(
    ir_json: str, table: str, name: str
) -> tuple[list[str], bool] | None:
    """The ``(columns, unique)`` of the standalone index ``name`` the schema
    envelope ``ir_json`` holds on ``table`` (``ferro_migrate::declared_index``,
    the reading every emitter shares), or ``None``. ``ValueError`` when
    ``ir_json`` is not a schema envelope."""
    ...

def _resolve_storage_type(column_ir_json: str, dialect: str) -> str:
    """Resolve one SchemaIR column's storage decision via ferro-ddl-lowering.

    Returns JSON: ``{"kind": "scalar", "token": "<db_type token>"}`` or
    ``{"kind": "pg_enum", "name": "<type name>", "labels": [...]}``.
    Unknown logical types raise ``RuntimeError`` (never a silent varchar).
    """
    ...

def _render_check_body(column: str, values: list[str]) -> str:
    """The shared db_check CHECK body, byte-identical to the Rust emitters."""
    ...

def _render_table_check_body(
    predicate_json: str, dialect: str = "postgres", columns_json: str = "[]"
) -> str:
    """The shared table-check CHECK body on ``dialect``, over the table's
    columns ``columns_json`` (schema IR columns), byte-identical to the Rust
    emitters. Raises ``ValueError`` for a call of an unknown function."""
    ...

def _render_generated_expression(model_json: str, column: str, dialect: str) -> str:
    """The expression ``column`` of the model ``model_json`` (one schema IR
    model) is generated by, as ``GENERATED ALWAYS AS (…)`` writes it on
    ``dialect`` (``"postgres"`` or ``"sqlite"``): the bridge's ``sa.Computed``
    text. Raises ``ValueError`` for a plain column."""
    ...

def _render_sqlite_generated_guard(
    model_json: str, column: str
) -> tuple[str, str] | None:
    """The SQLite range guard of generated column ``column`` of the model
    ``model_json`` (one schema IR model), as ``(name, body)``: the
    ``CONSTRAINT "<name>" CHECK (<body>)`` every SQLite ``CREATE TABLE``
    writes after the column's ``STORED``. ``None`` when nothing in the
    expression can overflow. Raises ``ValueError`` for a plain column."""
    ...

def _tracking_table_names() -> tuple[str, str]:
    """The tracking tables' names: ``("_ferro_migrations",
    "_ferro_migrations_format")``."""
    ...

def _ddl_row_policy_name(table: str, name: str) -> str:
    """Canonical row-policy name (``rls_<table>_<name>``), 63-char guarded."""
    ...

def _rls_command_matrix() -> str:
    """Every row-policy command and the clauses Postgres accepts for it.

    Returns JSON: ``[{"command": "all", "using": true, "with_check": true}, …]``.
    ``ferro.rowsecurity`` reads this at import instead of keeping its own copy,
    so the command allowlist and the USING / WITH CHECK rules are decided in
    ``ferro-ddl-lowering`` alone (I-1) — the same decision the renderer filters
    clauses with.
    """
    ...

def _rls_shorthand_cast(column_ir_json: str) -> str:
    """The column/setting shorthand's cast decision for one IR column.

    Returns JSON: ``{"supported": true, "cast": "uuid" | null}`` for a column
    the shorthand can render (``null`` = the column already stores text, so no
    cast), or ``{"supported": false, "reason": "..."}``. The emitters render
    with the same decision, so class definition fails for exactly the columns
    DDL would fail for (I-1).
    """
    ...

def _normalize_row_policy_expr(expr: str) -> str:
    """One row-policy expression through ferro's canonical normalizer (#413).

    Both ferro's rendered body and the catalog's ``pg_get_expr`` text go
    through this one function; equal output means the same predicate.
    """
    ...

def _row_policy_command_from_catalog_code(code: str) -> str | None:
    """Decode one ``pg_policy.polcmd`` code into ferro's command vocabulary.

    ``None`` for a code ferro does not recognize. The Alembic autogenerate
    comparator's own ``pg_policy`` introspection uses this to build the
    ``LiveRowPolicy`` payload the planner's live facts carry —
    the same decode ``src/introspect.rs``'s ``live_table_row_security`` uses
    (AGENTS.md § I-1).
    """
    ...

def _is_ferro_row_policy_name(name: str) -> bool:
    """Whether a live policy name follows ferro's ``rls_`` ownership prefix."""
    ...

# --- #521: connect() guard ---

def _default_connection_name() -> str | None:
    """The default connection's name, or ``None`` when there is none."""
    ...
