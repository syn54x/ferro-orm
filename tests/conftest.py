import asyncio
import logging
import os
import sys
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from ferro import version
from tests.db_backends import (
    backends_for_test,
    build_postgres_url_from_connection_params,
    build_postgres_test_url,
    get_postgres_url,
    has_pytest_postgresql,
    parse_backend_option,
    postgres_test_role_name,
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


def _selected_backends(config: pytest.Config) -> tuple[str, ...]:
    try:
        return parse_backend_option(config.getoption("--db-backends"))
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc


def _available_postgres_url() -> str | None:
    return get_postgres_url(dict(os.environ), ENV_FILE)


def _has_postgres_provider() -> bool:
    return bool(_available_postgres_url()) or has_pytest_postgresql()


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
        has_postgres_url=_has_postgres_provider(),
    )

    if not test_backends:
        metafunc.parametrize(
            "db_url",
            [
                pytest.param(
                    None,
                    marks=pytest.mark.skip(
                        reason="No Postgres provider is configured for Postgres-backed tests.",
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


def _drop_postgres_schema(
    base_url: str, schema_name: str, roles: Iterable[str] = ()
) -> None:
    """Drop the test's schema, then every role the test was handed
    (:func:`pg_role`): a role is server-global, so it goes with the schema
    it is named after rather than with whatever the test's body reached."""
    with _connect_postgres_admin(base_url) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
        for role in roles:
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone()
            if exists is None:
                continue
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE usename = %s AND pid <> pg_backend_pid()",
                (role,),
            )
            conn.execute(f'DROP OWNED BY "{role}"')
            conn.execute(f'DROP ROLE "{role}"')


def _pytest_postgresql_base_url(request: pytest.FixtureRequest) -> str:
    try:
        conn = request.getfixturevalue("postgresql")
    except Exception as exc:
        pytest.skip(
            "pytest-postgresql could not start local Postgres. "
            "Install Postgres server binaries or set FERRO_POSTGRES_URL. "
            f"Original error: {exc}"
        )

    return build_postgres_url_from_connection_params(conn.info.get_parameters())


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

    base_url = _available_postgres_url() or _pytest_postgresql_base_url(request)
    if not base_url:
        pytest.skip("No Postgres provider is configured for Postgres-backed tests.")

    schema_name = f"ferro_{uuid.uuid4().hex[:16]}"
    _create_postgres_schema(base_url, schema_name)
    request.node._ferro_db_schema = schema_name
    request.node._ferro_postgres_base_url = base_url
    request.node._ferro_pg_roles = []

    try:
        yield build_postgres_test_url(base_url, schema_name)
    finally:
        from ferro import reset_engine

        reset_engine()
        _drop_postgres_schema(base_url, schema_name, request.node._ferro_pg_roles)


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
