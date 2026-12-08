---
description: "API reference for Model, the base class every Ferro model inherits from."
---

# Model

`Model` is the base class every Ferro model inherits from. The lifecycle is: define a subclass with annotated fields (which registers its table schema), [`connect()`](connection.md) to a database, then perform CRUD through classmethods (`create`, `get`, `where`, ...) and instance methods (`save`, `delete`, `refresh`). Because `Model` is a Pydantic model, instances validate on construction and serialize like any other Pydantic object.

::: ferro.Model

## Routing one call

[`Model.using(name)`][ferro.Model.using] binds the model's class methods to one named connection and returns a `ModelConnection`.

::: ferro.ModelConnection

## A save that writes nothing

`save(only=...)` with no column to write, an empty set or only the primary key, sends no statement. Code that sets a column of its own on every save, such as the [timestamps mixin](../howto/timestamps.md), adds that column to a non-empty `only` first and asks afterwards. Then `save(only={"id"})` writes the mixin's column, and only `save(only=set())` leaves the instance alone. Asked first, `{"id"}` would answer that nothing is written and the mixin would skip it.

::: ferro.save_writes_nothing

## Table-level declarations

A model declares its table checks in `__ferro_checks__` and its row security in `__ferro_rls__`; see [Table checks](../guide/models-and-fields.md#table-checks) and [Using with Postgres RLS](../guide/row-level-security.md).

::: ferro.Check

::: ferro.RowSecurity

::: ferro.RowPolicy
