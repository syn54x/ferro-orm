"""Two costs a one-row `get` no longer pays.

```python
async with engines.session():            # transaction delivery, the default
    parcel = await Parcel.get(1)
# leaving the block: _core.close_session(...) returns None, nothing is awaited
```

A session holding no pinned connection has nothing to reset, so its close
hands back no awaitable; only a `connection`-delivery session that pinned one
gets the reset future. And a query terminal sends through a pair built once,
at import, so `send` runs on no terminal call.
"""

from typing import Annotated, Any

import pytest

import ferro
import ferro.query.builder as builder_module
import ferro.session as session_module
from ferro import PoolConfig, engines
from ferro.base import FerroField


class Parcel(ferro.Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    label: str
    weight: int = 0


def _record_close_results(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Wrap `_core.close_session` so each value it returns is recorded."""
    returned: list[Any] = []
    close = session_module._core_close_session

    def recording(session_id: str, connection_name: str) -> Any:
        result = close(session_id, connection_name)
        returned.append(result)
        return result

    monkeypatch.setattr(session_module, "_core_close_session", recording)
    return returned


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_closing_a_session_with_no_pinned_connection_returns_no_awaitable(
    db_url, monkeypatch
):
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await Parcel(id=1, label="box").save()

    returned = _record_close_results(monkeypatch)
    async with engines.session():
        parcel = await Parcel.get(1)

    assert parcel.label == "box"
    assert returned == [None]


@pytest.mark.asyncio
@pytest.mark.postgres_only
async def test_closing_a_pinned_session_returns_the_reset_awaitable(
    db_url, monkeypatch
):
    await ferro.connect(
        db_url,
        auto_migrate=True,
        pool=PoolConfig(max_connections=2, settings_delivery="connection"),
    )

    returned = _record_close_results(monkeypatch)
    async with engines.session(settings={"myapp.tenant_id": "acme"}):
        assert await Parcel.where(lambda parcel: parcel.id == 1).first() is None

    assert len(returned) == 1
    assert returned[0] is not None


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_every_terminal_sends_without_building_a_send_pair(
    db_url, monkeypatch
):
    await ferro.connect(db_url, auto_migrate=True)

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a terminal call built a send pair")

    monkeypatch.setattr(builder_module, "send", refuse)

    async with engines.session():
        await Parcel(id=1, label="box", weight=3).save()
        await Parcel(id=2, label="crate", weight=9).save()

        heavy = Parcel.where(lambda parcel: parcel.weight > 5)
        light = Parcel.where(lambda parcel: parcel.weight < 5)
        labels = Parcel.select(lambda parcel: parcel.label)

        for rendered in (
            await heavy.all.sql(),
            await heavy.first.sql(),
            await heavy.count.sql(),
            await heavy.exists.sql(),
            await heavy.update.sql(weight=10),
            await light.delete.sql(),
            await labels.all.sql(),
        ):
            assert '"parcel"' in rendered.sql

        assert [parcel.id for parcel in await heavy.all()] == [2]
        assert (await heavy.first()).id == 2
        assert await heavy.count() == 1
        assert await heavy.exists() is True
        assert sorted(row.label for row in await labels.all()) == ["box", "crate"]
        assert await heavy.update(weight=10) == 1
        assert await light.delete() == 1
        assert [parcel.id for parcel in await Parcel.select().all()] == [2]
