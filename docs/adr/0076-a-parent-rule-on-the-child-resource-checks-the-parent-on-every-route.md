# A parent rule on the child resource checks the parent on every route

```python
players = Resource(Player, read=PlayerCard, create=PlayerIn, within={"team_id": teams})
# POST /players {"team_id": 7}   team 7 hidden by teams' scope  -> 409, as for a team that does not exist
# GET  /players/9                player 9 on team 7             -> 404
```

A child row names its parent by a foreign key, and the parent's resource may hide that parent: a scope, a `where` or its own parent rule. Before this decision only a `children=` sub-route fetched the parent through its resource, so a hand-written route, and Ferro's own flat `POST /players` with a create DTO listing `team_id`, wrote a player under a team the caller could not reach, and the 201 for a hidden team against the 409 for a missing one told the client which hidden ids exist. The child resource now declares a parent rule, `within=`, keyed by the foreign-key column like `scope=` and `fixed=`: a row is reachable only when the parent's resource would answer its parent under the same request context, on every read, count, filter, update and delete, and a create or an update that moves the row checks the new parent inside its transaction before the save, answering a hidden parent exactly as a missing one. A row whose key is null has no parent to hide it, so only its own resource's rules apply. Two options lost. Documenting that a hand-written route fetches the parent first, which most frameworks do (Rails, Django REST Framework, Laravel), left Ferro's own generated route open. A parent argument on `page` and `create` left `GET /players/9` and a bare `fixed=` unchecked, and no incumbent does it. The winner follows Ash's `can_read` and a Postgres row policy that reads the parent: a rule on the child that refers to the parent's rule, so every path is covered.

Decided 2026-12-12 (Taylor) in the grill of #1175, after the REST router (Epic #1148) shipped in v0.32.0.

Consequences:

- `page(member_of=...)` names the parent's resource, `member_of=(tournaments, "players", 5)`, so a hand-written many-to-many route checks the parent by writing the call; the model form is refused with the fix.
- A router built with `children=` is refused when the child's create or update DTO lists the parent's foreign key, the parent reaches fewer than all rows (a scope, a `where`, its own parent rule, or row security on its model), and the child declares no parent rule for that key; the message names `within=`. A child whose `within=` for that key names another resource than the parent router's own is refused too, whatever its DTOs list, since the sub-route reads the parent through that one resource.
- The check before the save is the one answer for a parent key. It runs through the parent's resource before any statement, so a parent that does not exist and one the parent resource hides get the same 409 and body, even when the body also breaks a unique or check constraint the database would refuse. Saving first and rolling back to a savepoint lost: it sends the write the rule withholds.
- A create takes the write lock when it begins, `transaction(immediate=True)`, as an update does, since its parent check reads before it writes and a lock upgrade can fail on SQLite. A savepoint under an app's plain SQLite transaction takes no lock, so a create with a parent rule there is refused before any statement, naming `transaction(immediate=True)`, with the same wording and fix line as the update's refusal.
- The rule's existence test is built from the parent resource's query by a private query-layer entry, `Query._exists_for`, which only the parent rule calls. It joins each relation the parent's scope and `where` read inner, as a fetch of that query does, and refuses a query with `left_join()`, which no resource builds. ADR-0007's public query surface is unchanged: no user query matches ids by hand.
- The child resource reads the parent's context keys, so its router's `context=` returns them too.
- A many-to-many relation has no column to key a parent rule on; its parent is checked by the membership sub-route and by `member_of=`.

Amended 2026-12-14 (Taylor) at the Epic's main gate: row security counts as hiding rows, a child's `within=` must name the parent router's resource, the check before the save answers a missing parent too, and a create takes the write lock when it begins, refused like an update inside a plain SQLite transaction. The existence test is built by a private query-layer entry, so ADR-0007's public surface is unchanged.
