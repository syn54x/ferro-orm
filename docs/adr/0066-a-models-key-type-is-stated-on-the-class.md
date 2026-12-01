# 0066: A model's key type is stated on the class, and `pk` reads it

## Status

Accepted (2026-12-01).

## Context

A database-assigned key is declared `id: int | None`, so a saved instance's `id` does not type-check where an `int` is wanted. A type checker reads declarations, and it cannot see `Field(primary_key=True)`.

## Decision

`instance.pk` returns the primary key's value, typed without `None`. A checker finds the type from a field named `id`, and otherwise from the type stated on the class, `class Article(Model[str])`. With neither, `pk` is `Any`.

`Model` is generic for checkers only. At runtime `Model[str]` is an object whose `__mro_entries__` gives back `Model`, so no parametrized Pydantic class exists and no second table is registered. A statement that disagrees with the key's declaration is refused at class definition, naming the type to write.

## Considered

- A real runtime `Generic[K]`: Pydantic builds a class per parameter, which Ferro's registry would see as a model.
- A marker on the key's annotation (`PK[str]`): a checker erases it, and a protocol cannot match "whichever attribute carries the marker".
- Accepting `Any` for every key not named `id`: a key's name is the user's choice.

## Consequences

A composite key, when Ferro has one, is stated as `Model[tuple[int, str]]`; nothing is built for it now. `pk` is a reserved name on every model.
