"""U5: cross-emitter parity for every canonical db_type token.

For every ``(canonical_token, dialect)`` pair, the Alembic-rendered CREATE TABLE
SQL and the Rust-emitter-rendered CREATE TABLE SQL must agree on the column's
SQL type keyword. For closed-domain combos with ``db_check=True``, the
``ck_<table>_<col>`` constraint name must match byte-for-byte.

If this test fails, one emitter has drifted from the other. See AGENTS.md I-1
and ``docs/solutions/patterns/cross-emitter-ddl-parity.md``.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from enum import IntEnum, StrEnum
from typing import Annotated
from uuid import UUID

import pytest
import sqlalchemy as sa
from pydantic import (
    Base64Bytes,
    Base64Encoder,
    Base64Str,
    Base64UrlBytes,
    BaseModel,
    EncodedBytes,
    SecretBytes,
    SecretStr,
)
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateTable

from ferro import Field, Model, clear_registry, reset_engine
from ferro.base import FerroField
from ferro._core import _render_create_table_sql_for_test
from ferro.columns import build_column_specs
from ferro.ir.compiler import compile_schema_ir_payload
from ferro.migrations import get_metadata


def _render_create_table_via_ir(
    name: str, model_cls: type[Model], dialect_name: str
) -> tuple[str, list[str], list[str]]:
    """Compile ``model_cls`` to a SchemaIR payload and render the runtime CREATE
    TABLE through the shared emitter (the same path the runtime uses).
    Returns ``(create_sql, post_create_sqls, pre_create_sqls)``."""
    specs = build_column_specs(model_cls)
    payload = compile_schema_ir_payload(
        name, list(specs.values()), table_name=name.lower()
    )
    return _render_create_table_sql_for_test(name, json.dumps(payload), dialect_name)


@pytest.fixture(autouse=True)
def cleanup():
    from ferro.registry import REGISTRY

    REGISTRY.reset_for_test()
    reset_engine()
    clear_registry()
    yield
    REGISTRY.reset_for_test()
    reset_engine()
    clear_registry()


# ---------------------------------------------------------------------------
# Token catalog: (token, python_annotation, expected_keywords_per_dialect)
# Keywords are the case-insensitive substrings that must appear in BOTH the
# Alembic-compiled SQL and the Rust-emitted SQL for the named column.
# ---------------------------------------------------------------------------


class _Format(StrEnum):
    PDF = "pdf"
    JSON = "json"


class _Priority(IntEnum):
    LOW = 1
    HIGH = 2


class _Payment(BaseModel):
    currency: str
    amount: int


_TOKEN_CASES = [
    pytest.param("text", str, {"postgres": "TEXT", "sqlite": "TEXT"}, id="text-str"),
    pytest.param(
        "text", _Format, {"postgres": "TEXT", "sqlite": "TEXT"}, id="text-strenum"
    ),
    pytest.param(
        "varchar(255)",
        str,
        {"postgres": "VARCHAR(255)", "sqlite": "VARCHAR(255)"},
        id="varchar-255",
    ),
    pytest.param("int", int, {"postgres": "INTEGER", "sqlite": "INTEGER"}, id="int"),
    pytest.param(
        "smallint",
        int,
        {"postgres": "SMALLINT", "sqlite": "SMALLINT"},
        id="smallint",
    ),
    pytest.param(
        "bigint",
        int,
        {"postgres": "BIGINT", "sqlite": "BIGINT"},
        id="bigint",
    ),
    pytest.param("uuid", UUID, {"postgres": "UUID", "sqlite": "CHAR(32)"}, id="uuid"),
    pytest.param(
        "timestamp",
        dt.datetime,
        {"postgres": "TIMESTAMP", "sqlite": "DATETIME"},
        id="timestamp",
    ),
    pytest.param(
        "timestamptz",
        dt.datetime,
        {"postgres": "TIMESTAMP WITH TIME ZONE", "sqlite": "DATETIME"},
        id="timestamptz",
    ),
    pytest.param("date", dt.date, {"postgres": "DATE", "sqlite": "DATE"}, id="date"),
    pytest.param("time", dt.time, {"postgres": "TIME", "sqlite": "TIME"}, id="time"),
    # ADR-0004: jsonb renders JSONB on Postgres and lowers to JSON on SQLite;
    # explicit json is the symmetric partner (both emitters, both dialects).
    pytest.param(
        "jsonb", dict, {"postgres": "JSONB", "sqlite": "JSON"}, id="jsonb-dict"
    ),
    pytest.param("json", dict, {"postgres": "JSON", "sqlite": "JSON"}, id="json-dict"),
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_COL_RE_TEMPLATE = r'"?{col}"?\s+([A-Z][A-Z0-9_()\s]*?)(?:\s+(?:NOT\s+NULL|NULL|PRIMARY|DEFAULT|UNIQUE|REFERENCES|\)|,)|\s*,)'


def _extract_col_type(sql: str, col_name: str) -> str:
    """Pull the column-type substring for ``col_name`` out of a CREATE TABLE.

    Returns the uppercased type text up to the first trailing column attribute
    (NOT NULL, comma, closing paren, etc.). Whitespace is normalized.
    """
    pattern = re.compile(
        _COL_RE_TEMPLATE.format(col=re.escape(col_name)), re.IGNORECASE
    )
    match = pattern.search(sql)
    if match is None:
        raise AssertionError(f"Column {col_name!r} not found in SQL fragment:\n{sql}")
    return " ".join(match.group(1).upper().split())


def _render_alembic_sql(model_cls: type[Model], dialect_name: str) -> str:
    metadata = get_metadata()
    table = metadata.tables[model_cls.__name__.lower()]
    dialect = postgresql.dialect() if dialect_name == "postgres" else sqlite.dialect()
    return str(CreateTable(table).compile(dialect=dialect))


def _render_rust_sql(model_cls: type[Model], dialect_name: str) -> str:
    table_sql, _, _ = _render_create_table_via_ir(
        model_cls.__name__, model_cls, dialect_name
    )
    return table_sql


# ---------------------------------------------------------------------------
# Parity tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dialect", ["postgres", "sqlite"])
@pytest.mark.parametrize("token,annotation,expected", _TOKEN_CASES)
def test_column_type_parity_across_emitters(
    token: str, annotation: type, expected: dict[str, str], dialect: str
):
    """Both emitters render the same SQL keyword for every canonical token."""

    # Dynamically build a one-column model with the given annotation + db_type.
    namespace = {
        "__annotations__": {"id": int | None, "x": annotation},
        "id": Field(default=None, primary_key=True),
        "x": Field(db_type=token),
    }
    Model_x = type("ParityModel", (Model,), namespace)

    alembic_sql = _render_alembic_sql(Model_x, dialect)
    rust_sql = _render_rust_sql(Model_x, dialect)

    alembic_type = _extract_col_type(alembic_sql, "x")
    rust_type = _extract_col_type(rust_sql, "x")

    expected_keyword = expected[dialect]
    assert expected_keyword in alembic_type, (
        f"Alembic ({dialect}) missing {expected_keyword!r} for db_type={token!r}; "
        f"got {alembic_type!r}\nFull SQL: {alembic_sql}"
    )
    assert expected_keyword in rust_type, (
        f"Rust ({dialect}) missing {expected_keyword!r} for db_type={token!r}; "
        f"got {rust_type!r}\nFull SQL: {rust_sql}"
    )


# ---------------------------------------------------------------------------
# FF-B B2: derived-type parity — fields with NO db_type lower through the one
# decision table (`resolve_column_storage`); both emitters must agree on the
# rendered type keyword per dialect. Cases where the two emitters use
# storage-equivalent but differently-spelled types (bool/decimal on some
# dialects, datetime/uuid on SQLite's *_text declared types) are covered by
# the reflection-based sentinel in test_cross_emitter_parity.py instead.
# ---------------------------------------------------------------------------


class TicketStatus(StrEnum):
    DRAFT = "draft"
    ARCHIVED = "archived"


_DERIVED_CASES = [
    pytest.param(str, {"postgres": "VARCHAR", "sqlite": "VARCHAR"}, id="derived-str"),
    pytest.param(int, {"postgres": "INTEGER", "sqlite": "INTEGER"}, id="derived-int"),
    pytest.param(
        float,
        {"postgres": "DOUBLE PRECISION", "sqlite": "DOUBLE"},
        id="derived-float",
    ),
    pytest.param(
        dt.datetime,
        {"postgres": "TIMESTAMP WITH TIME ZONE"},
        id="derived-datetime-pg",
    ),
    pytest.param(dt.date, {"postgres": "DATE", "sqlite": "DATE"}, id="derived-date"),
    pytest.param(dt.time, {"postgres": "TIME", "sqlite": "TIME"}, id="derived-time"),
    pytest.param(UUID, {"postgres": "UUID"}, id="derived-uuid-pg"),
    pytest.param(bytes, {"postgres": "BYTEA", "sqlite": "BLOB"}, id="derived-bytes"),
    # A secret type stores its raw value as the type it wraps (#760).
    pytest.param(
        SecretStr, {"postgres": "VARCHAR", "sqlite": "VARCHAR"}, id="derived-secret-str"
    ),
    pytest.param(
        SecretBytes, {"postgres": "BYTEA", "sqlite": "BLOB"}, id="derived-secret-bytes"
    ),
    pytest.param(
        SecretBytes | None,
        {"postgres": "BYTEA", "sqlite": "BLOB"},
        id="derived-optional-secret-bytes",
    ),
    # An encoded field is stored as the text its encoder writes (#1065).
    pytest.param(
        Base64Bytes,
        {"postgres": "VARCHAR", "sqlite": "VARCHAR"},
        id="derived-base64-bytes",
    ),
    pytest.param(
        Base64UrlBytes,
        {"postgres": "VARCHAR", "sqlite": "VARCHAR"},
        id="derived-base64url-bytes",
    ),
    pytest.param(
        Annotated[bytes, EncodedBytes(encoder=Base64Encoder)],
        {"postgres": "VARCHAR", "sqlite": "VARCHAR"},
        id="derived-encoded-bytes",
    ),
    pytest.param(
        Base64Bytes | None,
        {"postgres": "VARCHAR", "sqlite": "VARCHAR"},
        id="derived-optional-base64-bytes",
    ),
    pytest.param(
        Base64Str, {"postgres": "VARCHAR", "sqlite": "VARCHAR"}, id="derived-base64-str"
    ),
    # Default flip (ADR-0005): derived json-family storage is JSONB on
    # Postgres; SQLite lowers to JSON either way.
    pytest.param(dict, {"postgres": "JSONB", "sqlite": "JSON"}, id="derived-json"),
    # sea-query renders `bool`, SA renders `BOOLEAN` — BOOL is the shared stem.
    pytest.param(bool, {"postgres": "BOOL"}, id="derived-bool-pg"),
    pytest.param(
        TicketStatus,
        {"postgres": "TICKETSTATUS", "sqlite": "VARCHAR(8)"},
        id="derived-enum",
    ),
]


@pytest.mark.parametrize("dialect", ["postgres", "sqlite"])
@pytest.mark.parametrize("annotation,expected", _DERIVED_CASES)
def test_derived_type_parity_across_emitters(
    annotation: type, expected: dict[str, str], dialect: str
):
    """Plain annotations (no db_type) lower identically through both emitters."""
    if dialect not in expected:
        pytest.skip(
            "storage-equivalent but differently-spelled on this dialect; "
            "covered by the reflection sentinel"
        )

    namespace = {
        "__annotations__": {"id": int | None, "x": annotation},
        "id": Field(default=None, primary_key=True),
    }
    Model_x = type("DerivedParityModel", (Model,), namespace)

    alembic_sql = _render_alembic_sql(Model_x, dialect)
    rust_sql = _render_rust_sql(Model_x, dialect)

    alembic_type = _extract_col_type(alembic_sql, "x")
    rust_type = _extract_col_type(rust_sql, "x")

    expected_keyword = expected[dialect]
    assert expected_keyword in alembic_type, (
        f"Alembic ({dialect}) missing {expected_keyword!r} for {annotation!r}; "
        f"got {alembic_type!r}\nFull SQL: {alembic_sql}"
    )
    assert expected_keyword in rust_type, (
        f"Rust ({dialect}) missing {expected_keyword!r} for {annotation!r}; "
        f"got {rust_type!r}\nFull SQL: {rust_sql}"
    )


def test_enum_native_type_created_before_table_on_postgres():
    """The Rust emitter pre-creates the native enum type (idempotent guard) and
    types the column as the enum, matching the bridge's sa.Enum name."""

    class Ticket(Model):
        id: int | None = Field(default=None, primary_key=True)
        status: TicketStatus

    create_sql, _, pre_create = _render_create_table_via_ir(
        "Ticket", Ticket, "postgres"
    )
    assert len(pre_create) == 1, pre_create
    assert "CREATE TYPE \"ticketstatus\" AS ENUM ('draft', 'archived')" in pre_create[0]
    assert "pg_type" in pre_create[0], "guard must be idempotent"
    assert '"status" ticketstatus' in create_sql, create_sql

    # Bridge side: named sa.Enum with the same type name.
    table = get_metadata().tables["ticket"]
    assert isinstance(table.c.status.type, sa.Enum)
    assert table.c.status.type.name == "ticketstatus"

    # SQLite: no pre-create, varchar(max label len) on the Rust side.
    create_sqlite, _, pre_sqlite = _render_create_table_via_ir(
        "Ticket", Ticket, "sqlite"
    )
    assert pre_sqlite == []
    assert '"status" varchar(8)' in create_sqlite, create_sqlite


# ---------------------------------------------------------------------------
# db_check constraint name parity (Postgres only -- SQLite elides db_check)
# ---------------------------------------------------------------------------


def test_db_check_constraint_name_parity_strenum():
    """AE2: ck_<table>_<col> is byte-identical between emitters."""

    class Doc(Model):
        id: int | None = Field(default=None, primary_key=True)
        format: _Format = Field(db_type="text", db_check=True)

    table = get_metadata().tables["doc"]
    sa_checks = [c for c in table.constraints if isinstance(c, sa.CheckConstraint)]
    assert len(sa_checks) == 1
    sa_name = sa_checks[0].name

    _, rust_post, _ = _render_create_table_via_ir("Doc", Doc, "postgres")
    assert any("ck_doc_format" in s for s in rust_post), (
        f"Rust emitter missing ck_doc_format in {rust_post!r}"
    )
    assert sa_name == "ck_doc_format" == "ck_doc_format"
    # Cross-emitter name parity
    assert any(sa_name in s for s in rust_post)


def test_db_check_constraint_name_parity_intenum():
    class Task(Model):
        id: int | None = Field(default=None, primary_key=True)
        priority: _Priority = Field(db_type="smallint", db_check=True)

    table = get_metadata().tables["task"]
    sa_checks = [c for c in table.constraints if isinstance(c, sa.CheckConstraint)]
    sa_name = sa_checks[0].name
    assert sa_name == "ck_task_priority"

    _, rust_post, _ = _render_create_table_via_ir("Task", Task, "postgres")
    assert any(sa_name in s for s in rust_post)


def test_db_check_elided_on_sqlite_in_both_emitters():
    """SQLite's ADD CONSTRAINT limitation: db_check is Postgres-only at runtime.

    The Alembic side will still attach a CheckConstraint to the SA Table (SA
    can render an inline CHECK for SQLite), but the Rust runtime emitter
    elides the ALTER TABLE entirely. This test pins the asymmetry so it
    doesn't regress silently.
    """

    class Doc(Model):
        id: int | None = Field(default=None, primary_key=True)
        format: _Format = Field(db_type="text", db_check=True)

    _, rust_post, _ = _render_create_table_via_ir("Doc", Doc, "sqlite")
    assert all("CONSTRAINT" not in s.upper() for s in rust_post)


# ---------------------------------------------------------------------------
# R13: a model with no db_type/db_check produces identical column-type output
# to the pre-feature baseline (this is the regression guard against the new
# branches accidentally rerouting default models).
# ---------------------------------------------------------------------------


def test_no_db_type_keeps_default_emitter_behavior():
    class Counter(Model):
        id: int | None = Field(default=None, primary_key=True)
        value: int

    alembic_sql = _render_alembic_sql(Counter, "postgres")
    rust_sql = _render_rust_sql(Counter, "postgres")

    # Default int -> INTEGER on both sides, no BIGINT or SMALLINT leakage.
    assert "INTEGER" in _extract_col_type(alembic_sql, "value")
    assert "INTEGER" in _extract_col_type(rust_sql, "value")
    assert "BIGINT" not in _extract_col_type(rust_sql, "value")


# ---------------------------------------------------------------------------
# The generator (#538): a token through a generated ADD COLUMN.
# ---------------------------------------------------------------------------


def _modelset(annotation: type | None, token: str) -> dict:
    """The resolved modelset of ``ParityModel``, with ``x: annotation | None``
    under ``db_type=token`` unless ``annotation`` is None."""
    from ferro import ensure_resolved_modelset
    from ferro.registry import REGISTRY

    REGISTRY.reset_for_test()
    reset_engine()
    clear_registry()
    annotations: dict = {"id": int | None}
    namespace: dict = {"id": Field(default=None, primary_key=True)}
    if annotation is not None:
        annotations["x"] = annotation | None
        namespace["x"] = Field(default=None, db_type=token)
    type("ParityModel", (Model,), {"__annotations__": annotations, **namespace})
    return ensure_resolved_modelset()


@pytest.mark.parametrize("dialect", ["postgres", "sqlite"])
@pytest.mark.parametrize("token,annotation,expected", _TOKEN_CASES)
def test_a_generated_add_column_carries_the_pass_storage_for_every_token(
    token: str, annotation: type, expected: dict[str, str], dialect: str
):
    """``ferro migrate new`` adding a ``db_type`` column writes the very
    ``ALTER TABLE … ADD COLUMN`` the reconciliation pass runs for it: one
    decision (``resolve_column_storage``), one rendering (AGENTS.md § I-1)."""
    from ferro._core import _generate_migration, _plan_from_ir

    before = json.dumps(_modelset(None, token))
    after = json.dumps(_modelset(annotation, token))
    parent = json.loads(_generate_migration(None, before, [dialect]))["snapshot_json"]
    generated = json.loads(_generate_migration(parent, after, [dialect]))

    [step] = generated["steps"]
    up = step["renderings"][dialect]["up"]
    written = [s.strip() for s in up.split(";\n") if s.strip()]
    planned = json.loads(
        _plan_from_ir(before, after, dialect, '{"destructive": true}', True)
    )["operations"]
    assert written == [sql for op in planned for sql in op["statements"]]
    assert written[0].startswith('ALTER TABLE "paritymodel" ADD COLUMN "x" ')
    assert expected[dialect] in written[0].upper()


# ---------------------------------------------------------------------------
# Task 4 / issue #153: fail loud on unknown logical_type (regression pin).
#
# The Python SchemaIR compiler's `_logical_type` returns `"unknown"` only for
# unresolvable types. Rust's `canonical_from_schema_column` returns Err for any
# unrecognized logical_type, which is mapped to PyRuntimeError at the FFI
# boundary. This test pins that the live surface raises rather than silently
# falling back to varchar (the old #140 behaviour that was reversed).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dialect", ["postgres", "sqlite"])
def test_unknown_logical_type_raises_at_ffi_boundary(dialect: str):
    """An unknown logical_type with no db_type must raise, not silently degrade."""
    payload = {
        "dialect_agnostic": True,
        "models": [
            {
                "model_name": "Widget",
                "table_name": "widget",
                "columns": [
                    {
                        "name": "mystery",
                        "logical_type": "bogus",
                        "nullable": True,
                        "primary_key": False,
                        "autoincrement": False,
                        "unique": False,
                        "index": False,
                        "default": None,
                        "format": None,
                        "enum_values": None,
                        "enum_type_name": None,
                        "db_type": None,
                        "db_type_explicit": None,
                        "postgres_native_enum": False,
                    }
                ],
                "foreign_keys": [],
                "indexes": [],
                "uniques": [],
                "checks": [],
            }
        ],
    }
    with pytest.raises(RuntimeError):
        _render_create_table_sql_for_test("Widget", json.dumps(payload), dialect)


def test_jsonb_all_json_family_shapes_render_jsonb_on_postgres():
    """#262 AC1: dict, list[NestedModel], and nested-model fields — declared in
    the Annotated style — all render JSONB at the CREATE TABLE render seam."""

    class JsonbShapes(Model):
        id: Annotated[int | None, FerroField(primary_key=True)] = None
        payload: Annotated[dict, FerroField(db_type="jsonb")]
        entries: Annotated[list[_Payment], FerroField(db_type="jsonb")]
        detail: Annotated[_Payment, FerroField(db_type="jsonb")]

    rust_sql = _render_rust_sql(JsonbShapes, "postgres")
    for col in ("payload", "entries", "detail"):
        assert f'"{col}" jsonb' in rust_sql, (col, rust_sql)

    alembic_sql = _render_alembic_sql(JsonbShapes, "postgres")
    for col in ("payload", "entries", "detail"):
        assert "JSONB" in _extract_col_type(alembic_sql, col), (col, alembic_sql)

    # SQLite lowering holds for every shape in both emitters.
    rust_sqlite = _render_rust_sql(JsonbShapes, "sqlite")
    for col in ("payload", "entries", "detail"):
        assert f'"{col}" JSON' in rust_sqlite, (col, rust_sqlite)


def test_explicit_json_token_stays_plain_json_on_postgres():
    """db_type="json" is the opt-out from the JSONB default (ADR-0005).

    Pinned with exact equality: the parametrized substring assertions cannot
    tell JSON from JSONB ("JSON" in "JSONB" is True), so the opt-out gets its
    own exactness pin on both emitters.
    """
    namespace = {
        "__annotations__": {"id": int | None, "x": dict},
        "id": Field(default=None, primary_key=True),
        "x": Field(db_type="json"),
    }
    Model_x = type("JsonOptOutModel", (Model,), namespace)

    assert _extract_col_type(_render_rust_sql(Model_x, "postgres"), "x") == "JSON"
    assert _extract_col_type(_render_alembic_sql(Model_x, "postgres"), "x") == "JSON"


def test_derived_json_family_defaults_to_jsonb_exact_on_postgres():
    """Default flip (ADR-0005): a plain dict field with NO db_type stores as
    JSONB on Postgres — exact equality, both emitters."""
    namespace = {
        "__annotations__": {"id": int | None, "x": dict},
        "id": Field(default=None, primary_key=True),
    }
    Model_x = type("JsonbDefaultModel", (Model,), namespace)

    assert _extract_col_type(_render_rust_sql(Model_x, "postgres"), "x") == "JSONB"
    assert _extract_col_type(_render_alembic_sql(Model_x, "postgres"), "x") == "JSONB"
