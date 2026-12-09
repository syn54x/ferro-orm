# A row lock is pessimistic, and SQLite takes it at BEGIN IMMEDIATE

```python
async with transaction(immediate=True):
    slot = await Slot.get(pk, for_update=True)
    await slot.save(only=slot.patch(body))
```

Two requests that patch one row at once can each pass a cross-field rule against the row they loaded and together store a row that breaks it. A fetch can lock the rows it returns until its transaction ends: `Query.for_update()`, and `for_update=True` on `get` and `get_or_none`. On Postgres the fetch ends in `FOR UPDATE OF` the queried table, so the second request waits and then loads what the first stored. SQLite has no row locks, so the lock is the database write lock `transaction(immediate=True)` takes at `BEGIN IMMEDIATE`, and a locked fetch in any other SQLite transaction is refused naming that fix, as is one outside a transaction on either database.

Decided 2026-12-09 (Taylor), for #1073, ahead of the REST router of map #843.

Rejected alternatives:

- **An optimistic version column**, a `version` that every save checks and bumps: it needs a new column on every table that wants it and a new conflict error, while the router's write routes already run in one transaction.
- **Ignoring the lock on SQLite**: two deferred SQLite transactions that read and then write fail with `database is locked`, so the request would get an error that names no fix.
- **Locking every table in the statement**: `include()` renders a `LEFT JOIN`, and Postgres refuses `FOR UPDATE` on the nullable side of an outer join.

Consequences:

- `NOWAIT`, `SKIP LOCKED`, `FOR SHARE` and `FOR NO KEY UPDATE` are not offered until someone asks for them.
- A locked fetch is refused on counts, existence tests, projections, aggregates, reader rows and query updates and deletes, since no model instance comes back to save.
