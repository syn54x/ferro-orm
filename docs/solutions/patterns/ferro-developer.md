---
title: The Ferro developer, the user a public interface is designed for
type: pattern
tags: [convention, python, pydantic]
related_files:
  - AGENTS.md
  - docs/adr/0068-a-public-interface-is-designed-from-the-ferro-developers-wish-code.md
related_issues: [1065, 1074]
related_prs: []
captured: 2026-12-07
---

# The Ferro developer

A public interface judged by how the code works inside drifts away from the
person calling it. Ferro designs each public interface for one user, the
**Ferro developer**, by writing the code they would wish to write first and
measuring each proposal against it (AGENTS.md I-20, ADR-0068).

## Who they are

The Ferro developer builds and owns an async Python web service, usually on
FastAPI or Litestar, backed by Postgres in production and SQLite on their
laptop and in tests. They work alone or in a small team and ship what they
write.

**They know** Pydantic well, async Python and type hints. They can read SQL,
and want to see it when debugging, but do not want to write it for everyday
reads and writes.

**They work with** a type checker in the editor (ty or Pyright),
autocomplete, and often a coding agent beside them. They trust what the
editor shows them.

**What they want, in order:**

1. **The model is the only source of truth.** Declare a thing once, on the
   model, and never repeat it.
2. **Real names a type checker follows.** Importable classes, not string keys
   in a dict.
3. **Ferro code looks like the framework's own code.**
   `async def create(body: ArticleCreate)`, the shape every FastAPI tutorial
   teaches, with no Ferro-only wrapper.
4. **Mistakes fail early, with the fix.** At class definition where
   possible, and the message says what to write (I-6).
5. **Nothing to generate, run or remember.** No codegen files and no extra
   commands to keep in sync.
6. **The SQL is visible when they ask.**
7. **It is fast without tuning.**

**They do not value** options and knobs, introspection APIs (those are for
tools) or compatibility shims. Before 1.0 they would rather take a clean break
with a migration page.

## What they assume

They come from Pydantic and expect Ferro to behave the way Pydantic does.
Each assumption below is either **honoured**, or **broken loudly**: refused
with a message that names the difference and the fix, never silently (I-6,
"fail loudly over degrading silently").

1. **A Ferro model is a Pydantic model.** Validators, serializers, `Field`
   options, `model_dump` and `model_json_schema` behave as in Pydantic, and a
   fetched row is indistinguishable from one they built. Honoured: I-2, I-18.
2. **What they save is what they get back**, the same type and the same
   value: a `Base64Bytes` column, a `Json[...]`, a `SecretStr`, a nested
   model, a datetime with an offset. Where storage cannot hold a value
   exactly, Ferro refuses it rather than storing something close. Honoured or
   refused: I-13 (offset refusal), I-19 and ADR-0067 (nested values), #1065
   (`Base64Bytes` read back as hex on Postgres).
3. **Validation runs once, where Pydantic would run it.** No second pass
   changes a value. Honoured: ADR-0069, where a body is
   validated by the model's own `model_validate`.
4. **What the editor shows is what runs.** Where typing cannot express the
   truth, the runtime refuses with the fix (ADR-0069): reading `body.title` on a model
   input raises, naming `body["title"]`.
5. **Pydantic's words mean Pydantic's things.** `strict=True` and
   `Field(exclude=True)` keep Pydantic's meaning. Where Ferro narrows one, the
   page that documents it says so.
6. **Framework idioms work as the framework documents them.** A body
   parameter, a `response_model`, a `TestClient`.
7. **A session opened inside another session's transaction is refused, not joined.** A Django user expects it to join, a SQLAlchemy user expects it separate, so either silent choice surprises one of them. Refused: #870.
8. **A row lock outside a transaction, or on SQLite, is refused, not ignored.** A Django user expects `select_for_update()` to be a no-op on SQLite; Ferro refuses a locked fetch there unless the transaction is `transaction(immediate=True)`, and refuses one outside any transaction, naming the fix. Refused: ADR-0072, #1073.
9. **A REST router is the framework's own router.** `FastAPIRouter` is an `APIRouter` and `LitestarRouter` a Litestar `Router`; their keywords (`prefix`, `tags`, `dependencies`; `path`, `guards`) mean what the framework documents, and Ferro derives no path or tag from the model. Honoured: ADR-0073, #1150.
10. **A list route refuses a query parameter it does not read.** FastAPI and Litestar ignore an undeclared query parameter, so `?stauts=published` would answer the whole list unfiltered; a Ferro list route answers 422 `unknown-query-parameter` naming the parameters it reads. A list accepts what the route's dependencies declare: on FastAPI a dependency's own `Query()` parameters and a query-located security scheme such as `APIKeyQuery`, given to the app, an include or the router, and on Litestar the query parameters of the dependencies its `context=` function takes; a filter column of the same name stops the app at startup, the same at every level. A FastAPI dependency that takes its values as a query parameter model (`Annotated[Model, Query()]`) is not counted yet, so its fields get the 422; declare them as plain `Query()` parameters until https://github.com/syn54x/ferro-orm/issues/1181 lands. A check that reads the query string itself (a Litestar guard, a FastAPI dependency reading `request.query_params`) cannot be seen, so the 422, one body on both frameworks, names the fix: declare it as a query parameter of a dependency the router's `context=` function takes. Refused: #863, #1151.
11. **A router's `using=` that names another connection than the request's session is refused, not overridden.** One developer expects the router to open its own session on that connection, another expects it to join the request's session, so either silent choice surprises one of them. Refused: #1155.
12. **A route's request values come from the app's own dependencies.** `context=` is a function FastAPI's `Depends` or Litestar's `Provide` resolves, so the app's `current_user` dependency is reused as is, and access checks are the router's own `dependencies=` or `guards=`. Honoured: ADR-0073, #1152.
13. **A router's checks guard its model wherever Ferro serves it.** `require_coach` on `players_router` guards `GET /teams/3/players` as it guards `GET /players`, since a sub-route carries the child router's `dependencies=` / `guards=` and its context. Honoured: ADR-0075, #1156.

The list grows. When a decision keeps or breaks something a Pydantic or
framework user would assume, the pull request that makes it adds a line here
citing the invariant, ADR or issue that records it.

## Wish code first

Before judging a public interface, write the 5 to 10 lines the Ferro
developer would write if Ferro read their mind. Then measure each proposal by
its distance from those lines. For the DTOs of Epic #1074 the wish was:

```python
@app.post("/articles")
async def create(body: ArticleCreate) -> ArticleCard:
    ...
```

That moved the design away from
`Annotated[InputData[Article], body(article_create)]`, which a framework user
would not write unprompted.

## When to apply

- A grill or spec that adds or changes a public name, signature or behaviour.
- A Ticket contract whose Interfaces section adds public API: it carries a
  wish-code example.
- A review of a pull request that changes public API: read it as this
  developer, and check it against the assumptions above.
