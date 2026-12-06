---
title: A rollback undoes a delivered settings value, and Ferro must send it again
type: issue
tags: [rust, python, bridge, gotcha, concurrency, row-security]
related_files:
  - src/session_settings.rs
  - src/operations.rs
  - src/state.rs
  - src/ferro/models.py
  - src/ferro/session.py
  - tests/test_session_set_config.py
  - tests/test_session_settings_connection_delivery.py
related_issues: [1091, 1090]
captured: 2026-12-06
---

## Problem

A `set_config` delivered inside a block that later rolled back left the connection on the old value while the session's copy said the new one, and Ferro never sent the value again.

## Takeaway

What Ferro has delivered to a connection is a cache of what the session recorded. Each block records the settings version it opened at, and every end that may have undone a delivery compares it with the version now and, when they differ, sends the recorded settings again to that block's connection only (`redeliver_settings` in `src/session_settings.rs`).

## Five facts the design rests on

Under `connection` delivery, a block that sets the value and rolls back:

```python
async with engines.session(settings={"myapp.tenant_id": "old"}) as session:
    try:
        async with transaction():
            await session.set_config("myapp.tenant_id", "acme")
            raise Abandon
    except Abandon:
        pass
    await current_setting()   # was 'old' before the fix, 'acme' after it
```

The block's `ROLLBACK` took the value with it, for the first reason below.

1. **Postgres undoes even a session-level set when its transaction rolls back.** `BEGIN; SELECT set_config('k', 'acme', false); ROLLBACK; SHOW k` gives the old value. `connection` delivery applies settings once, at pin time, so a root block's end on the pin (`commit_transaction` and `rollback_transaction`) and an atomic operation's bare transaction on the pin (`OperationScope::finish`) must re-deliver.
2. **`ROLLBACK TO SAVEPOINT` undoes `SET LOCAL`**, and a session-level set made after the savepoint too. The enclosing block runs on, so the nested block's exit re-delivers under either delivery, and a failure there raises (the failed statement has aborted the enclosing block). A `RELEASE SAVEPOINT` keeps both, so it needs nothing.
3. **A `COMMIT` of an aborted block is a rollback, and sqlx reports success.** A block that catches `select 1/0` and exits normally sends `COMMIT`, and Postgres answers it with `ROLLBACK`. So a root block on a pin re-delivers after `COMMIT` too.
4. **A `REVOKE` reaches an open transaction only once its backend reads catalog invalidations.** A bare `SELECT set_config(...)` inside a transaction opened before the `REVOKE` still succeeds. `has_function_privilege('pg_catalog.set_config(text,text,boolean)', 'execute')` makes the backend read them, and so does a new transaction. A test that revokes mid-block reads that privilege first and asserts it is false.
5. **A block can open without receiving a value.** `begin_transaction` reads the settings for its `BEGIN` batch, then registers the block (`tx_insert`), and `set_config` delivers only to registered blocks. A `set_config` in between reaches every block but this one, so the block re-delivers right after its registration and ends itself if that fails.

## What else holds it together

- The version is read before `BEGIN` or `SAVEPOINT`, so a change after it is never missed.
- The re-delivery reads and sends under `lock_settings_for_mutation`, so a `set_config` racing it lands last.
- Unchanged settings send nothing: a rollback costs no extra statement unless a `set_config` happened while the block was open.
- A failed re-delivery after a root block or an atomic wrap discards the pin and raises nothing. The block's outcome stands, and the session's next operation pins a fresh connection with the recorded settings (`hold_pinned_connection`).
- `transaction()` awaits its commit or rollback with `_to_the_end` (`src/ferro/session.py`, shared with `Session.set_config`), so a cancellation cannot drop a re-delivery halfway.

## How to recognize

The session's `effective_settings` names one value and `current_setting(...)` on its connection reads another, with no error raised, after a block or an operation that rolled back. Two test hooks hold the race windows open: `_core._delay_next_settings_redelivery_for_test(ms)` and `_core._delay_next_transaction_registration_for_test(ms)`.
