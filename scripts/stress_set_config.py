"""Stress check for concurrent Session.set_config on two keys.

Two tasks each set their own key 50 times on one session. After each session,
compare session.effective_settings with what the database holds. Exit 1 if
they ever differ, or if the database lost a write.

    FERRO_POSTGRES_URL=postgresql://... uv run python scripts/stress_set_config.py [sessions]
"""

import asyncio
import os
import sys

from ferro import connect, engines, transaction

TENANT_KEY, ROLE_KEY, ROUNDS = "myapp.tenant_id", "myapp.role", 50


async def main(sessions: int) -> int:
    await connect(os.environ["FERRO_POSTGRES_URL"])
    want = {TENANT_KEY: f"acme-{ROUNDS - 1}", ROLE_KEY: f"owner-{ROUNDS - 1}"}
    stale = lost = 0
    for number in range(sessions):
        async with engines.session() as session:

            async def setter(key: str, prefix: str) -> None:
                for i in range(ROUNDS):
                    await session.set_config(key, f"{prefix}-{i}")
                    await asyncio.sleep(0)

            await asyncio.gather(setter(TENANT_KEY, "acme"), setter(ROLE_KEY, "owner"))
            copy = dict(session.effective_settings)
            async with transaction() as tx:
                row = await tx.fetch_one(
                    "select current_setting($1, true) as t, current_setting($2, true) as r",
                    TENANT_KEY,
                    ROLE_KEY,
                )
            database = {TENANT_KEY: row["t"], ROLE_KEY: row["r"]}
            if database != want:
                lost += 1
                print(f"session {number}: the database lost a write: {database}")
            if copy != database:
                stale += 1
                print(f"session {number}: copy={copy} database={database}")
    print(f"{sessions} sessions: stale copy {stale}, lost in database {lost}")
    return 1 if stale or lost else 0


sys.exit(asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 2000)))
