---
title: Leftover test schemas slow every Postgres test run
type: issue
tags: [python, pytest, postgres, gotcha, performance]
related_files:
  - tests/conftest.py
  - tests/db_backends.py
  - tests/test_postgres_harness.py
related_issues: [1082]
related_prs: []
captured: 2026-12-06
---

# Leftover test schemas slow every Postgres test run

A Postgres test run that is killed leaves its schemas on the server, and
enough of them make every later Postgres test about ten times slower. The
harness now sweeps them at session start, and tells a dead run's names from a
live run's by a server lock, never by age.

## Symptom

Each Postgres test makes a schema of its own and drops it at teardown. Until
this fix the schema was named `ferro_<16 hex>`. One developer server had collected 2,163 of them, holding 128,437
relations and 1.2 million `pg_attribute` rows in a 3.4 GB database. Measured
on that server and on a clean Postgres 18.4, same machine and code:

| | 2,163 leftover schemas | Clean |
| --- | --- | --- |
| `information_schema.columns` for one schema | 49 ms | 3 to 5 ms |
| `CREATE SCHEMA` | 36 ms | 0.6 to 3 ms |
| 57 Postgres tests, 4 workers | 27 to 53 s | 2 to 4 s |
| Whole suite, 6 workers | 9:03 | 6:17 |

A leftover could also fail a test outright: a catalog read with no schema
filter (`pg_policies` by table name alone) counted a same-named table's
policy in a leftover schema.

## Cause

Teardown runs only while the process lives. `db_url` drops its schema in a
`finally`, which a `SIGKILL`, a sleeping machine or a stopped review never
reaches. `SIGTERM` used to skip it too, since Python's default handler ends
the process without unwinding.

## The lock rule

A test's schema is now named `ferro_t<15 hex>`, and every name of that form
was made under the rule below. A test's names all start with its schema's
name: the schema, schemas and
roles named `<name>_<suffix>` (`pg_role`), and a database of the same name
(`own_database_url`).

- **A live name holds a lock.** Before `db_url` creates its schema it takes a
  session advisory lock for the schema's name
  (`pg_try_advisory_lock` with `server_lock_ids(name)`), on a connection to
  the base database that stays open until the schema, its roles and its
  database are dropped.
- **Session start sweeps the names it can lock.**
  `_sweep_stale_postgres_names` lists every `ferro_t<15 hex>` name on the
  server and tries each one's lock. If it gets the lock, no live process owns
  the name, and it drops the database, the schemas and the roles. If it does
  not, a running test owns the name and nothing of it is touched.
- **Any other name is left alone.** A hand-made `ferro_scratch_m4` is never
  dropped, and neither is a `ferro_<16 hex>` schema. A checkout from before
  this rule names its schemas that way and holds no lock, so a free lock
  says nothing about whether its tests are running. That is why the name
  changed: the sweep can trust a free lock only on a name that was made
  under the lock.

Postgres releases a session advisory lock when its connection ends, whatever
ended it. So a killed run's names can be swept at once, and a run that is
alive, however slow, cannot be swept. An age threshold would be wrong both
ways: too long for a run killed a second ago, too short for one paused under
a debugger. Advisory locks are per database, which is why the holder and the
sweep both connect to the base database, also for a per-test database.

The sweep runs once per session, on the xdist controller, when Postgres is
among `--db-backends` and `FERRO_POSTGRES_URL` names a server. A server
pytest-postgresql starts is new and is not swept. When the sweep drops
anything, pytest's header says how many names.

`SIGTERM` now ends the session the way Ctrl-C does, so teardown runs and
there is nothing to sweep. Under xdist the controller passes the signal on to
its workers, which hold the schemas: a terminal sends Ctrl-C to every process
of the run, but `kill` reaches only the one it names.

## Old leftovers

Nothing drops a `ferro_<16 hex>` schema for you. When no test run of an
older checkout is alive on the server, drop them by hand:

```bash
psql "$FERRO_POSTGRES_URL" -c "select format('drop schema %I cascade', nspname) from pg_namespace where nspname ~ '^ferro_[0-9a-f]{16}' \gexec"
```

Roles named `ferro_<16 hex>_<label>` and databases named `ferro_<16 hex>`
are few; list them from `pg_roles` and `pg_database` and drop them the same
way. Once every open branch has the lock, no new ones appear.

## How to recognize

- A Postgres run is several times slower than it was, with no code change.
  Count the schemas:
  `select count(*) from pg_namespace where nspname ~ '^ferro_'`. Many
  `ferro_<16 hex>` names are old leftovers to drop by hand. Many
  `ferro_t<15 hex>` names with no test running mean no session has started
  since they were left.
- A new catalog read in a test (`pg_policies`, `pg_indexes`,
  `information_schema`) filters by the test's schema, `current_schema()` or
  `db_schema_name`. Another worker's test has tables of the same names.
- A test that makes a schema, role or database of its own names it after
  `db_schema_name` (`pg_role` does this for roles), so the sweep covers it.
