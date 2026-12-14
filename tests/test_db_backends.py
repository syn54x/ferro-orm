import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import db_backends


def test_load_env_value_reads_quoted_values(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        'IGNORED_KEY="ignore me"\nFERRO_SUPABASE_URL="postgresql://user:pass@db.supabase.co/postgres?sslmode=require"\n',
        encoding="utf-8",
    )

    assert (
        db_backends.load_env_value(env_file, "FERRO_SUPABASE_URL")
        == "postgresql://user:pass@db.supabase.co/postgres?sslmode=require"
    )


def test_get_supabase_url_prefers_environment_over_dotenv(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FERRO_SUPABASE_URL=postgresql://dotenv.example/postgres\n",
        encoding="utf-8",
    )

    assert (
        db_backends.get_supabase_url(
            {"FERRO_SUPABASE_URL": "postgresql://env.example/postgres"},
            env_file,
        )
        == "postgresql://env.example/postgres"
    )


def test_get_postgres_url_prefers_generic_setting_over_supabase(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FERRO_SUPABASE_URL=postgresql://dotenv-supabase.example/postgres\n",
        encoding="utf-8",
    )

    assert (
        db_backends.get_postgres_url(
            {
                "FERRO_POSTGRES_URL": "postgresql://generic.example/postgres",
                "FERRO_SUPABASE_URL": "postgresql://env-supabase.example/postgres",
            },
            env_file,
        )
        == "postgresql://generic.example/postgres"
    )


def test_get_postgres_url_can_force_local_provider(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FERRO_POSTGRES_URL=postgresql://dotenv.example/postgres\n",
        encoding="utf-8",
    )

    assert (
        db_backends.get_postgres_url(
            {"FERRO_POSTGRES_PROVIDER": "local"},
            env_file,
        )
        is None
    )


def test_parse_backend_option_validates_backend_names():
    assert db_backends.parse_backend_option("sqlite,postgres") == ("sqlite", "postgres")

    with pytest.raises(ValueError, match="Unsupported database backend"):
        db_backends.parse_backend_option("sqlite,mysql")


def test_backends_for_test_respects_markers_and_selected_backends():
    assert db_backends.backends_for_test(
        ("sqlite", "postgres"),
        is_backend_matrix=True,
        is_sqlite_only=False,
        is_postgres_only=False,
    ) == ("sqlite", "postgres")

    assert db_backends.backends_for_test(
        ("sqlite", "postgres"),
        is_backend_matrix=False,
        is_sqlite_only=True,
        is_postgres_only=False,
    ) == ("sqlite",)

    assert (
        db_backends.backends_for_test(
            ("sqlite",),
            is_backend_matrix=False,
            is_sqlite_only=False,
            is_postgres_only=True,
        )
        == ()
    )


def test_build_postgres_test_url_sets_search_path():
    url = db_backends.build_postgres_test_url(
        "postgresql://user:pass@db.supabase.co/postgres?sslmode=require",
        "ferro_test_schema",
    )

    assert "sslmode=require" in url
    assert "ferro_search_path=ferro_test_schema" in url


def test_build_postgres_url_from_connection_params():
    url = db_backends.build_postgres_url_from_connection_params(
        {
            "host": "127.0.0.1",
            "port": "55432",
            "user": "postgres",
            "password": "secret value",
            "dbname": "test_db",
        }
    )

    assert url == "postgresql://postgres:secret%20value@127.0.0.1:55432/test_db"


def test_a_test_role_is_named_after_its_schema():
    assert (
        db_backends.postgres_test_role_name("ferro_0123456789abcdef", "tenant")
        == "ferro_0123456789abcdef_tenant"
    )


def test_a_test_role_name_past_the_identifier_limit_is_refused():
    with pytest.raises(ValueError, match="63-byte identifier limit"):
        db_backends.postgres_test_role_name("ferro_0123456789abcdef", "x" * 41)


def test_server_lock_ids_are_stable_per_name_and_in_the_test_class():
    classid, objid = db_backends.server_lock_ids("pg_stat_statements")
    assert classid == db_backends.SERVER_LOCK_CLASS
    assert (classid, objid) == db_backends.server_lock_ids("pg_stat_statements")
    assert objid != db_backends.server_lock_ids("another object")[1]
    assert -(2**31) <= objid < 2**31


@pytest.mark.backend_matrix
@pytest.mark.postgres_only
def test_the_schema_teardown_drops_the_roles_named_after_it(
    postgres_base_url, db_schema_name, pg_role
):
    """``db_url``'s teardown drops every role ``pg_role`` named, right after
    the schema, even one left owning an object and holding a grant."""
    import psycopg

    from tests.conftest import _drop_postgres_schema

    schema = f"{db_schema_name}_td"
    role = pg_role("owner")
    assert role == f"{db_schema_name}_owner"
    with psycopg.connect(postgres_base_url, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER')
        conn.execute(f'GRANT USAGE ON SCHEMA "{db_schema_name}" TO "{role}"')
        conn.execute(f'CREATE TABLE "{schema}".owned (id int)')
        conn.execute(f'ALTER TABLE "{schema}".owned OWNER TO "{role}"')

    _drop_postgres_schema(postgres_base_url, schema, [role])

    with psycopg.connect(postgres_base_url, autocommit=True) as conn:
        left = conn.execute(
            "SELECT rolname FROM pg_roles WHERE rolname = %s", (role,)
        ).fetchall()
    assert left == []


@pytest.mark.backend_matrix
@pytest.mark.postgres_only
def test_pg_role_names_a_role_after_a_schema_of_the_tests_own_only(
    db_schema_name, pg_role
):
    assert pg_role("tenant", schema=f"{db_schema_name}_b") == (
        f"{db_schema_name}_b_tenant"
    )
    with pytest.raises(ValueError, match="this test's own schemas"):
        pg_role("tenant", schema="public")


PASSING_PROBE = "def test_probe():\n    pass\n"


def _run_suite_copy(
    tmp_path: Path, *args: str, env: dict[str, str], probe: str = PASSING_PROBE
):
    """Run ``probe`` under a copy of this suite's conftest, in a checkout
    with no ``.env``, so only ``env`` can name a Postgres server."""
    here = Path(__file__).parent
    suite = tmp_path / "tests"
    suite.mkdir()
    for name in ("__init__.py", "conftest.py", "db_backends.py"):
        shutil.copy(here / name, suite / name)
    (suite / "test_probe.py").write_text(probe)
    server_settings = {
        "FERRO_POSTGRES_URL",
        "FERRO_SUPABASE_URL",
        "FERRO_POSTGRES_PROVIDER",
    }
    clean = {k: v for k, v in os.environ.items() if k not in server_settings}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "tests", *args],
        cwd=tmp_path,
        env={**clean, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_a_run_naming_postgres_with_no_server_is_refused_up_front(tmp_path: Path):
    run = _run_suite_copy(tmp_path, "--db-backends=sqlite,postgres", env={})

    assert run.returncode == pytest.ExitCode.USAGE_ERROR, run.stdout + run.stderr
    assert "test_probe" not in run.stdout
    assert (
        "--db-backends names postgres, but no Postgres server is configured"
        in run.stderr
    )
    assert "FERRO_POSTGRES_URL" in run.stderr
    assert ".env" in run.stderr
    assert "drop postgres from --db-backends" in run.stderr


def test_a_run_naming_an_unreachable_postgres_is_refused_up_front(tmp_path: Path):
    run = _run_suite_copy(
        tmp_path,
        "--db-backends=sqlite,postgres",
        env={"FERRO_POSTGRES_URL": "postgresql://ferro:hunter2@127.0.0.1:1/ferro"},
    )

    assert run.returncode == pytest.ExitCode.USAGE_ERROR, run.stdout + run.stderr
    assert "cannot reach the Postgres server" in run.stderr
    assert "hunter2" not in run.stdout + run.stderr


def test_a_default_run_needs_no_postgres_server(tmp_path: Path):
    run = _run_suite_copy(tmp_path, env={})

    assert run.returncode == pytest.ExitCode.OK, run.stdout + run.stderr
    assert "1 passed" in run.stdout


def test_a_run_may_name_postgres_for_the_local_provider(tmp_path: Path):
    """``FERRO_POSTGRES_PROVIDER=local`` asks pytest-postgresql for a server,
    which it starts when the first Postgres test asks for one."""
    run = _run_suite_copy(
        tmp_path,
        "--db-backends=sqlite,postgres",
        env={"FERRO_POSTGRES_PROVIDER": "local"},
    )

    assert run.returncode == pytest.ExitCode.OK, run.stdout + run.stderr


POSTGRES_PROBE = """
import pytest

pytestmark = pytest.mark.postgres_only


def test_probe(db_url):
    pass
"""


def test_a_local_server_that_cannot_start_fails_the_test(tmp_path: Path):
    run = _run_suite_copy(
        tmp_path,
        "--db-backends=postgres",
        f"--postgresql-exec={shutil.which('false')}",
        env={"FERRO_POSTGRES_PROVIDER": "local"},
        probe=POSTGRES_PROBE,
    )

    assert run.returncode == pytest.ExitCode.TESTS_FAILED, run.stdout + run.stderr
    assert "pytest-postgresql could not start a local Postgres server" in run.stdout
    assert "1 error" in run.stdout


LOCAL_SERVER_PROBE = """
import os
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

import pytest

pytestmark = pytest.mark.postgres_only


@pytest.fixture(scope="session")
def postgresql_proc():
    # Stands in for the server pytest-postgresql would start.
    url = urlparse(os.environ["OUTER_POSTGRES_URL"])
    return SimpleNamespace(
        host=url.hostname,
        port=url.port,
        user=unquote(url.username),
        password=unquote(url.password or ""),
    )


def test_probe(db_url, postgres_base_url):
    # Compared first, so a failure prints no URL.
    same = os.environ.get("FERRO_POSTGRES_URL") == postgres_base_url
    assert same, "FERRO_POSTGRES_URL is not the local server's URL"
    assert "FERRO_POSTGRES_PROVIDER" not in os.environ
"""


@pytest.mark.backend_matrix
@pytest.mark.postgres_only
def test_the_local_servers_url_is_what_every_reader_of_the_setting_gets(
    tmp_path: Path, postgres_base_url: str
):
    """A child session or a docs output reads FERRO_POSTGRES_URL, so under
    the local provider it reaches the server pytest-postgresql started."""
    run = _run_suite_copy(
        tmp_path,
        "--db-backends=postgres",
        env={
            "FERRO_POSTGRES_PROVIDER": "local",
            "OUTER_POSTGRES_URL": postgres_base_url,
        },
        probe=LOCAL_SERVER_PROBE,
    )

    assert run.returncode == pytest.ExitCode.OK, run.stdout + run.stderr
