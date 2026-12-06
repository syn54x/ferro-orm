---
title: A set_config cancelled mid-delivery let its block run under the old value
type: issue
tags: [python, rust, bridge, pyo3, gotcha, concurrency, row-security]
related_files:
  - src/ferro/session.py
  - src/session_settings.rs
  - src/operations.rs
  - tests/test_session_set_config.py
related_issues: [1090, 837]
captured: 2026-12-06
---

## Problem

A `set_config` cancelled while its delivery waited for an open block's connection returned to the caller with the value recorded but never delivered, so the block went on running under the old value.

## Takeaway

A call whose work has already committed must not hand back its cancellation until that work has ended. Wait on it with `asyncio.wait` and re-raise the held cancellation afterwards, and send each delivery under the one lock it is checked under.

## What `main` did

A sibling statement holds the block's connection, and the caller gives up after 0.3 seconds:

```python
async with engines.session(settings={"myapp.tenant_id": "old"}) as session:
    async with transaction() as tx:
        holder = asyncio.create_task(tx.fetch_one("select pg_sleep(0.8)"))
        await asyncio.sleep(0.1)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(session.set_config("myapp.tenant_id", "acme"), 0.3)
        await tx.fetch_one("select current_setting('myapp.tenant_id')")   # 'old'
```

The core had already swapped the settings and emptied the identity map. The cancellation dropped the Rust future at its only `.await`, the `SET LOCAL`, so the block never received `acme`. Its later statements read `old` and refilled the identity map, and a `get()` after the block returned an instance loaded under the old scope. A block that committed or rolled back first ended with the delivery cancelled the same way.

## Why `asyncio.shield` was not enough

Shielding the core call kept the delivery alive, but the caller still resumed at once. Its next statement, or a sibling's, queued on the connection before the delivery reached it and ran under `old`. When the shielded delivery then failed, asyncio logged "exception in shielded future" from the cancelled outer future. `Session.set_config` now wraps the call in `asyncio.ensure_future`, waits with `asyncio.wait((core,))` in a loop, holds any `CancelledError` until `core` is done and raises it then, chained to the delivery's error when there is one. `asyncio.wait` never cancels what it waits on, so nothing is logged.

## The double lock

`reapply_settings_to_open_transactions` locked each connection to check its dialect, released it, and locked it again to send the statement. The connection's mutex is a fair queue, so the second lock put the delivery behind every statement that arrived in between, and a sibling's read ran under `old` even with no cancellation at all. The dialect check now runs inside the send loop, under the lock the statement goes out under.

## How to recognize

A block reads the old value of a setting after `set_config` returned or raised, only when another statement holds the block's connection. Look for an `.await` the caller can be cancelled at after a commit point, or a lock released and taken again between a check and the work it guards.
