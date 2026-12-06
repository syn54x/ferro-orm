---
title: Concurrent set_config calls resume in Python out of commit order
type: issue
tags: [python, rust, bridge, ffi, pyo3, gotcha, concurrency, row-security]
related_files:
  - src/state.rs
  - src/operations.rs
  - src/ferro/session.py
  - tests/test_session_set_config.py
  - scripts/stress_set_config.py
related_issues: [837]
captured: 2026-12-06
---

## Problem

The core can commit two `set_config` calls in one order and hand their results back to Python in the other, so the session's Python copy of its settings goes back to an older value.

## Takeaway

A value the core commits in order reaches Python out of order, because the order coroutines resume in is not the order the core committed in. Number each commit in the core and keep only the newest number on the Python side.

## What happened

Two tasks share one session and each sets its own key:

```python
async with engines.session(settings={"myapp.role": "viewer"}) as session:
    await asyncio.gather(
        session.set_config("myapp.tenant_id", "acme"),
        session.set_config("myapp.role", "owner"),
    )
```

The core merges each call into the session's settings under one lock, so the database always held both keys at their last values. Each call then returned the map it committed, and `Session.set_config` assigned it to `effective_settings` once its coroutine resumed. With no transaction open, a call sends nothing to the database, and the runtime threads that finish the two calls race to hand their results back. The tenant call committed `{tenant: acme-49, role: owner-48}`, the role call committed `owner-49` and resumed first, then the tenant call resumed and wrote `owner-48` back into the copy.

The database was right and the Python copy was stale. That still matters, because a session opened inside this one inherits from the copy (`Session._merge_ambient_settings`), so the child sent the old role to Postgres as its scope: a wrong row-security setting.

## The fix

`SessionState` in `src/state.rs` keeps a settings version beside the map, under the same lock: 0 at open, one more at each `replace_settings`. `set_session_config` in `src/operations.rs` returns `(version, map)`, both read while it holds the settings lock; a call that changes nothing returns the version it found. `Session.set_config` keeps the version of the map it holds and assigns `effective_settings` only when the returned version is not older. No Python lock and no change to how calls are scheduled.

## How to recognize it

The sign was an intermittent CI failure on pull requests that touched no session code:

```
assert session.effective_settings[ROLE_KEY] == f"owner-{rounds - 1}"
AssertionError: assert 'owner-48' == 'owner-49'
```

An off-by-one on one key, the other key at its last value, and nothing wrong when you read `current_setting` from the database. Whenever Python copies state the core owns, ask what order the copies arrive in.

To check for the race on demand, run the stress script against a Postgres database. It prints how many sessions ended with a stale copy and how many lost a write in the database, and exits 1 if either is not 0:

```bash
FERRO_POSTGRES_URL=postgresql://... uv run python scripts/stress_set_config.py 2000
```

Before the fix, 3000 sessions printed `stale copy 11, lost in database 0`. The deterministic pin is `tests/test_session_set_config.py::test_a_set_config_that_resumes_late_does_not_move_the_session_backwards`, which holds one call's resumption back until the other has resumed.
