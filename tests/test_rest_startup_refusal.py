"""Proof prototype for #1152: the SQLite row-security refusal runs at app start.

Claim: when the app connects Ferro to SQLite in its own startup (FastAPI's
lifespan, Litestar's on_startup), Ferro's once-per-app startup check
(`install(app)` on FastAPI, `FerroPlugin` on Litestar) runs after that startup,
sees the SQLite connection, and refuses a router whose resource is over a
model with row security and no scope, before any request is served. If the
check ran before the app's startup, no connection would exist yet and nothing
would be refused.
"""

import re
from contextlib import asynccontextmanager
from typing import Any, ClassVar

import pytest

import ferro
import ferro.rest.fastapi as fastapi_piece
from ferro import Field, Model, Read, RowPolicy, RowSecurity
from ferro.rest import Resource

pytestmark = [
    pytest.mark.filterwarnings("ignore:Core Pydantic V1 functionality"),
    pytest.mark.filterwarnings("ignore::UserWarning"),
]


def _raised_type_error(info: pytest.ExceptionInfo[BaseException]) -> str:
    """The TypeError the startup raised, unwrapped from a test client's exception group."""
    error = info.value
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    assert isinstance(error, TypeError), repr(error)
    return str(error)


def _ledger_resource() -> Resource:
    class StartLedger(Model):
        __ferro_dtos__ = {
            "StartLedgerCard": Read(lambda start_ledger: (start_ledger.id, start_ledger.title)),
        }
        __ferro_rls__: ClassVar = RowSecurity(
            RowPolicy(column="tenant_id", setting="app.tenant_id")
        )

        id: int | None = Field(default=None, primary_key=True)
        tenant_id: int
        title: str

    return Resource(StartLedger, read=StartLedger.dtos()["StartLedgerCard"])


def test_fastapi_install_refuses_at_startup_after_the_app_connects(tmp_path):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    router_class: Any = getattr(fastapi_piece, "FastAPIRouter", None)
    assert router_class is not None, "ferro.rest.fastapi has no FastAPIRouter"
    resource = _ledger_resource()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await ferro.connect(f"sqlite:{tmp_path / 'fa.db'}?mode=rwc", auto_migrate=True)
        yield

    parent = APIRouter(prefix="/api")
    parent.include_router(router_class(resource, prefix="/ledgers"))
    app = FastAPI(lifespan=lifespan)
    app.include_router(parent)
    fastapi_piece.install(app)

    with pytest.raises(BaseException) as info:
        with TestClient(app):
            pass
    assert re.search(r"StartLedger.*row security.*scope=", _raised_type_error(info))


@pytest.mark.parametrize("style", ["on_startup", "lifespan"])
def test_ferro_plugin_refuses_at_startup_after_the_app_connects(tmp_path, style):
    from litestar import Litestar
    from litestar.testing import TestClient

    from ferro.rest.litestar import FerroPlugin, LitestarRouter

    resource = _ledger_resource()

    async def connect() -> None:
        await ferro.connect(f"sqlite:{tmp_path / 'ls.db'}?mode=rwc", auto_migrate=True)

    @asynccontextmanager
    async def lifespan(app: Litestar):
        await connect()
        yield

    hooks: dict[str, Any] = (
        {"on_startup": [connect]} if style == "on_startup" else {"lifespan": [lifespan]}
    )
    app = Litestar(
        [LitestarRouter(resource, path="/ledgers")], plugins=[FerroPlugin()], **hooks
    )

    with pytest.raises(BaseException) as info:
        with TestClient(app=app):
            pass
    assert re.search(r"StartLedger.*row security.*scope=", _raised_type_error(info))
