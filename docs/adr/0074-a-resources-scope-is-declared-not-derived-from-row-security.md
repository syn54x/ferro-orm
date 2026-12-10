# A resource's scope is declared on the resource, not derived from the model's row security

```python
articles = Resource(Article, read=ArticleCard, scope={"tenant_id": "tenant_id"})
# every route: ... WHERE "article"."tenant_id" = $1, the value from the request context
```

A REST resource that serves a multi-tenant model needs the same row filtering on SQLite, which has no row security, as on Postgres. The resource declares it as `scope`, a mapping of column to request-context key, rendered as a `WHERE` on every read, update and delete and filled on every create. Deriving it from the model's `__ferro_rls__` lost: a row policy compares a column with a session setting and a scope compares it with a context key, and nothing maps one to the other. A Postgres application that relies on row security declares no scope. The one refusal is a resource served on SQLite over a model with `__ferro_rls__` and no scope, or whose read DTO nests such a model, since there the database the model was written for would have filtered and SQLite will not.

Decided 2026-11-07 (Taylor) in #860 of map #843; the nesting refusal added 2026-12-10 in the planning of the REST router.
