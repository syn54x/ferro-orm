"""Claim: a guide-style app saves and reads Ferro rows through `with TestClient(app)`.

The app connects in its own lifespan and opens a session per request (FastAPI:
an app-level `yield` dependency; Litestar: middleware), so the example the DTO
guide shows runs as written under each framework's sync test client.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

import ferro
from ferro import Field, Model

pytest.importorskip("fastapi")
pytest.importorskip("litestar")


class GuideNote(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str


WIRED = False  # the proposed change, not yet made: no session per request


def _fastapi_app():
    from fastapi import Depends, FastAPI

    @asynccontextmanager
    async def lifespan(_app):
        await ferro.connect("sqlite::memory:", auto_migrate=True)
        yield

    async def session():
        async with ferro.engines.session():
            yield

    deps = [Depends(session)] if WIRED else []
    app = FastAPI(lifespan=lifespan, dependencies=deps)

    @app.post("/notes")
    async def create(payload: dict):
        note = GuideNote(title=payload["title"])
        await note.save()
        return {"id": note.id}

    @app.get("/notes/{pk}")
    async def read(pk: int):
        return (await GuideNote.get(pk)).model_dump()

    return app


def _litestar_app():
    from litestar import Litestar, get, post
    from litestar.middleware import ASGIMiddleware

    class SessionMiddleware(ASGIMiddleware):
        async def handle(self, scope, receive, send, next_app):
            async with ferro.engines.session():
                await next_app(scope, receive, send)

    async def connect() -> None:
        await ferro.connect("sqlite::memory:", auto_migrate=True)

    @post("/notes")
    async def create(data: dict) -> dict:
        note = GuideNote(title=data["title"])
        await note.save()
        return {"id": note.id}

    @get("/notes/{pk:int}")
    async def read(pk: int) -> dict:
        return (await GuideNote.get(pk)).model_dump()

    return Litestar(
        route_handlers=[create, read],
        on_startup=[connect],
        middleware=[SessionMiddleware()] if WIRED else [],
    )


def test_fastapi_app_saves_and_reads_through_a_sync_test_client():
    from fastapi.testclient import TestClient

    with TestClient(_fastapi_app(), raise_server_exceptions=False) as client:
        created = client.post("/notes", json={"title": "Hello"})
        assert created.status_code == 200, created.text
        read = client.get(f"/notes/{created.json()['id']}")
        assert read.json() == {"id": created.json()["id"], "title": "Hello"}


def test_litestar_app_saves_and_reads_through_a_sync_test_client():
    from litestar.testing import TestClient

    with TestClient(app=_litestar_app()) as client:
        created = client.post("/notes", json={"title": "Hello"})
        assert created.status_code == 201, created.text
        read = client.get(f"/notes/{created.json()['id']}")
        assert read.json() == {"id": created.json()["id"], "title": "Hello"}
