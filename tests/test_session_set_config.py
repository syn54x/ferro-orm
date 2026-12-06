"""Live session settings mutation: ``Session.set_config`` and
``ferro.current_session()`` (#411).

``tests/test_session_settings.py`` covers settings declared at open;
``tests/test_session_settings_operations.py`` covers the deferred-resolution
flow through a real row-security policy. This file covers the mechanics of
mutating a *live* session: validation parity with declaration, the
un-entered-session guard, mid-transaction visibility, the no-redundant-
reapplication property, identity-map eviction, and nested-session snapshot
semantics.
"""

import asyncio
import contextvars
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Annotated

import psycopg
import pytest

import ferro
import ferro.session as session_module
from ferro import (
    FerroField,
    Model,
    OperationalError,
    PoolConfig,
    connect,
    engines,
    transaction,
)
from ferro.raw import execute, fetch_one

TENANT_KEY = "myapp.tenant_id"
ROLE_KEY = "myapp.role"


async def _current_setting(tx, key: str) -> str:
    row = await tx.fetch_one("select current_setting($1, true) as v", key)
    assert row is not None
    return row["v"] or ""


class SetConfigMarkerRow(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    label: str


# ---------------------------------------------------------------------------
# `ferro.current_session()`
# ---------------------------------------------------------------------------


def test_current_session_returns_none_outside_any_session():
    assert ferro.current_session() is None


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_current_session_returns_the_open_session(db_url):
    await connect(db_url)
    async with engines.session() as session:
        assert ferro.current_session() is session
    assert ferro.current_session() is None


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_current_session_returns_the_innermost_nested_session(db_url):
    await connect(db_url)
    async with engines.session() as outer:
        assert ferro.current_session() is outer
        async with engines.session() as inner:
            assert ferro.current_session() is inner
        assert ferro.current_session() is outer


# ---------------------------------------------------------------------------
# `set_config` validation parity with declaration, and the un-entered-session
# guard.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_set_config_on_an_unentered_session_raises_runtime_error(db_url):
    """`set_config` mutates a *live* session — one that was never entered has
    nothing to mutate, and must say so rather than silently no-opping."""
    await connect(db_url)
    session = engines.session()
    assert session.session_id is None
    with pytest.raises(RuntimeError, match="not open"):
        await session.set_config(TENANT_KEY, "acme")


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_set_config_after_close_raises_runtime_error(db_url):
    await connect(db_url)
    session = engines.session()
    async with session:
        pass
    with pytest.raises(RuntimeError, match="not open"):
        await session.set_config(TENANT_KEY, "acme")


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_set_config_non_str_value_raises_type_error(db_url):
    await connect(db_url)
    async with engines.session() as session:
        with pytest.raises(TypeError, match="must be a str"):
            await session.set_config(TENANT_KEY, 42)


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_set_config_non_str_key_raises_type_error(db_url):
    await connect(db_url)
    async with engines.session() as session:
        with pytest.raises(TypeError, match="keys must be str"):
            await session.set_config(42, "acme")


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_set_config_undotted_key_raises_value_error(db_url):
    await connect(db_url)
    async with engines.session() as session:
        with pytest.raises(ValueError, match="dotted custom setting name"):
            await session.set_config("timezone", "UTC")


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_set_config_on_a_non_postgres_session_raises_runtime_error(db_url):
    """`set_config` is a declaration-equivalent act: the same Postgres-only
    gate `settings=` applies at open, regardless of what the session declared
    (or didn't, as here) when it was entered."""
    await connect(db_url)
    async with engines.session() as session:
        assert session.effective_settings == {}
        with pytest.raises(RuntimeError, match="require a Postgres connection"):
            await session.set_config(TENANT_KEY, "acme")
        # The rejected mutation must not have partially applied.
        assert session.effective_settings == {}


# ---------------------------------------------------------------------------
# Mid-transaction: the very next statement in an already-open transaction()
# sees the new value.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_set_config_mid_transaction_is_visible_to_the_next_statement(db_url):
    await connect(db_url)
    async with engines.session() as session:
        async with transaction() as tx:
            assert await _current_setting(tx, TENANT_KEY) == ""
            await session.set_config(TENANT_KEY, "acme")
            assert await _current_setting(tx, TENANT_KEY) == "acme"


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_set_config_mid_transaction_reaches_every_open_savepoint(db_url):
    """`SET LOCAL` is transaction-scoped, not savepoint-scoped: a `set_config`
    made while nested `transaction()` blocks are open reaches all of them —
    they all share the root's connection."""
    await connect(db_url)
    async with engines.session() as session:
        async with transaction() as outer_tx:
            async with transaction() as inner_tx:
                await session.set_config(TENANT_KEY, "acme")
                assert await _current_setting(inner_tx, TENANT_KEY) == "acme"
            assert await _current_setting(outer_tx, TENANT_KEY) == "acme"


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_set_config_after_a_transaction_closes_does_not_leak_backward(db_url):
    """Eager reapplication targets the transactions open *at the time of the
    call* — it must not somehow affect a transaction that already ended."""
    await connect(db_url)
    async with engines.session() as session:
        async with transaction() as tx:
            assert await _current_setting(tx, TENANT_KEY) == ""
        await session.set_config(TENANT_KEY, "acme")
        async with transaction() as tx2:
            assert await _current_setting(tx2, TENANT_KEY) == "acme"


# ---------------------------------------------------------------------------
# No redundant reapplication: an unchanged value is a true no-op.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_set_config_with_the_same_value_does_not_evict_the_identity_map(
    db_url,
):
    """The observable half of "no redundant reapplication": if `set_config`
    actually re-ran the mutation for a value that did not change, it would
    evict the identity map right along with it. It must not."""
    await connect(db_url, auto_migrate=True)

    async with engines.session(settings={TENANT_KEY: "acme"}) as session:
        created = await SetConfigMarkerRow.create(label="one")
        cached = await SetConfigMarkerRow.get(created.id)
        assert cached is created

        await session.set_config(TENANT_KEY, "acme")  # unchanged

        still_cached = await SetConfigMarkerRow.get(created.id)
        assert still_cached is created, (
            "an unchanged set_config must not touch the identity map"
        )

        async with transaction() as tx:
            assert await _current_setting(tx, TENANT_KEY) == "acme"


# ---------------------------------------------------------------------------
# Identity map eviction: `get()` after a scope change refetches.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_set_config_evicts_the_identity_map(db_url):
    """`get()` after a scope change must refetch rather than serve the
    instance loaded under the old scope (pattern per `tests/test_include.py`'s
    identity checks)."""
    await connect(db_url, auto_migrate=True)

    async with engines.session(settings={TENANT_KEY: "acme"}) as session:
        created = await SetConfigMarkerRow.create(label="one")
        first = await SetConfigMarkerRow.get(created.id)
        assert first is created

        await session.set_config(TENANT_KEY, "globex")

        second = await SetConfigMarkerRow.get(created.id)
        assert second is not first, "a scope change must evict the identity map"
        assert second.label == "one"


# ---------------------------------------------------------------------------
# Nested-session snapshot semantics (PRD #406 Q4 / #408's amendments): a
# child snapshotted before the parent's set_config keeps its own snapshot; a
# child entered after inherits the new value.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_child_session_entered_before_set_config_keeps_its_snapshot(db_url):
    await connect(db_url)
    async with engines.session(settings={TENANT_KEY: "acme"}) as outer:
        async with engines.session() as child_before:
            assert child_before.effective_settings == {TENANT_KEY: "acme"}

            await outer.set_config(TENANT_KEY, "globex")

            assert child_before.effective_settings == {TENANT_KEY: "acme"}, (
                "a child snapshotted before the parent's set_config keeps its "
                "own snapshot — nothing propagates live between sessions"
            )
            async with transaction() as tx:
                assert await _current_setting(tx, TENANT_KEY) == "acme"

        async with engines.session() as child_after:
            assert child_after.effective_settings == {TENANT_KEY: "globex"}, (
                "a child entered after the parent's set_config inherits the new value"
            )
            async with transaction() as tx:
                assert await _current_setting(tx, TENANT_KEY) == "globex"

    async with engines.session() as sibling:
        assert sibling.effective_settings == {}, (
            "the mutation must not have leaked past the session it was made on"
        )


# ---------------------------------------------------------------------------
# Concurrency contract (gate review of PR #421): the swap+merge happens
# server-side, inside one lock, so two sibling tasks calling `set_config`
# with different keys both land in the core; the settings version the core
# returns with each map keeps `effective_settings` from going back to an
# older map when calls resume out of commit order (#837); and any task's
# operation that STARTS after `set_config`'s `await` returns sees the new
# value, whether or not it is the task that called `set_config`.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_concurrent_set_config_on_different_keys_never_loses_one(db_url):
    """Before the fix: both calls merged against the SAME Python-side mirror
    and each replaced it wholesale, so whichever call's assignment landed
    second silently dropped the other's key. The merge is now server-side,
    against the session's own last-committed settings, inside the lock that
    serializes the read and the write together, so the core keeps both. The
    calls can still resume out of the order they committed in; the settings
    version returned with each map keeps the Python copy from going back to
    an older one."""
    await connect(db_url)
    rounds = 50

    async with engines.session() as session:

        async def setter(key: str, values: list[str]) -> None:
            for value in values:
                await session.set_config(key, value)
                await asyncio.sleep(0)

        await asyncio.gather(
            setter(TENANT_KEY, [f"acme-{i}" for i in range(rounds)]),
            setter(ROLE_KEY, [f"owner-{i}" for i in range(rounds)]),
        )

        assert set(session.effective_settings) == {TENANT_KEY, ROLE_KEY}
        assert session.effective_settings[TENANT_KEY] == f"acme-{rounds - 1}"
        assert session.effective_settings[ROLE_KEY] == f"owner-{rounds - 1}"

        async with transaction() as tx:
            assert await _current_setting(tx, TENANT_KEY) == f"acme-{rounds - 1}"
            assert await _current_setting(tx, ROLE_KEY) == f"owner-{rounds - 1}"


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_set_config_that_resumes_late_does_not_move_the_session_backwards(
    db_url, monkeypatch
):
    await connect(db_url)
    real = session_module._core_set_session_config
    role_resumed = asyncio.Event()

    async def held_back(session_id, connection_name, key, value):
        committed = await real(session_id, connection_name, key, value)
        if key == TENANT_KEY:
            await role_resumed.wait()  # committed first, resumes second
        return committed

    monkeypatch.setattr(session_module, "_core_set_session_config", held_back)

    async with engines.session(settings={ROLE_KEY: "viewer"}) as session:
        tenant_call = asyncio.create_task(session.set_config(TENANT_KEY, "acme"))
        await asyncio.sleep(0.2)  # the tenant call has committed in the core
        await session.set_config(ROLE_KEY, "owner")
        role_resumed.set()
        await tenant_call

        async with transaction() as tx:
            assert await _current_setting(tx, ROLE_KEY) == "owner"
        assert session.effective_settings == {ROLE_KEY: "owner", TENANT_KEY: "acme"}

        async with engines.session():
            async with transaction() as tx:
                assert await _current_setting(tx, ROLE_KEY) == "owner"


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_set_config_that_changes_nothing_returns_the_version_it_found(db_url):
    await connect(db_url)
    async with engines.session() as session:
        assert session.session_id is not None
        assert session.connection_name is not None
        changed = await ferro._core.set_session_config(
            session.session_id, session.connection_name, TENANT_KEY, "acme"
        )
        unchanged = await ferro._core.set_session_config(
            session.session_id, session.connection_name, TENANT_KEY, "acme"
        )

    assert changed == (1, [(TENANT_KEY, "acme")])
    assert unchanged == changed


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_reentered_session_takes_the_settings_it_sets_again(db_url):
    await connect(db_url)
    session = engines.session()

    async with session:
        for value in ("acme", "globex", "initech"):
            await session.set_config(TENANT_KEY, value)

    async with session:
        await session.set_config(ROLE_KEY, "owner")
        assert session.effective_settings == {ROLE_KEY: "owner"}


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_set_config_scopes_an_operation_a_different_task_starts_afterward(
    db_url,
):
    """The cross-task half of the concurrency contract, pinned directly:
    `set_config` need not be called by the same task that runs the next
    operation — any task's operation that STARTS after `set_config`'s `await`
    returns sees the new value, because the settings swap happens-before that
    return."""
    await connect(db_url)
    async with engines.session() as session:
        await session.set_config(TENANT_KEY, "acme")

        async def read_from_another_task() -> str:
            async with transaction() as tx:
                return await _current_setting(tx, TENANT_KEY)

        seen = await asyncio.create_task(read_from_another_task())
        assert seen == "acme"


# ---------------------------------------------------------------------------
# Reapply failure (gate review of PR #421): a mid-transaction `set_config`
# whose reapply statement fails must still leave the session's recorded
# settings and its identity map consistent with EACH OTHER (both already
# reflect the change — the swap and the eviction commit before the
# reapply is even attempted), and a later call must not have lost the key the
# failed call installed.
#
# The failure is forced by revoking EXECUTE on `set_config` from a created
# NOSUPERUSER role — not by killing the connection: a superuser bypasses the
# revoke (the matrix connects as one), and killing the connection would also
# break the surrounding `transaction()` block's own COMMIT/ROLLBACK, which is
# a separate concern this test is not about.
# ---------------------------------------------------------------------------


class ReapplyFailureRow(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    label: str


@pytest.fixture
def reapply_failure_role(pg_role) -> str:
    return pg_role("reapply_fail")


async def _create_limited_role(role: str) -> None:
    schema = (await fetch_one("SELECT current_schema() AS s"))["s"]
    await execute(f"CREATE ROLE \"{role}\" LOGIN NOSUPERUSER PASSWORD 'ferro-pw'")
    await execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
    await execute(
        f'GRANT SELECT, INSERT, UPDATE, DELETE ON reapplyfailurerow TO "{role}"'
    )
    await execute(f'GRANT USAGE ON ALL SEQUENCES IN SCHEMA "{schema}" TO "{role}"')


async def _revoke_set_config() -> None:
    # PUBLIC, not the role specifically: a role-specific REVOKE would still
    # leave PUBLIC's grant in effect for that role. The privilege is
    # database-wide, which is why this test runs in its own database
    # (`own_database_url`).
    await execute(
        "REVOKE EXECUTE ON FUNCTION pg_catalog.set_config(text, text, boolean) FROM PUBLIC"
    )


async def _restore_set_config() -> None:
    await execute(
        "GRANT EXECUTE ON FUNCTION pg_catalog.set_config(text, text, boolean) TO PUBLIC"
    )


async def _drop_role(role: str) -> None:
    await execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE usename = $1 AND pid <> pg_backend_pid()",
        role,
    )
    await execute(f'DROP OWNED BY "{role}"')
    await execute(f'DROP ROLE IF EXISTS "{role}"')


def _role_url(db_url: str, role: str) -> str:
    from urllib.parse import quote, urlparse, urlunparse

    parsed = urlparse(db_url)
    netloc = f"{quote(role, safe='')}:{quote('ferro-pw', safe='')}@{parsed.hostname}"
    if parsed.port:
        netloc += f":{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_reapply_failure_still_commits_the_swap_and_the_eviction(
    own_database_url, reapply_failure_role
):
    await _connect_limited(own_database_url, reapply_failure_role)
    try:
        async with engines.session("limited") as session:
            # No settings yet, so these run unwrapped — no permission needed.
            created = await ReapplyFailureRow.create(label="one")
            first = await ReapplyFailureRow.get(created.id)
            assert first is created

            async with transaction(using="limited"):
                with pytest.raises(OperationalError, match="permission denied"):
                    await session.set_config(TENANT_KEY, "acme")

            # Everything below runs before any second `set_config`: a repeat
            # call would be a real change of its own if the failed one had
            # committed nothing, and would hide that break.
            assert session.effective_settings == {TENANT_KEY: "acme"}, (
                "the swap commits before the delivery is attempted, so the "
                "copy holds the value the failed call asked for"
            )

            # Every operation of this session now delivers `acme` and needs
            # `set_config`; restore it (as the superuser connection, which the
            # revoke never touched) so one can run at all.
            async with engines.session():
                await _restore_set_config()

            row = await fetch_one(
                "select current_setting($1, true) as v", TENANT_KEY, using="limited"
            )
            assert row is not None and row["v"] == "acme", (
                "an operation outside the failed block runs with the new value"
            )

            # This `get()` must refetch rather than serve `first`: the
            # eviction committed back at the failed call, before the delivery.
            second = await ReapplyFailureRow.get(created.id)
            assert second is not first, (
                "the identity-map eviction commits before the delivery is "
                "attempted, so a failed delivery must not leave it stale"
            )
            assert second.label == "one"
    finally:
        await _restore_and_drop(reapply_failure_role)


async def _connect_limited(
    own_database_url: str,
    role: str,
    *,
    revoked: bool = True,
    pool: PoolConfig | None = None,
) -> None:
    """Connect `limited` as `role`, in a database where `set_config` is
    revoked, or still granted when `revoked` is false."""
    await connect(own_database_url, auto_migrate=True)
    async with engines.session():
        await _create_limited_role(role)
        if revoked:
            await _revoke_set_config()
    await connect(_role_url(own_database_url, role), name="limited", pool=pool)


async def _restore_and_drop(role: str) -> None:
    async with engines.session():
        await _restore_set_config()
        await _drop_role(role)


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_failed_delivery_records_the_value_on_the_copy_and_a_nested_session(
    own_database_url, reapply_failure_role
):
    await _connect_limited(own_database_url, reapply_failure_role)
    try:
        async with engines.session("limited") as session:
            async with transaction(using="limited"):
                with pytest.raises(OperationalError) as caught:
                    await session.set_config(TENANT_KEY, "acme")

            assert session.effective_settings == {TENANT_KEY: "acme"}
            async with engines.session("limited") as child:
                assert child.effective_settings == {TENANT_KEY: "acme"}
    finally:
        await _restore_and_drop(reapply_failure_role)

    assert caught.value.sqlstate == "42501"
    message = str(caught.value)
    for part in (
        TENANT_KEY,
        "is recorded on this session",
        "1 of 1 open transaction() blocks",
        "permission denied",
        "Roll the block back",
    ):
        assert part in message, message
    assert "acme" not in message, "the message never carries the value"


@pytest.mark.postgres_only
def test_the_reapply_failure_test_leaves_set_config_granted_in_the_shared_database(
    postgres_base_url,
):
    """The test above takes `set_config` from PUBLIC, and a function's
    privileges belong to the whole database. Run it in a child pytest and
    watch the database every xdist worker shares: PUBLIC must keep EXECUTE
    there throughout, or a limited-role test on another worker fails with
    `permission denied for function set_config` (#984)."""
    done = threading.Event()
    revoked = []

    def watch() -> None:
        with psycopg.connect(postgres_base_url, autocommit=True) as conn:
            while not done.is_set():
                granted = conn.execute(
                    "SELECT has_function_privilege('public', "
                    "'pg_catalog.set_config(text, text, boolean)', 'EXECUTE')"
                ).fetchone()[0]
                if not granted:
                    revoked.append(True)
                    return

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        child = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                f"{__file__}::test_reapply_failure_still_commits_the_swap_and_the_eviction",
                "--db-backends=postgres",
                "--no-cov",
                "-q",
                "-p",
                "no:cacheprovider",
            ],
            env={**os.environ, "FERRO_POSTGRES_URL": postgres_base_url},
            capture_output=True,
            text=True,
        )
    finally:
        done.set()
        watcher.join()

    assert child.returncode == 0 and "1 passed" in child.stdout, child.stdout
    assert not revoked, (
        "PUBLIC lost EXECUTE on set_config in the shared database while the "
        "reapply-failure test ran"
    )


# ---------------------------------------------------------------------------
# A delivery that waits, is cancelled, or fails on some open blocks (#1090).
# A sibling statement holds the block's connection with `pg_sleep`, so the
# delivery waits in that connection's queue while the caller is cancelled.
# ---------------------------------------------------------------------------

HOLD = 0.8  # seconds the sibling statement holds the block's connection
CANCEL_AFTER = 0.3


class _Rollback(Exception):
    pass


@pytest.fixture
def core_calls(monkeypatch):
    """Record each core call `set_config` awaits, to read its outcome later."""
    calls: list = []
    real = session_module._core_set_session_config

    def spy(*args):
        call = real(*args)
        calls.append(call)
        return call

    monkeypatch.setattr(session_module, "_core_set_session_config", spy)
    return calls


async def _hold_connection(tx) -> asyncio.Task:
    holder = asyncio.create_task(tx.fetch_one(f"select pg_sleep({HOLD}) as v"))
    await asyncio.sleep(0.1)  # its statement now owns the connection
    return holder


async def _read_or_aborted(tx) -> str:
    try:
        return await _current_setting(tx, TENANT_KEY)
    except Exception as err:
        if "aborted" in str(err):
            return "ABORTED"
        raise


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize(
    "case",
    [
        "same_task",
        "sibling_task",
        "behind_another_call",
        "block_exits_commit",
        "block_exits_rollback",
    ],
)
async def test_a_cancelled_set_config_ends_its_delivery_before_the_caller_resumes(
    db_url, core_calls, case
):
    await connect(db_url)
    reads: list[str] = []
    async with engines.session(settings={TENANT_KEY: "old"}) as session:
        try:
            async with transaction() as tx:
                holder = await _hold_connection(tx)
                first = None
                if case == "behind_another_call":
                    # Holds the session's settings lock while its own delivery
                    # waits for the connection, so the cancelled call queues.
                    first = asyncio.create_task(session.set_config(ROLE_KEY, "x"))
                    await asyncio.sleep(0.05)
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(
                        session.set_config(TENANT_KEY, "acme"), CANCEL_AFTER
                    )
                if case == "sibling_task":
                    sibling = asyncio.create_task(_current_setting(tx, TENANT_KEY))
                    await holder
                    reads.append(await sibling)
                elif case in ("same_task", "behind_another_call"):
                    reads.append(await _current_setting(tx, TENANT_KEY))
                await holder
                if first is not None:
                    await first
                if case == "block_exits_rollback":
                    raise _Rollback
                if not case.startswith("block_exits"):
                    reads.append(await _current_setting(tx, TENANT_KEY))
        except _Rollback:
            pass
        outcomes = await asyncio.gather(*core_calls, return_exceptions=True)
        async with transaction() as tx:
            next_read = await _current_setting(tx, TENANT_KEY)

    assert reads == ["acme"] * len(reads), "the block ran under the old value"
    assert next_read == "acme"
    assert not [o for o in outcomes if isinstance(o, BaseException)]


@pytest.mark.asyncio
@pytest.mark.sqlite_only
async def test_a_cancellation_in_the_tick_the_call_ends_still_updates_the_copy_first(
    db_url, monkeypatch
):
    await connect(db_url)
    loop = asyncio.get_running_loop()
    core = loop.create_future()
    monkeypatch.setattr(session_module, "_core_set_session_config", lambda *_: core)

    async with engines.session() as session:

        async def caller() -> dict[str, str]:
            try:
                await session.set_config(TENANT_KEY, "acme")
            except asyncio.CancelledError:
                return dict(session.effective_settings)  # read in the same task
            raise AssertionError("the cancellation never reached the caller")

        task = asyncio.create_task(caller())
        await asyncio.sleep(0)  # the call now waits on `core`
        # The task's wakeup is queued before `core`'s done-callbacks.
        task.cancel()
        core.set_result((1, [(TENANT_KEY, "acme")]))
        assert await task == {TENANT_KEY: "acme"}


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_waiting_delivery_runs_before_a_later_statement_of_the_block(db_url):
    await connect(db_url)
    async with engines.session(settings={TENANT_KEY: "old"}) as session:
        async with transaction() as tx:
            holder = await _hold_connection(tx)
            setter = asyncio.create_task(session.set_config(TENANT_KEY, "acme"))
            await asyncio.sleep(CANCEL_AFTER)  # the delivery waits in line
            sibling = asyncio.create_task(_current_setting(tx, TENANT_KEY))
            await holder
            await setter
            assert await sibling == "acme"


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_delivery_reaches_every_open_block_when_one_fails(db_url):
    await connect(db_url)
    async with engines.session(settings={TENANT_KEY: "old"}) as session:
        # The registry delivers in hash order, so over 12 rounds the aborted
        # block is ahead of a healthy one in some of them.
        for round_ in range(12):
            value = f"acme{round_}"
            opened = [asyncio.Event() for _ in range(3)]
            go = asyncio.Event()
            seen: dict[int, str] = {}

            async def block(i, opened=opened, go=go, seen=seen):
                try:
                    async with transaction() as tx:
                        if i == 1:
                            with pytest.raises(Exception, match="division by zero"):
                                await tx.fetch_one("select 1/0 as v")
                        opened[i].set()
                        await go.wait()
                        seen[i] = await _read_or_aborted(tx)
                        raise _Rollback
                except _Rollback:
                    pass

            tasks = [asyncio.create_task(block(i)) for i in range(3)]
            await asyncio.gather(*(event.wait() for event in opened))
            try:
                with pytest.raises(OperationalError, match="1 of 3 open transaction"):
                    await session.set_config(TENANT_KEY, value)
            finally:
                go.set()
                await asyncio.gather(*tasks)

            assert seen == {0: value, 1: "ABORTED", 2: value}, f"round {round_}"


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("how", ["task_cancel", "wait_for"])
async def test_a_held_cancellation_whose_delivery_fails_chains_the_error(
    own_database_url, reapply_failure_role, caplog, how
):
    caplog.set_level("DEBUG", logger="asyncio")
    await _connect_limited(own_database_url, reapply_failure_role)
    try:
        async with engines.session("limited") as session:
            try:
                async with transaction(using="limited") as tx:
                    holder = await _hold_connection(tx)
                    if how == "task_cancel":
                        task = asyncio.create_task(
                            session.set_config(TENANT_KEY, "acme")
                        )
                        await asyncio.sleep(CANCEL_AFTER)
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError) as caught:
                            await task
                        cancellation = caught.value
                    else:
                        with pytest.raises(TimeoutError) as caught:
                            await asyncio.wait_for(
                                session.set_config(TENANT_KEY, "acme"), CANCEL_AFTER
                            )
                        cancellation = caught.value.__cause__
                    await holder
                    in_block = await _read_or_aborted(tx)
                    raise _Rollback
            except _Rollback:
                pass
            copy = dict(session.effective_settings)
    finally:
        await _restore_and_drop(reapply_failure_role)

    assert isinstance(cancellation, asyncio.CancelledError)
    assert isinstance(cancellation.__cause__, OperationalError)
    assert "permission denied" in str(cancellation.__cause__)
    assert in_block == "ABORTED"
    assert copy == {TENANT_KEY: "acme"}
    assert not [r for r in caplog.records if r.name == "asyncio"]


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_concurrent_failing_calls_leave_the_copy_equal_to_the_core(db_url):
    await connect(db_url)
    async with engines.session(settings={TENANT_KEY: "old"}) as session:
        async with transaction() as tx:
            with pytest.raises(Exception, match="division by zero"):
                await tx.fetch_one("select 1/0 as v")
            outcomes = await asyncio.gather(
                *(session.set_config(f"myapp.k{i % 3}", f"v{i}") for i in range(6)),
                return_exceptions=True,
            )
        assert all(isinstance(o, OperationalError) for o in outcomes), outcomes
        assert session.session_id is not None
        core = ferro._core.session_settings_snapshot(session.session_id)
        assert core is not None
        assert session.effective_settings == dict(core[1])


# ---------------------------------------------------------------------------
# A rollback undoes a delivered value, and the block's end delivers it again
# (#1091). `ROLLBACK TO SAVEPOINT` undoes a `SET LOCAL`, and under
# `connection` delivery a root rollback undoes even a session-level set.
# ---------------------------------------------------------------------------

DELIVERIES = ["transaction", "connection"]
PRIVILEGE = (
    "SELECT has_function_privilege("
    "'pg_catalog.set_config(text, text, boolean)', 'execute') AS granted"
)


class Abandon(Exception):
    pass


async def _connect_delivery(db_url: str, delivery: str) -> None:
    await connect(
        db_url, pool=PoolConfig(max_connections=3, settings_delivery=delivery)
    )


async def _operation_setting(using: str | None = None) -> str:
    row = await fetch_one(
        "select current_setting($1, true) as v", TENANT_KEY, using=using
    )
    assert row is not None
    return row["v"] or ""


async def _as_admin(action) -> None:
    """Run `action` in a session of its own on the default connection, in a
    fresh context, so no session or block of the caller's reaches it."""

    async def run() -> None:
        async with engines.session():
            await action()

    await asyncio.get_running_loop().create_task(run(), context=contextvars.Context())


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("delivery", DELIVERIES)
async def test_a_rolled_back_savepoint_gets_the_recorded_settings_again(
    db_url, delivery
):
    await _connect_delivery(db_url, delivery)
    async with engines.session(settings={TENANT_KEY: "old"}) as session:
        async with transaction() as outer:
            with pytest.raises(Abandon):
                async with transaction():
                    await session.set_config(TENANT_KEY, "acme")
                    raise Abandon
            enclosing = await _current_setting(outer, TENANT_KEY)
        async with transaction() as nxt:
            next_block = await _current_setting(nxt, TENANT_KEY)

    assert (enclosing, next_block) == ("acme", "acme")


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("delivery", DELIVERIES)
async def test_a_rollback_with_unchanged_settings_sends_nothing_more(
    db_url, delivery, caplog
):
    """A block that rolls back with no `set_config` since it opened has
    nothing to deliver again, so its end costs no statement."""
    await _connect_delivery(db_url, delivery)
    async with engines.session(settings={TENANT_KEY: "old"}):
        await _operation_setting()  # pins the connection under `connection`
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="ferro.sql"):
            with pytest.raises(Abandon):
                async with transaction() as outer:
                    with pytest.raises(Abandon):
                        async with transaction() as inner:
                            await inner.fetch_one("select 1 as x")
                            raise Abandon
                    await outer.fetch_one("select 2 as x")
                    raise Abandon
            with pytest.raises(Abandon):
                async with transaction() as tx:
                    await tx.fetch_one("select 3 as x")
                    raise Abandon

    statements = [r.getMessage() for r in caplog.records if r.name == "ferro.sql"]
    deliveries = [
        (previous, statement)
        for previous, statement in zip(["<none>", *statements], statements)
        if "set_config" in statement
    ]
    if delivery == "connection":
        assert deliveries == [], statements
    else:
        # Only each root BEGIN's own batch.
        assert len(deliveries) == 2, statements
        assert all(previous.startswith("BEGIN") for previous, _ in deliveries), (
            statements
        )


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("delivery", DELIVERIES)
async def test_a_set_config_during_a_redelivery_lands_last(db_url, delivery):
    """The re-delivery reads and sends under the session's settings lock, so a
    `set_config` that arrives meanwhile delivers after it."""
    await _connect_delivery(db_url, delivery)
    async with engines.session(settings={TENANT_KEY: "old"}) as session:

        async def later() -> None:
            await asyncio.sleep(0.1)
            await session.set_config(TENANT_KEY, "beta")

        async with transaction() as outer:
            ferro._core._delay_next_settings_redelivery_for_test(300)
            with pytest.raises(Abandon):
                async with transaction():
                    await session.set_config(TENANT_KEY, "acme")
                    racer = asyncio.create_task(later())
                    raise Abandon
            await racer
            enclosing = await _current_setting(outer, TENANT_KEY)
        async with transaction() as nxt:
            next_block = await _current_setting(nxt, TENANT_KEY)
        copy = dict(session.effective_settings)

    assert (enclosing, next_block, copy) == ("beta", "beta", {TENANT_KEY: "beta"})


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("delivery", DELIVERIES)
async def test_a_set_config_racing_a_block_open_reaches_it(db_url, delivery):
    """A `set_config` between a block's settings read and its registration
    reaches every registered block but this one; the block's registration
    delivers it."""
    await _connect_delivery(db_url, delivery)
    async with engines.session(settings={TENANT_KEY: "old"}) as session:
        await _operation_setting()

        async def later() -> None:
            await asyncio.sleep(0.1)
            await session.set_config(TENANT_KEY, "acme")

        racer = asyncio.create_task(later())
        ferro._core._delay_next_transaction_registration_for_test(300)
        async with transaction() as tx:
            await racer
            inside = await _current_setting(tx, TENANT_KEY)

    assert inside == "acme"


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("shape", ["savepoint", "root"])
@pytest.mark.parametrize("delivery", DELIVERIES)
async def test_a_cancelled_block_exit_finishes_its_redelivery(db_url, delivery, shape):
    """A block's exit holds its caller's cancellation until the rollback, and
    the re-delivery after it, have ended. A root block under `transaction`
    delivery has nothing to deliver again (its `SET LOCAL` ended with it),
    so its exit raises the block's own exception before the timeout."""
    await _connect_delivery(db_url, delivery)
    redelivers = (shape, delivery) != ("root", "transaction")
    async with engines.session(settings={TENANT_KEY: "old"}) as session:

        async def block_in_a_timeout() -> None:
            async with asyncio.timeout(0.2):
                async with transaction():
                    await session.set_config(TENANT_KEY, "acme")
                    ferro._core._delay_next_settings_redelivery_for_test(500)
                    raise Abandon

        started = time.monotonic()
        enclosing = "acme"
        if shape == "savepoint":
            async with transaction() as outer:
                with pytest.raises(TimeoutError):
                    await block_in_a_timeout()
                elapsed = time.monotonic() - started
                enclosing = await _current_setting(outer, TENANT_KEY)
        else:
            with pytest.raises(TimeoutError if redelivers else Abandon):
                await block_in_a_timeout()
            elapsed = time.monotonic() - started
        next_operation = await _operation_setting()
        async with transaction() as nxt:
            next_block = await _current_setting(nxt, TENANT_KEY)

    if redelivers:
        assert elapsed >= 0.5, "the caller resumed before the re-delivery ended"
    assert (enclosing, next_operation, next_block) == ("acme", "acme", "acme")


@pytest.mark.asyncio
@pytest.mark.postgres_only
@pytest.mark.parametrize("delivery", DELIVERIES)
async def test_a_failed_redelivery_after_a_savepoint_rollback_raises_and_aborts_the_enclosing_block(
    own_database_url, reapply_failure_role, delivery
):
    await _connect_limited(
        own_database_url,
        reapply_failure_role,
        revoked=False,
        pool=PoolConfig(max_connections=3, settings_delivery=delivery),
    )
    try:
        async with engines.session("limited", settings={TENANT_KEY: "old"}) as session:
            with pytest.raises(Abandon):
                async with transaction(using="limited") as outer:
                    with pytest.raises(OperationalError) as caught:
                        async with transaction(using="limited") as inner:
                            await session.set_config(TENANT_KEY, "acme")
                            await _as_admin(_revoke_set_config)
                            # A REVOKE reaches an open transaction only once
                            # its backend reads catalog invalidations, which
                            # this read does and a bare set_config does not.
                            row = await inner.fetch_one(PRIVILEGE)
                            assert row is not None and row["granted"] is False
                            raise Abandon
                    enclosing = await _read_or_aborted(outer)
                    raise Abandon
            await _as_admin(_restore_set_config)
            async with transaction(using="limited") as nxt:
                next_block = await _current_setting(nxt, TENANT_KEY)
    finally:
        await _restore_and_drop(reapply_failure_role)

    error = caught.value
    assert error.sqlstate == "42501"
    message = str(error)
    for part in (
        "delivering them again failed",
        "permission denied",
        "Roll back the enclosing transaction() block",
    ):
        assert part in message, message
    assert "acme" not in message, "the message never carries the value"
    assert isinstance(error.__context__, Abandon)
    assert enclosing == "ABORTED"
    assert next_block == "acme"


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_failed_redelivery_after_a_root_block_discards_the_pin(
    own_database_url, reapply_failure_role
):
    """Under `connection` delivery a failed re-delivery after a root block
    discards the pin: the block's own outcome stands, and every later
    operation pins a fresh connection with the recorded settings."""
    await _connect_limited(
        own_database_url,
        reapply_failure_role,
        revoked=False,
        pool=PoolConfig(max_connections=3, settings_delivery="connection"),
    )
    holding = asyncio.Event()
    release = asyncio.Event()
    try:
        async with engines.session("limited", settings={TENANT_KEY: "old"}) as session:

            async def block() -> None:
                async with transaction(using="limited"):
                    await session.set_config(TENANT_KEY, "acme")
                    holding.set()
                    await release.wait()
                    raise Abandon

            block_task = asyncio.create_task(block())
            await holding.wait()
            sibling = asyncio.create_task(_operation_setting("limited"))
            await asyncio.sleep(0.2)
            assert not sibling.done(), "the sibling waits for the open block"
            await _as_admin(_revoke_set_config)
            release.set()

            with pytest.raises(Abandon) as raised:
                await block_task
            assert raised.value.__context__ is None
            with pytest.raises(OperationalError, match="permission denied"):
                await sibling
            with pytest.raises(OperationalError, match="permission denied"):
                await _operation_setting("limited")
            await _as_admin(_restore_set_config)
            next_operation = await _operation_setting("limited")
    finally:
        await _restore_and_drop(reapply_failure_role)

    assert next_operation == "acme"


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_a_failed_delivery_at_registration_ends_the_block(
    own_database_url, reapply_failure_role
):
    """The delivery right after a block's registration fails on a connection
    whose backend is gone: the block ends before its body runs and leaves
    nothing registered, so a later `set_config` reaches only live blocks."""
    await _connect_limited(
        own_database_url,
        reapply_failure_role,
        revoked=False,
        pool=PoolConfig(max_connections=3, settings_delivery="transaction"),
    )
    entered = False
    try:
        async with engines.session("limited", settings={TENANT_KEY: "old"}) as session:

            async def later() -> None:
                await asyncio.sleep(0.1)
                await session.set_config(TENANT_KEY, "acme")
                await _as_admin(
                    lambda: execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE usename = $1 AND state LIKE 'idle in transaction%'",
                        reapply_failure_role,
                    )
                )

            racer = asyncio.create_task(later())
            ferro._core._delay_next_transaction_registration_for_test(300)
            with pytest.raises(
                ferro.FerroError, match="Failed to apply session settings"
            ):
                async with transaction(using="limited"):
                    entered = True
            await racer
            async with transaction(using="limited") as nxt:
                await session.set_config(TENANT_KEY, "beta")
                next_block = await _current_setting(nxt, TENANT_KEY)
    finally:
        await _restore_and_drop(reapply_failure_role)

    assert not entered
    assert next_block == "beta"
