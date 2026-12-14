import asyncio
import logging
import os
import signal
import sys
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from ferro import version
from tests.db_backends import (
    LOCAL_POSTGRES_PROVIDER,
    backends_for_test,
    build_postgres_url_from_connection_params,
    build_postgres_test_url,
    get_postgres_url,
    has_pytest_postgresql,
    parse_backend_option,
    postgres_test_role_name,
    server_lock_ids,
)

ROOT_DIR = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT_DIR / ".env"


def pytest_addoption(parser):
    parser.addoption(
        "--db-backends",
        action="store",
        default="sqlite",
        help="Comma-separated database backends to use for backend_matrix tests: sqlite,postgres.",
    )
    parser.addoption(
        "--shard",
        action="store",
        default="1/1",
        help="Run the i-th of n equal slices of the collected tests, as i/n.",
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Keep every ``count``-th test from ``index - 1`` on, in node-id order, so
    ``--shard 1/2`` and ``--shard 2/2`` on two runners are the whole suite once."""
    index, count = (int(part) for part in config.getoption("--shard").split("/"))
    if count == 1:
        return
    items.sort(key=lambda item: item.nodeid)
    kept = items[index - 1 :: count]
    config.hook.pytest_deselected(
        items=[item for item in items if item not in set(kept)]
    )
    items[:] = kept


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "backend_matrix: run this test against each selected database backend.",
    )
    config.addinivalue_line(
        "markers",
        "sqlite_only: run this test only against SQLite.",
    )
    config.addinivalue_line(
        "markers",
        "postgres_only: run this test only against Postgres.",
    )
    # SIGTERM ends the session the way Ctrl-C does, so fixture teardown runs
    # and a stopped run drops its Postgres schema.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _interrupt_session)


# The xdist workers of this session, for the controller to pass SIGTERM on to.
_WORKER_PIDS: list[int] = []


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_newgateway(gateway) -> None:
    _WORKER_PIDS.append(gateway._rinfo().pid)


def _interrupt_session(signum, frame):
    """End the session as Ctrl-C does. A terminal sends Ctrl-C to the workers
    too; SIGTERM reaches one process, so the controller passes it on, or
    xdist would stop its workers mid-test with no teardown."""
    for pid in _WORKER_PIDS:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    raise KeyboardInterrupt("pytest received SIGTERM")


def pytest_sessionstart(session: pytest.Session) -> None:
    """Refuse a run that names Postgres with no server to give it, then sweep
    what killed runs left on the server, once per session."""
    import psycopg

    config = session.config
    if hasattr(config, "workerinput"):  # an xdist worker: the controller checked
        return
    if "postgres" not in _selected_backends(config):
        return
    if os.environ.get("FERRO_POSTGRES_PROVIDER") == LOCAL_POSTGRES_PROVIDER:
        if not has_pytest_postgresql():
            raise pytest.UsageError(
                "FERRO_POSTGRES_PROVIDER=local needs pytest-postgresql: "
                "run `uv sync`, or unset FERRO_POSTGRES_PROVIDER and set "
                "FERRO_POSTGRES_URL."
            )
        return
    base_url = _available_postgres_url()
    if base_url is None:
        raise pytest.UsageError(
            "--db-backends names postgres, but no Postgres server is configured. "
            "Set FERRO_POSTGRES_URL to a server's URL, or put "
            "FERRO_POSTGRES_URL=<url> in .env at the root of your checkout; "
            "or drop postgres from --db-backends."
        )
    try:
        _connect_postgres_admin(base_url).close()
    except psycopg.OperationalError as exc:
        raise pytest.UsageError(
            "--db-backends names postgres, but the tests cannot reach the "
            f"Postgres server: {exc}. Start the server "
            "or correct FERRO_POSTGRES_URL (in your environment or in .env at "
            "the root of your checkout); or drop postgres from --db-backends."
        ) from None
    config._ferro_swept_names = _sweep_stale_postgres_names(base_url)


def pytest_report_header(config: pytest.Config) -> str | None:
    swept = getattr(config, "_ferro_swept_names", None)
    if not swept:
        return None
    return f"ferro: dropped {len(swept)} leftover Postgres test schemas of killed runs"


def _selected_backends(config: pytest.Config) -> tuple[str, ...]:
    try:
        return parse_backend_option(config.getoption("--db-backends"))
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc


def _available_postgres_url() -> str | None:
    return get_postgres_url(dict(os.environ), ENV_FILE)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "db_url" not in metafunc.fixturenames:
        return

    selected_backends = _selected_backends(metafunc.config)
    test_backends = backends_for_test(
        selected_backends,
        is_backend_matrix=metafunc.definition.get_closest_marker("backend_matrix")
        is not None,
        is_sqlite_only=metafunc.definition.get_closest_marker("sqlite_only")
        is not None,
        is_postgres_only=metafunc.definition.get_closest_marker("postgres_only")
        is not None,
    )

    if not test_backends:
        metafunc.parametrize(
            "db_url",
            [
                pytest.param(
                    None,
                    marks=pytest.mark.skip(
                        reason="--db-backends does not name postgres.",
                    ),
                )
            ],
            indirect=True,
            ids=["postgres"],
        )
        return

    metafunc.parametrize("db_url", test_backends, indirect=True, ids=test_backends)


def _connect_postgres_admin(base_url: str):
    import psycopg

    return psycopg.connect(base_url, autocommit=True)


def _create_postgres_schema(base_url: str, schema_name: str) -> None:
    with _connect_postgres_admin(base_url) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
        conn.execute(f'CREATE SCHEMA "{schema_name}"')


def _drop_postgres_role(conn, role: str) -> None:
    exists = conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
    ).fetchone()
    if exists is None:
        return
    conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE usename = %s AND pid <> pg_backend_pid()",
        (role,),
    )
    conn.execute(f'DROP OWNED BY "{role}"')
    conn.execute(f'DROP ROLE "{role}"')


def _drop_postgres_schema(
    base_url: str, schema_name: str, roles: Iterable[str] = ()
) -> None:
    """Drop the test's schema, then every role the test was handed
    (:func:`pg_role`): a role is server-global, so it goes with the schema
    it is named after rather than with whatever the test's body reached."""
    with _connect_postgres_admin(base_url) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
        for role in roles:
            _drop_postgres_role(conn, role)


# A test schema's name: ``ferro_t`` and 15 hex digits. Every name of this form
# was made under the lock protocol below, which is what lets the sweep drop
# one whose lock is free. A harness from before the protocol named its schemas
# ``ferro_<16 hex>`` and held no lock, so a name of that form may belong to a
# running test of an older checkout and is never swept.
_TEST_NAME = "ferro_t[0-9a-f]{15}"


def _try_postgres_name_lock(conn, name: str) -> bool:
    """Try the session advisory lock of a test schema's name on ``conn``.

    A Postgres test holds it from before its schema exists until the schema,
    its roles and its database are dropped, and Postgres releases it when the
    connection ends, whatever ended it. So a name whose lock is free belongs
    to no live process.
    """
    [(locked,)] = conn.execute(
        "SELECT pg_try_advisory_lock(%s, %s)", server_lock_ids(name)
    ).fetchall()
    return locked


def _claim_postgres_schema_name(base_url: str):
    """Draw a test schema name and lock it (:func:`_try_postgres_name_lock`).

    Returns the name and the connection that holds its lock. The connection is
    to the base database, since advisory locks are per database; closing it
    releases the name.
    """
    conn = _connect_postgres_admin(base_url)
    while True:
        name = f"ferro_t{uuid.uuid4().hex[:15]}"
        if _try_postgres_name_lock(conn, name):
            return name, conn


def _sweep_stale_postgres_names(base_url: str) -> list[str]:
    """Drop every test schema, role and per-test database no live run owns.

    A test's names start with its schema's name (``_TEST_NAME``): the
    schema, schemas and roles named ``<name>_<suffix>``, and a database of
    the same name (:func:`own_database_url`). A run that is killed drops none
    of them. For each such name on the server this takes the name's lock
    (:func:`_try_postgres_name_lock`): a name it can lock has no live owner
    and everything under it is dropped; a name it cannot lock belongs to a
    running test and is left alone. Any other name is never touched: a
    hand-made ``ferro_scratch_m4``, or the ``ferro_<16 hex>`` of a checkout
    from before the lock, whose running tests hold none.

    Returns the names it swept.
    """
    swept = []
    with _connect_postgres_admin(base_url) as conn:
        names = conn.execute(
            "SELECT DISTINCT left(name, 22) FROM ("
            " SELECT nspname AS name, true AS whole, true AS prefixed"
            " FROM pg_namespace"
            " UNION ALL SELECT datname, true, false FROM pg_database"
            " UNION ALL SELECT rolname, false, true FROM pg_roles"
            ") AS named"
            " WHERE (whole AND name ~ %s) OR (prefixed AND name ~ %s)"
            " ORDER BY 1",
            (f"^{_TEST_NAME}$", f"^{_TEST_NAME}_"),
        ).fetchall()
        for (name,) in names:
            if not _try_postgres_name_lock(conn, name):
                continue
            try:
                conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                schemas = conn.execute(
                    "SELECT nspname FROM pg_namespace"
                    " WHERE nspname = %s OR left(nspname, 23) = %s",
                    (name, f"{name}_"),
                ).fetchall()
                for (schema,) in schemas:
                    conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                roles = conn.execute(
                    "SELECT rolname FROM pg_roles WHERE left(rolname, 23) = %s",
                    (f"{name}_",),
                ).fetchall()
                for (role,) in roles:
                    _drop_postgres_role(conn, role)
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s, %s)", server_lock_ids(name))
            swept.append(name)
    return swept


@pytest.fixture(scope="session")
def postgres_server_url(request: pytest.FixtureRequest) -> Iterator[str]:
    """The URL of the Postgres server this session tests against.

    Under ``FERRO_POSTGRES_PROVIDER=local``, pytest-postgresql starts the
    server, and its URL stands in for that setting as ``FERRO_POSTGRES_URL``
    for the rest of the session, so a child session or any other reader of
    the setting reaches the same server.
    """
    url = _available_postgres_url()
    if url is not None:
        yield url
        return
    if os.environ.get("FERRO_POSTGRES_PROVIDER") != LOCAL_POSTGRES_PROVIDER:
        # Only a test that needs Postgres in a run that does not name it
        # gets here: a run naming postgres is refused at session start.
        pytest.skip("FERRO_POSTGRES_URL is not set: this test needs Postgres")
    try:
        server = request.getfixturevalue("postgresql_proc")
    except Exception as exc:
        pytest.fail(
            "pytest-postgresql could not start a local Postgres server. "
            "Install the Postgres server binaries, or unset "
            "FERRO_POSTGRES_PROVIDER and set FERRO_POSTGRES_URL. "
            f"Original error: {exc}"
        )
    url = build_postgres_url_from_connection_params(
        {
            "host": server.host,
            "port": str(server.port),
            "user": server.user,
            "password": server.password,
            "dbname": "postgres",
        }
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FERRO_POSTGRES_URL", url)
        patch.delenv("FERRO_POSTGRES_PROVIDER")
        yield url


# This fixture ensures the Rust binary is actually loaded and working
@pytest.fixture(scope="session", autouse=True)
def check_engine():
    """Verify that the Rust binary is compiled and accessible."""
    try:
        v = version()
        print(f"\n✅ Ferro Engine Verified: {v}")
    except ImportError:
        pytest.fail("Ferro binary not found. Run 'uv run maturin develop' first.")


@pytest.fixture(scope="session")
def event_loop():
    """Create a persistent event loop for the test session."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="function")
def db_url(request: pytest.FixtureRequest, tmp_path: Path):
    backend = getattr(request, "param", "sqlite")

    if backend == "sqlite":
        request.node._ferro_db_schema = None
        db_file = tmp_path / f"{request.node.name}.db"
        yield f"sqlite:{db_file}?mode=rwc"
        return

    base_url = request.getfixturevalue("postgres_server_url")

    # The name's lock is held until everything named after it is dropped:
    # it is what keeps another session's sweep off a running test.
    schema_name, name_lock = _claim_postgres_schema_name(base_url)
    request.node._ferro_db_schema = schema_name
    request.node._ferro_postgres_base_url = base_url
    request.node._ferro_pg_roles = []

    try:
        _create_postgres_schema(base_url, schema_name)
        yield build_postgres_test_url(base_url, schema_name)
    finally:
        from ferro import reset_engine

        try:
            reset_engine()
            _drop_postgres_schema(base_url, schema_name, request.node._ferro_pg_roles)
        finally:
            name_lock.close()


@pytest.fixture(scope="function")
def pg_role(request: pytest.FixtureRequest, db_url: str | None) -> Callable[..., str]:
    """Name a role for this Postgres test: ``pg_role("tenant")`` is
    ``<schema>_tenant`` (:func:`postgres_test_role_name`).

    ``schema=`` names it after another schema the test made for itself (a
    second tenant), which must carry the test's schema name as its prefix.
    The test creates the role itself (its attributes are the test's
    business); ``db_url`` drops it — owned objects and grants first — right
    after the test's schema, whether the test's own teardown ran or not.
    """
    schema_name = getattr(request.node, "_ferro_db_schema", None)

    def name(label: str, *, schema: str | None = None) -> str:
        if schema_name is None:
            raise RuntimeError("pg_role names roles for Postgres tests only")
        owner = schema or schema_name
        if not owner.startswith(schema_name):
            raise ValueError(
                f"pg_role(schema={owner!r}): name roles after this test's own "
                f"schemas, which start with {schema_name!r}"
            )
        role = postgres_test_role_name(owner, label)
        if role not in request.node._ferro_pg_roles:
            request.node._ferro_pg_roles.append(role)
        return role

    return name


@pytest.fixture(scope="function")
def postgres_base_url(request: pytest.FixtureRequest, db_url: str | None) -> str | None:
    if db_url is None or not (
        db_url.startswith("postgres://") or db_url.startswith("postgresql://")
    ):
        return None
    return getattr(request.node, "_ferro_postgres_base_url", _available_postgres_url())


@pytest.fixture(scope="function")
def db_schema_name(request: pytest.FixtureRequest, db_url: str | None) -> str | None:
    if db_url is None or not (
        db_url.startswith("postgres://") or db_url.startswith("postgresql://")
    ):
        return None
    return getattr(request.node, "_ferro_db_schema", None)


@pytest.fixture(scope="function")
def own_database_url(
    db_url: str | None, postgres_base_url: str | None, db_schema_name: str | None
) -> Iterator[str]:
    """A Postgres URL for a database this test alone owns, dropped afterwards.

    Use it for a test that changes something the whole database shares, such
    as a privilege on a ``pg_catalog`` function: ``db_url`` isolates a test by
    schema, so such a change would reach every other xdist worker's test.
    The database and a schema of the same name are created from the test's
    schema name; ``reset_engine()`` runs before the drop at teardown.
    """
    from urllib.parse import urlparse, urlunparse

    from ferro import reset_engine

    if postgres_base_url is None or db_schema_name is None:
        raise RuntimeError("own_database_url is for Postgres tests only")

    with _connect_postgres_admin(postgres_base_url) as conn:
        conn.execute(f'CREATE DATABASE "{db_schema_name}"')
    try:
        own_base = urlunparse(
            urlparse(postgres_base_url)._replace(path=f"/{db_schema_name}")
        )
        _create_postgres_schema(own_base, db_schema_name)
        yield build_postgres_test_url(own_base, db_schema_name)
    finally:
        reset_engine()
        with _connect_postgres_admin(postgres_base_url) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{db_schema_name}" WITH (FORCE)')


@pytest.fixture(scope="function")
def db_backend(db_url: str) -> str:
    if db_url.startswith("postgres://") or db_url.startswith("postgresql://"):
        return "postgres"
    return "sqlite"


@pytest.fixture(scope="function")
async def db_engine():
    """Compatibility fixture for older tests that only need a SQLite URL."""
    yield "sqlite::memory:"


@pytest.fixture(autouse=True)
def cleanup_models():
    """Reset the engine between tests. Registry is not cleared so module-level
    models (e.g. in test_documentation_features) remain registered; tests that
    need a clean registry call clear_registry() in their own fixture."""
    from ferro import reset_engine

    yield
    reset_engine()


@pytest.fixture()
def clean_registry():
    """Fully wipe every per-model store before and after the test.

    Shared home for the registry-wipe pattern that several suites previously
    hand-rolled (e.g. ``test_ir_vectors_contract``'s ``clean_model_registry``,
    the ``test_registry_entrypoints`` guard). Threading a newly added store into
    the reset now happens once here instead of in each copy.
    """
    from ferro import clear_registry, reset_engine
    from ferro.registry import REGISTRY

    def _wipe() -> None:
        reset_engine()
        clear_registry()
        REGISTRY.reset_for_test()
        from ferro.ir.compiler import reset_schema_ir_compile_count_for_test

        reset_schema_ir_compile_count_for_test()

    _wipe()
    yield
    _wipe()


def _imported_from(module: object, root: str) -> bool:
    """Whether ``module`` was loaded from a file (or, a namespace package,
    a directory) under ``root``."""
    prefix = os.path.realpath(root) + os.sep
    locations = [getattr(module, "__file__", None)]
    locations.extend(getattr(module, "__path__", None) or [])
    return any(
        isinstance(location, str) and os.path.realpath(location).startswith(prefix)
        for location in locations
    )


@contextmanager
def imports_isolated_under(root: str | os.PathLike[str]) -> Iterator[None]:
    """Restore ``sys.path`` on exit and drop the modules imported meanwhile
    from under ``root`` (a test's temporary projects), and only those.

    A module imported meanwhile from anywhere else — ferro's own lazily
    imported submodules, Alembic, SQLAlchemy's dialects — stays loaded.
    Dropping it splits the process into two copies of that module: the
    package attribute still names the old one (``ferro.migrations.alembic``
    stays bound on ``ferro.migrations``), while the next ``import`` builds a
    new one. When that module is ``alembic.autogenerate.compare``, the new
    copy carries a fresh ``comparators`` dispatcher on which ferro's
    comparator was never registered, so every later autogenerate in the
    process silently writes stock Alembic ops for ferro's tables.
    """
    path = list(sys.path)
    before = set(sys.modules)
    try:
        yield
    finally:
        sys.path[:] = path
        for name in set(sys.modules) - before:
            if _imported_from(sys.modules[name], os.fspath(root)):
                del sys.modules[name]


@pytest.fixture
def isolated_imports(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """:func:`imports_isolated_under` every temporary directory of the session."""
    with imports_isolated_under(tmp_path_factory.getbasetemp()):
        yield


@pytest.fixture(autouse=True)
def _ferro_registry_isolation(request: pytest.FixtureRequest):
    """Give each test its own module's models, and put the registry back after.

    Inside a test the registry holds the models its module declares, the ones
    its module imports by name and every model declared outside a test module.
    Another test module's models are taken out for the test and restored with
    the snapshot, as are the models the test declares in its body.

    An xdist worker imports every test module, so without this each test that
    connects with ``auto_migrate=True`` built a table for every module-level
    model in the suite: about 114 tables, and a schema drop that held about
    1,600 locks, which overran a default Postgres's lock table at 14 workers.
    A test that needs another module's model imports it by name. See
    ``docs/solutions/patterns/test-model-isolation.md``.
    """
    from ferro.registry import REGISTRY

    if REGISTRY.is_dirty():
        import ferro

        # Resolve every imported model's relations once: a pending
        # many-to-many of a model removed below would fail the next connect.
        ferro.ensure_resolved_modelset()
    snapshot = REGISTRY.snapshot()
    module = getattr(request, "module", None)
    if module is not None:
        imported = {id(value) for value in vars(module).values()}
        for identity, cls in list(REGISTRY.models().items()):
            declared_in = cls.__module__
            in_another_test_module = declared_in != module.__name__ and (
                declared_in.rsplit(".", 1)[-1].startswith("test_")
            )
            if in_another_test_module and id(cls) not in imported:
                REGISTRY.deregister(identity)
    yield
    # Wholesale restore covers every store: the models taken out above come
    # back, and function-local models drop with their envelope and
    # fingerprint entries.
    REGISTRY.restore(snapshot)


class _StatementRecords(logging.Handler):
    """Keeps every record it handles, in order."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def statement_records() -> Iterator[list[logging.LogRecord]]:
    """The statement log of this test: every record on ``ferro.sql``, in the
    order the statements finished, with ``ferro.sql`` at ``DEBUG`` for the
    test's duration."""
    logger = logging.getLogger("ferro.sql")
    handler = _StatementRecords()
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
