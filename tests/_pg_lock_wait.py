"""Wait until a Postgres backend blocks on a lock, so a race test runs the race it names.

A race test holds a row in one transaction and sends a statement that must
wait on it. Sleeping before the holder commits only guesses that the
statement has arrived: on a slow runner it arrives after the commit, never
waits, and the test passes with no race. These helpers watch the waiting
backend instead.

```python
url, name = named_url(db_url)
await ferro.connect(url, auto_migrate=True)
...
async with engines.session(), transaction():
    await Article.where(lambda article: article.id == 1).update(tenant_id=8)
    deleting = asyncio.create_task(delete_it())
    await until_a_backend_waits_on_a_lock(name)
# the commit here is the one the delete waited for
```
"""

import asyncio
import contextlib
import uuid

from ferro.raw import execute, fetch_one


def named_url(db_url: str) -> tuple[str, str]:
    """`db_url` with a Postgres `application_name` no other test uses, and that name.

    Every backend the returned URL opens carries the name, so a test watches
    its own backends and never another test's.
    """
    name = f"ferro_race_{uuid.uuid4().hex[:12]}"
    separator = "&" if "?" in db_url else "?"
    return f"{db_url}{separator}application_name={name}", name


async def a_backend_waits_on_a_lock(name: str) -> bool:
    """Whether a backend whose `application_name` is `name` waits on a lock now.

    Run it inside a session. Postgres keeps one activity snapshot per
    transaction, so the snapshot is cleared first and a poll inside a
    transaction sees each change.
    """
    await execute("SELECT pg_stat_clear_snapshot()")
    row = await fetch_one(
        "SELECT count(*) AS n FROM pg_stat_activity "
        "WHERE application_name = $1 AND wait_event_type = 'Lock'",
        name,
    )
    return bool(row and row["n"])


async def until_a_backend_waits_on_a_lock(
    name: str, *, unless: asyncio.Event | None = None, timeout: float = 10.0
) -> None:
    """Return once a backend named `name` waits on a lock, or once `unless` is set.

    Run it inside a session.

    Raises:
        AssertionError: Neither happened within `timeout` seconds; it names
            the backend it waited for.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not (unless is not None and unless.is_set()):
        if await a_backend_waits_on_a_lock(name):
            return
        if loop.time() > deadline:
            raise AssertionError(
                f"no backend with application_name {name!r} waited on a lock "
                f"within {timeout} s"
            )
        if unless is None:
            await asyncio.sleep(0.01)
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(unless.wait(), 0.01)
