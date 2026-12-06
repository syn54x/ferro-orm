---
title: A test sees only its own module's models
type: pattern
tags: [python, pytest, schema, convention, performance]
related_files:
  - tests/conftest.py
  - tests/test_suite_model_isolation.py
related_issues: [1086]
related_prs: []
captured: 2026-12-06
---

# A test sees only its own module's models

Inside a test, the model registry holds the models the test's module declares,
the models that module imports by name, and every model declared outside a
test module. Models of other test modules are taken out for the length of the
test and put back afterwards.

This file declares one model and imports another:

```python
# tests/test_suite_model_isolation.py
from tests.test_secret_fields import SFSerialized


class SuiteIsolationLamp(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str


async def test_a_test_database_holds_only_its_own_modules_models(db_url):
    await connect(db_url, auto_migrate=True)
    # tables: sfserialized, suiteisolationlamp
```

`connect(auto_migrate=True)` builds two tables, not one for every model in
the suite.

## Why

An xdist worker imports every test module at collection, so every worker's
registry held every module-level model of the suite from its first test.
`connect(auto_migrate=True)` creates a table for every registered model, which
is the documented behaviour and is right for an application, since an
application registers only the models it imports. In the suite it meant:

- each auto-migrating test built about 114 tables (about 350 relations on
  Postgres, counting indexes and sequences);
- its teardown, one `DROP SCHEMA ... CASCADE`, held about 1,600 locks;
- at 14 workers the server peaked at 7,910 lock slots in use, against the
  6,400 a default Postgres has (`max_locks_per_transaction` 64 times
  `max_connections` 100), and runs failed now and then with
  `out of shared memory`.

With the isolation the same run peaked at 511 lock slots and took about a
fifth less wall time.

## How it works

`_ferro_registry_isolation` in `tests/conftest.py` is an autouse fixture. It
already took a snapshot of the registry before each test and restored it
after. Between the snapshot and the test it now deregisters every model that
is foreign to the test. A model is foreign when both hold:

- its `__module__` is another module whose last dotted part starts with
  `test_`;
- the class is not a value in the test module's namespace.

Before the first snapshot it calls `ferro.ensure_resolved_modelset()`, so the
relations of every imported model are resolved once. Without that, the first
`connect` after a removal raises `KeyError` on a removed model's pending
many-to-many.

No product code is involved.

## When to apply

- Your test needs a model another test module declares: import it by name
  into your test module. The import is what keeps it registered.
- Your test finds a table missing that it used to get from another module:
  the same fix.
- A model shared by several test modules belongs in a module whose name does
  not start with `test_`. Such a model is never taken out.
