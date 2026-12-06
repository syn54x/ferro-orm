"""What the Postgres harness leaves on the server, and what it removes.

A "child session" is another pytest process run against the same server.
Its session start sweeps the names no live run holds, so a test here that
creates something outside its own schema drops it itself.
"""

import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from tests.conftest import (
    ROOT_DIR,
    _available_postgres_url,
    _connect_postgres_admin,
    _sweep_stale_postgres_names,
    _try_postgres_name_lock,
)

pytestmark = [
    pytest.mark.postgres_only,
    pytest.mark.skipif(
        _available_postgres_url() is None,
        reason="A child session reaches the server through FERRO_POSTGRES_URL.",
    ),
]

PASSING = """
import pytest

pytestmark = pytest.mark.postgres_only


def test_passes(db_url):
    assert db_url
"""

KILLED = """
import os
import signal

import pytest

from tests.conftest import _connect_postgres_admin

pytestmark = pytest.mark.postgres_only


def test_is_killed(db_url, pg_role, own_database_url, postgres_base_url, db_schema_name):
    with _connect_postgres_admin(postgres_base_url) as conn:
        conn.execute(f'CREATE ROLE "{pg_role("r")}"')
    print("SCHEMA", db_schema_name, flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
"""

SLEEPING = """
import os
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.postgres_only


@pytest.mark.parametrize("worker", [0, 1])
def test_sleeps(db_url, db_schema_name, worker):
    # A file per schema: an xdist worker's stdout does not reach the parent.
    (Path(os.environ["FERRO_CHILD_NAMES"]) / db_schema_name).touch()
    time.sleep(120)
"""


def child_command(*args: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "pytest",
        *args,
        "--db-backends",
        "postgres",
        "-p",
        "no:cacheprovider",
        "--no-cov",
        "-q",
        "-s",
    ]


def child_session(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        child_command(*args),
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        timeout=300,
    )


def child_file(tmp_path: Path, source: str) -> tuple[str, ...]:
    """The arguments that run ``source`` as a test file outside ``tests/``
    under this harness."""
    path = tmp_path / "test_child.py"
    path.write_text(source)
    return str(path), "-p", "tests.conftest"


def printed_schema(stdout: str) -> str:
    [name] = [
        line.split()[1] for line in stdout.splitlines() if line.startswith("SCHEMA ")
    ]
    return name


def names_starting(base_url: str, name: str) -> dict[str, list[str]]:
    """The schemas, databases and roles on the server whose name starts with
    ``name``."""
    with _connect_postgres_admin(base_url) as conn:
        return {
            kind: sorted(
                found
                for (found,) in conn.execute(
                    f"SELECT {column} FROM {catalog} WHERE starts_with({column}, %s)",
                    (name,),
                ).fetchall()
            )
            for kind, catalog, column in (
                ("schemas", "pg_namespace", "nspname"),
                ("databases", "pg_database", "datname"),
                ("roles", "pg_roles", "rolname"),
            )
        }


def test_a_policy_in_another_schema_does_not_reach_the_drift_test(
    db_url, postgres_base_url, db_schema_name
):
    other = f"{db_schema_name}_other"
    with _connect_postgres_admin(postgres_base_url) as conn:
        conn.execute(f'CREATE SCHEMA "{other}"')
        try:
            conn.execute(f'CREATE TABLE "{other}"."ticket" (code integer)')
            conn.execute(
                f'CREATE POLICY "elsewhere" ON "{other}"."ticket" USING (code > 0)'
            )

            child = child_session(
                "tests/test_generated_column_drift.py",
                "-k",
                "withheld_is_not_compared and policy",
            )
        finally:
            conn.execute(f'DROP SCHEMA "{other}" CASCADE')

    assert child.returncode == 0, child.stdout + child.stderr


def test_a_killed_runs_schema_role_and_database_are_gone_at_the_next_session_start(
    db_url, postgres_base_url, tmp_path
):
    killed = child_session(*child_file(tmp_path, KILLED))
    assert killed.returncode == -signal.SIGKILL, killed.stdout + killed.stderr
    name = printed_schema(killed.stdout)

    after = child_session(*child_file(tmp_path, PASSING))

    assert after.returncode == 0, after.stdout + after.stderr
    assert names_starting(postgres_base_url, name) == {
        "schemas": [],
        "databases": [],
        "roles": [],
    }


def test_a_live_runs_schema_survives_another_session_starting_beside_it(
    db_url, pg_role, own_database_url, postgres_base_url, db_schema_name, tmp_path
):
    role = pg_role("r")
    with _connect_postgres_admin(postgres_base_url) as conn:
        conn.execute(f'CREATE ROLE "{role}"')

    child = child_session(*child_file(tmp_path, PASSING))

    assert child.returncode == 0, child.stdout + child.stderr
    assert names_starting(postgres_base_url, db_schema_name) == {
        "schemas": [db_schema_name],
        "databases": [db_schema_name],
        "roles": [role],
    }


def test_the_sweep_drops_a_name_only_once_its_lock_is_free(db_url, postgres_base_url):
    name = f"ferro_t{uuid.uuid4().hex[:15]}"
    holder = _connect_postgres_admin(postgres_base_url)
    try:
        assert _try_postgres_name_lock(holder, name)
        holder.execute(f'CREATE SCHEMA "{name}"')
        holder.execute(f'CREATE ROLE "{name}_r"')

        while_held = _sweep_stale_postgres_names(postgres_base_url)

        assert name not in while_held
        assert names_starting(postgres_base_url, name) == {
            "schemas": [name],
            "databases": [],
            "roles": [f"{name}_r"],
        }
    finally:
        holder.close()

    # Its return value is not asserted here: a session starting on another
    # worker at this moment may be the sweep that takes the name.
    _sweep_stale_postgres_names(postgres_base_url)

    assert names_starting(postgres_base_url, name) == {
        "schemas": [],
        "databases": [],
        "roles": [],
    }


def test_the_sweep_leaves_a_name_that_is_not_a_test_schema(db_url, postgres_base_url):
    name = f"ferro_scratch_{uuid.uuid4().hex[:8]}"
    with _connect_postgres_admin(postgres_base_url) as conn:
        conn.execute(f'CREATE SCHEMA "{name}"')
        try:
            swept = _sweep_stale_postgres_names(postgres_base_url)

            assert name not in swept
            assert names_starting(postgres_base_url, name)["schemas"] == [name]
        finally:
            conn.execute(f'DROP SCHEMA "{name}"')


def test_a_schema_named_by_a_harness_without_the_lock_survives_a_session_start(
    db_url, postgres_base_url, tmp_path
):
    """A checkout from before the lock names its schemas ``ferro_<16 hex>``
    and holds nothing for them, so a free lock says nothing about its tests."""
    name = f"ferro_{uuid.uuid4().hex[:16]}"
    with _connect_postgres_admin(postgres_base_url) as conn:
        conn.execute(f'CREATE SCHEMA "{name}"')
        try:
            child = child_session(*child_file(tmp_path, PASSING))

            assert child.returncode == 0, child.stdout + child.stderr
            assert names_starting(postgres_base_url, name)["schemas"] == [name]
        finally:
            conn.execute(f'DROP SCHEMA "{name}"')


@pytest.mark.parametrize(
    ("xdist", "sleeping"),
    [((), 1), (("-n", "2"), 2)],
    ids=["one-process", "two-workers"],
)
def test_sigterm_tears_the_schema_down(
    db_url, postgres_base_url, tmp_path, xdist, sleeping
):
    """SIGTERM goes to the pytest process alone; with xdist that is the
    controller, whose workers hold the schemas.

    The child ignores SIGINT, as a job a shell runs in the background does
    (``pytest ... &``). There xdist cannot interrupt its workers, and stops
    them after ten seconds with no teardown unless SIGTERM is passed on.
    """
    names_dir = tmp_path / "names"
    names_dir.mkdir()
    child = subprocess.Popen(
        child_command(*child_file(tmp_path, SLEEPING), *xdist),
        cwd=ROOT_DIR,
        stdout=subprocess.DEVNULL,
        env={**os.environ, "FERRO_CHILD_NAMES": str(names_dir)},
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
    )
    try:
        deadline = time.monotonic() + 60
        while len(names := sorted(p.name for p in names_dir.iterdir())) < sleeping:
            assert child.poll() is None, "the child ended before its tests slept"
            assert time.monotonic() < deadline, "the child's tests never started"
            time.sleep(0.05)
        for name in names:
            assert names_starting(postgres_base_url, name)["schemas"] == [name]

        child.send_signal(signal.SIGTERM)
        code = child.wait(timeout=60)
    finally:
        child.kill()

    assert code != 0
    for name in names:
        assert names_starting(postgres_base_url, name)["schemas"] == []
