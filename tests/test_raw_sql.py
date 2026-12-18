"""Integration tests for raw SQL execute / fetch_all / fetch_one."""

import pytest

from ferro import connect, engines

pytestmark = pytest.mark.backend_matrix


def _id_pk(db_url: str) -> str:
    """Return the auto-incrementing id PK column DDL for the active backend.

    SQLite implicitly auto-increments ``INTEGER PRIMARY KEY`` via rowid.
    Postgres needs an explicit sequence — we use ``GENERATED ALWAYS AS IDENTITY``
    which is SQL-standard and cleaner than ``SERIAL``.
    """
    if "postgres" in db_url:
        return "id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY"
    return "id INTEGER PRIMARY KEY"


def _ph(db_url: str, n: int = 1) -> str:
    """Return the Nth positional placeholder for the active backend."""
    return f"${n}" if "postgres" in db_url else "?"


@pytest.mark.asyncio
async def test_top_level_execute_outside_tx_creates_table(db_url):
    """T3.1: ferro.execute outside any tx runs on a one-off pool connection."""
    from ferro import execute

    await connect(db_url)
    async with engines.session():
        rows_affected = await execute(
            "CREATE TABLE t3_users (id INTEGER PRIMARY KEY, name TEXT)"
        )
        assert isinstance(rows_affected, int)


@pytest.mark.asyncio
async def test_top_level_execute_returns_rows_affected(db_url):
    """T3.2: execute returns an integer row count for DML."""
    from ferro import execute

    await connect(db_url)
    async with engines.session():
        await execute(f"CREATE TABLE t3b ({_id_pk(db_url)}, n INTEGER)")
        inserted = await execute("INSERT INTO t3b (n) VALUES (1), (2), (3)")
        assert inserted == 3


@pytest.mark.asyncio
async def test_empty_sql_raises_valueerror(db_url):
    """T3.4: empty / whitespace-only SQL is rejected before the FFI."""
    from ferro import execute

    await connect(db_url)
    async with engines.session():
        with pytest.raises(ValueError, match="non-empty"):
            await execute("")
        with pytest.raises(ValueError, match="non-empty"):
            await execute("   \n\t")


@pytest.mark.asyncio
async def test_unsupported_bind_type_raises_typeerror(db_url):
    """T3.5: passing a pathlib.Path raises TypeError with the type name."""
    import pathlib

    from ferro import execute

    await connect(db_url)
    async with engines.session():
        await execute(f"CREATE TABLE t3d ({_id_pk(db_url)}, p TEXT)")
        with pytest.raises(TypeError, match="PosixPath|Path"):
            await execute(
                f"INSERT INTO t3d (p) VALUES ({_ph(db_url)})",
                pathlib.Path("/tmp"),
            )


@pytest.mark.asyncio
async def test_top_level_execute_picks_up_active_tx_commit(db_url):
    """T4.1: top-level execute inside transaction() honors the ContextVar."""
    from ferro import execute, fetch_one, transaction

    await connect(db_url)
    async with engines.session():
        await execute(f"CREATE TABLE t4 ({_id_pk(db_url)}, n INTEGER)")

        async with transaction():
            await execute(f"INSERT INTO t4 (n) VALUES ({_ph(db_url)})", 1)
            await execute(f"INSERT INTO t4 (n) VALUES ({_ph(db_url)})", 2)

        row = await fetch_one("SELECT COUNT(*) AS c FROM t4")
        assert row is not None and row["c"] == 2


@pytest.mark.asyncio
async def test_top_level_execute_rolls_back_on_exception(db_url):
    """T4.2: top-level execute writes are rolled back if transaction() raises."""
    from ferro import execute, fetch_one, transaction

    await connect(db_url)
    async with engines.session():
        await execute(f"CREATE TABLE t4b ({_id_pk(db_url)}, n INTEGER)")

        with pytest.raises(RuntimeError, match="boom"):
            async with transaction():
                await execute(f"INSERT INTO t4b (n) VALUES ({_ph(db_url)})", 99)
                raise RuntimeError("boom")

        row = await fetch_one("SELECT COUNT(*) AS c FROM t4b")
        assert row is not None and row["c"] == 0


@pytest.mark.asyncio
async def test_tx_execute_runs_on_tx_connection(db_url):
    """T5.1: tx.execute writes are visible to tx.fetch_one before commit."""
    from ferro import execute, transaction

    await connect(db_url)
    async with engines.session():
        await execute(f"CREATE TABLE t5 ({_id_pk(db_url)}, n INTEGER)")

        async with transaction() as tx:
            await tx.execute(f"INSERT INTO t5 (n) VALUES ({_ph(db_url)})", 42)
            row = await tx.fetch_one("SELECT n FROM t5 ORDER BY id DESC LIMIT 1")
            assert row is not None and row["n"] == 42


@pytest.mark.asyncio
async def test_tx_handle_after_exit_raises(db_url):
    """T5.2: keeping the tx reference past async-with raises RuntimeError."""
    from ferro import execute, transaction

    await connect(db_url)
    async with engines.session():
        await execute("CREATE TABLE t5b (id INTEGER PRIMARY KEY)")

        captured = None
        async with transaction() as tx:
            captured = tx

        assert captured is not None
        with pytest.raises(RuntimeError, match="closed"):
            await captured.execute("SELECT 1")


@pytest.mark.asyncio
async def test_transaction_yields_transaction_handle(db_url):
    """T5.3: transaction() yields a Transaction instance."""
    from ferro import Transaction, transaction

    await connect(db_url)
    async with engines.session():
        async with transaction() as tx:
            assert isinstance(tx, Transaction)


@pytest.mark.asyncio
async def test_fetch_all_returns_list_of_dicts(db_url):
    """T6.1: column names become dict keys; values are primitives."""
    from ferro import execute, fetch_all

    await connect(db_url)
    async with engines.session():
        await execute(f"CREATE TABLE t6 ({_id_pk(db_url)}, name TEXT, n INTEGER)")
        p1 = _ph(db_url, 1)
        p2 = _ph(db_url, 2)
        await execute(f"INSERT INTO t6 (name, n) VALUES ({p1}, {p2})", "alice", 1)
        await execute(f"INSERT INTO t6 (name, n) VALUES ({p1}, {p2})", "bob", 2)

        rows = await fetch_all("SELECT name, n FROM t6 ORDER BY n")
        assert isinstance(rows, list)
        assert len(rows) == 2
        assert rows[0] == {"name": "alice", "n": 1}
        assert rows[1] == {"name": "bob", "n": 2}


@pytest.mark.asyncio
async def test_fetch_one_returns_none_when_empty(db_url):
    """T6.2: fetch_one on no-match query returns None."""
    from ferro import execute, fetch_one

    await connect(db_url)
    async with engines.session():
        await execute("CREATE TABLE t6b (id INTEGER PRIMARY KEY)")

        row = await fetch_one("SELECT id FROM t6b WHERE id = -1")
        assert row is None


@pytest.mark.asyncio
async def test_fetch_one_returns_first_row_when_multiple(db_url):
    """T6.3: fetch_one returns the first row when multiple match."""
    from ferro import execute, fetch_one

    await connect(db_url)
    async with engines.session():
        await execute(f"CREATE TABLE t6c ({_id_pk(db_url)}, n INTEGER)")
        p = _ph(db_url)
        await execute(f"INSERT INTO t6c (n) VALUES ({p})", 10)
        await execute(f"INSERT INTO t6c (n) VALUES ({p})", 20)

        row = await fetch_one("SELECT n FROM t6c ORDER BY n")
        assert row == {"n": 10}


@pytest.mark.asyncio
async def test_fetch_inside_tx_sees_uncommitted_writes(db_url):
    """T6.4: read-your-writes within a single transaction."""
    from ferro import execute, transaction

    await connect(db_url)
    async with engines.session():
        await execute(f"CREATE TABLE t6d ({_id_pk(db_url)}, n INTEGER)")

        async with transaction() as tx:
            await tx.execute(f"INSERT INTO t6d (n) VALUES ({_ph(db_url)})", 7)
            rows = await tx.fetch_all("SELECT n FROM t6d")
            assert rows == [{"n": 7}]


@pytest.mark.asyncio
async def test_marshal_uuid(db_url):
    """T7.1: uuid.UUID binds; on Postgres the SQL casts $N::uuid."""
    import uuid

    from ferro import execute, fetch_one

    await connect(db_url)
    async with engines.session():
        if "postgres" in db_url:
            await execute("CREATE TABLE t7a (id UUID PRIMARY KEY)")
            await execute("INSERT INTO t7a (id) VALUES ($1::uuid)", uuid.UUID(int=1))
            row = await fetch_one("SELECT id::text AS id FROM t7a")
        else:
            await execute("CREATE TABLE t7a (id TEXT PRIMARY KEY)")
            await execute("INSERT INTO t7a (id) VALUES (?)", uuid.UUID(int=1))
            row = await fetch_one("SELECT id FROM t7a")
        assert row is not None
        assert row["id"] == "00000000-0000-0000-0000-000000000001"


@pytest.mark.asyncio
async def test_marshal_datetime(db_url):
    """T7.2: datetime binds the text save() stores; Postgres uses ::timestamptz."""
    import datetime

    from ferro import execute, fetch_one

    await connect(db_url)
    async with engines.session():
        dt = datetime.datetime(2026, 4, 27, 20, 13, 45, tzinfo=datetime.timezone.utc)
        if "postgres" in db_url:
            await execute("CREATE TABLE t7b (id INTEGER PRIMARY KEY, ts TIMESTAMPTZ)")
            await execute("INSERT INTO t7b (id, ts) VALUES (1, $1::timestamptz)", dt)
            row = await fetch_one("SELECT ts::text AS ts FROM t7b")
        else:
            await execute("CREATE TABLE t7b (id INTEGER PRIMARY KEY, ts TEXT)")
            await execute("INSERT INTO t7b (id, ts) VALUES (1, ?)", dt)
            row = await fetch_one("SELECT ts FROM t7b")
        assert row is not None
        assert "2026-04-27" in str(row["ts"])


@pytest.mark.asyncio
async def test_marshal_date(db_url):
    """T7.3: date binds the text save() stores."""
    import datetime

    from ferro import execute, fetch_one

    await connect(db_url)
    async with engines.session():
        d = datetime.date(2026, 4, 27)
        if "postgres" in db_url:
            await execute("CREATE TABLE t7c (id INTEGER PRIMARY KEY, day DATE)")
            await execute("INSERT INTO t7c (id, day) VALUES (1, $1::date)", d)
            row = await fetch_one("SELECT day::text AS day FROM t7c")
        else:
            await execute("CREATE TABLE t7c (id INTEGER PRIMARY KEY, day TEXT)")
            await execute("INSERT INTO t7c (id, day) VALUES (1, ?)", d)
            row = await fetch_one("SELECT day FROM t7c")
        assert row is not None
        assert "2026-04-27" in str(row["day"])


@pytest.mark.asyncio
async def test_marshal_time(db_url):
    """T7.3b: time binds the text save() stores."""
    import datetime

    from ferro import execute, fetch_one

    await connect(db_url)
    async with engines.session():
        t = datetime.time(20, 13, 45)
        if "postgres" in db_url:
            await execute("CREATE TABLE t7c2 (id INTEGER PRIMARY KEY, t TIME)")
            await execute("INSERT INTO t7c2 (id, t) VALUES (1, $1::time)", t)
            row = await fetch_one("SELECT t::text AS t FROM t7c2")
        else:
            await execute("CREATE TABLE t7c2 (id INTEGER PRIMARY KEY, t TEXT)")
            await execute("INSERT INTO t7c2 (id, t) VALUES (1, ?)", t)
            row = await fetch_one("SELECT t FROM t7c2")
        assert row is not None
        assert "20:13:45" in str(row["t"])


@pytest.mark.asyncio
async def test_marshal_decimal(db_url):
    """T7.4: Decimal binds as string; Postgres uses ::numeric."""
    import decimal

    from ferro import execute, fetch_one

    await connect(db_url)
    async with engines.session():
        amt = decimal.Decimal("1234.5678")
        if "postgres" in db_url:
            await execute(
                "CREATE TABLE t7d (id INTEGER PRIMARY KEY, amt NUMERIC(10,4))"
            )
            await execute("INSERT INTO t7d (id, amt) VALUES (1, $1::numeric)", amt)
            row = await fetch_one("SELECT amt::text AS amt FROM t7d")
        else:
            await execute("CREATE TABLE t7d (id INTEGER PRIMARY KEY, amt TEXT)")
            await execute("INSERT INTO t7d (id, amt) VALUES (1, ?)", amt)
            row = await fetch_one("SELECT amt FROM t7d")
        assert row is not None
        assert "1234.5678" in str(row["amt"])


@pytest.mark.asyncio
async def test_marshal_enum_str(db_url):
    """T7.5: StrEnum unwraps to .value."""
    import enum

    from ferro import execute, fetch_one

    class Color(str, enum.Enum):
        RED = "red"
        BLUE = "blue"

    await connect(db_url)
    async with engines.session():
        await execute("CREATE TABLE t7e (id INTEGER PRIMARY KEY, c TEXT)")
        p = "$1" if "postgres" in db_url else "?"
        await execute(f"INSERT INTO t7e (id, c) VALUES (1, {p})", Color.RED)
        row = await fetch_one("SELECT c FROM t7e")
        assert row is not None and row["c"] == "red"


@pytest.mark.asyncio
async def test_marshal_enum_int(db_url):
    """T7.6: IntEnum unwraps to .value (int)."""
    import enum

    from ferro import execute, fetch_one

    class Priority(enum.IntEnum):
        LOW = 1
        HIGH = 9

    await connect(db_url)
    async with engines.session():
        await execute("CREATE TABLE t7f (id INTEGER PRIMARY KEY, p INTEGER)")
        p_ph = "$1" if "postgres" in db_url else "?"
        await execute(f"INSERT INTO t7f (id, p) VALUES (1, {p_ph})", Priority.HIGH)
        row = await fetch_one("SELECT p FROM t7f")
        assert row is not None and row["p"] == 9


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_marshal_dict_to_jsonb(db_url):
    """T7.7: dict binds as JSON string with $N::jsonb cast (Postgres-only)."""
    import json

    from ferro import execute, fetch_one

    await connect(db_url)
    async with engines.session():
        await execute("CREATE TABLE t7g (id INTEGER PRIMARY KEY, data JSONB)")
        payload = {"a": 1, "b": [2, 3]}
        await execute("INSERT INTO t7g (id, data) VALUES (1, $1::jsonb)", payload)
        row = await fetch_one("SELECT data::text AS data FROM t7g")
        assert row is not None
        assert json.loads(row["data"]) == payload


@pytest.mark.asyncio
async def test_a_json_column_reads_as_the_text_the_database_returns(db_url):
    """A json or jsonb column is the database's own text, not a reprint of it."""
    from ferro import execute, fetch_all, fetch_one

    postgres = "postgres" in db_url
    document = '{"big": 12345678901234567890123, "s": "naïve",   "a": [1,2]}'
    await connect(db_url)
    async with engines.session():
        json_types = ("JSONB", "JSON") if postgres else ("TEXT", "TEXT")
        await execute(
            "CREATE TABLE t7j (id INTEGER PRIMARY KEY, data {}, doc {})".format(
                *json_types
            )
        )
        await execute(f"INSERT INTO t7j VALUES (1, '{document}', '{document}')")
        row = await fetch_one("SELECT data, doc FROM t7j")
        rows = await fetch_all("SELECT data, doc FROM t7j")
        as_text = await fetch_one(
            "SELECT data::text AS data, doc::text AS doc FROM t7j"
            if postgres
            else "SELECT data, doc FROM t7j"
        )
    assert row is not None and as_text is not None
    assert rows == [row]
    assert row == as_text
    if not postgres:
        assert row == {"data": document, "doc": document}


@pytest.mark.asyncio
async def test_marshal_bool_before_int_order(db_url):
    """T7.8: True/False bind as bool, not 1/0 — guards the marshal-order trap."""
    from ferro import execute, fetch_all

    await connect(db_url)
    async with engines.session():
        if "postgres" in db_url:
            await execute("CREATE TABLE t7h (id INTEGER PRIMARY KEY, b BOOLEAN)")
            await execute("INSERT INTO t7h (id, b) VALUES (1, $1)", True)
            await execute("INSERT INTO t7h (id, b) VALUES (2, $1)", False)
        else:
            # SQLite stores booleans as integers, but the bind path must still type as bool.
            await execute("CREATE TABLE t7h (id INTEGER PRIMARY KEY, b INTEGER)")
            await execute("INSERT INTO t7h (id, b) VALUES (1, ?)", True)
            await execute("INSERT INTO t7h (id, b) VALUES (2, ?)", False)
        rows = await fetch_all("SELECT id, b FROM t7h ORDER BY id")
        assert len(rows) == 2
        # Truthiness check works on both 1/0 and True/False.
        assert bool(rows[0]["b"]) is True
        assert bool(rows[1]["b"]) is False


@pytest.mark.asyncio
async def test_invalid_sql_raises_operational_error_with_db_message(db_url):
    """T8.1: driver error text appears in the surfaced exception."""
    from ferro import OperationalError, execute

    await connect(db_url)
    async with engines.session():
        with pytest.raises(OperationalError, match="Raw SQL execute failed") as excinfo:
            await execute("THIS IS NOT VALID SQL")
        assert excinfo.value.driver_message is not None


@pytest.mark.asyncio
async def test_savepoint_rollback_preserves_outer_writes(db_url):
    """T8.2: nested transaction() rolls back only the inner savepoint."""
    from ferro import execute, fetch_all, transaction

    await connect(db_url)
    async with engines.session():
        await execute(f"CREATE TABLE t8 ({_id_pk(db_url)}, n INTEGER)")
        p = _ph(db_url)

        async with transaction() as outer:
            await outer.execute(f"INSERT INTO t8 (n) VALUES ({p})", 1)
            try:
                async with transaction() as inner:
                    await inner.execute(f"INSERT INTO t8 (n) VALUES ({p})", 2)
                    raise RuntimeError("inner-fail")
            except RuntimeError:
                pass
            rows = await outer.fetch_all("SELECT n FROM t8 ORDER BY n")
            assert rows == [{"n": 1}]

        final = await fetch_all("SELECT n FROM t8 ORDER BY n")
        assert final == [{"n": 1}]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_set_config_then_current_setting_inside_tx(db_url):
    """T9.1: motivating Blueberry/RLS use case from the issue verbatim.

    set_config(..., true) sets a session-local GUC; current_setting reads it back.
    Connection affinity inside transaction() is what makes this work — without
    it, set_config and current_setting would run on different pool connections
    and the value would be invisible.
    """
    from ferro import transaction

    await connect(db_url)
    async with engines.session():
        claims = '{"sub": "user-123", "role": "tenant_admin"}'

        async with transaction() as tx:
            await tx.execute(
                "select set_config('request.jwt.claims', $1, true)",
                claims,
            )
            row = await tx.fetch_one(
                "select current_setting('request.jwt.claims', true) as v"
            )
            assert row is not None
            assert row["v"] == claims


@pytest.mark.asyncio
async def test_raw_bind_matches_save_finds_saved_row(db_url, clean_registry):
    """A raw query binding a UTC datetime finds the row save() wrote."""
    from datetime import UTC, datetime
    from typing import Annotated

    from ferro import FerroField, Model, fetch_all

    class Message(Model):
        id: Annotated[int, FerroField(primary_key=True)]
        pinned_at: datetime
        body: str

    pinned_at = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await Message(id=2, pinned_at=pinned_at, body="hi").save()
        cast = "::timestamptz" if "postgres" in db_url else ""
        sql = f'SELECT id FROM "message" WHERE pinned_at = {_ph(db_url)}{cast}'
        assert await fetch_all(sql, pinned_at) == [{"id": 2}]


def test_raw_bind_matches_save_for_every_scalar():
    """A raw bind is the text save() stores, type by type."""
    from datetime import UTC, date, datetime, time, timedelta, timezone
    from decimal import Decimal
    from uuid import UUID

    from pydantic import BaseModel

    from ferro.raw import _marshal

    class Row(BaseModel):
        value: object

    plus_two = timezone(timedelta(hours=2))
    expected = [
        (datetime(2026, 3, 1, 15, 0, tzinfo=UTC), "2026-03-01T15:00:00Z"),
        (
            datetime(2026, 3, 1, 15, 0, 0, 123456, tzinfo=UTC),
            "2026-03-01T15:00:00.123456Z",
        ),
        (datetime(2026, 3, 1, 15, 0), "2026-03-01T15:00:00"),
        (datetime(2026, 3, 1, 15, 0, tzinfo=plus_two), "2026-03-01T15:00:00+02:00"),
        (date(2026, 3, 1), "2026-03-01"),
        (time(15, 0), "15:00:00"),
        (time(15, 0, tzinfo=UTC), "15:00:00Z"),
        (UUID(int=1), "00000000-0000-0000-0000-000000000001"),
        (Decimal("1.50"), "1.50"),
    ]
    for value, text in expected:
        assert _marshal(value) == text, value
        assert Row(value=value).model_dump(mode="json")["value"] == text, value
