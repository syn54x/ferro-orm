---
title: Litestar refuses an equal provider in a lower layer
type: issue
tags: [python, litestar, gotcha, rest]
related_files:
  - src/ferro/rest/litestar.py
  - tests/test_rest_subroutes.py
related_issues: [1156]
captured: 2026-12-10
---

## Problem

Copying one router's dependencies onto a handler another router owns can stop
the app at startup with Litestar's own `ImproperlyConfiguredException`:
`Provider for key ferro_child_context is already defined under the different
key ferro_context`.

## Takeaway

Litestar 2 refuses a `Provide` equal to one an outer layer of the handler
already provides, under another key or under the same key. So a copy of a
router's dependencies onto a handler another router owns leaves out every
provider the owner already provides.

## Explanation

Litestar resolves a handler's dependencies layer by layer (app, routers,
handler) in `BaseRouteHandler.resolve_dependencies`, and checks each one with
`_validate_dependency_is_unique` (`litestar/handlers/base.py`, 2.25.0). That
check compares the new provider with every provider resolved so far, by
`Provide.__eq__`, which compares the function, `use_cache` and `value`. An
equal provider is refused whatever its key, so two `Provide(team_context)`
objects clash under `ferro_context` and `ferro_child_context`, and a router's
`Provide(current_user)` clashes with an equal one the parent router already
registered under `current_user`.

A sub-route (`children=` on `LitestarRouter`) is a handler the parent router
owns, carrying the child router's guards and dependencies. Litestar never
reads the child router's layer for it, so the parent copies them onto the
handler, in `_carried_dependencies` and `LitestarRouter._sub_routes`:

- the child's `ferro_context` is left out, since the child's context is
  registered under `ferro_child_context`;
- a key the parent provides with the same function, given as the function
  or as `Provide` of it, is left to the parent, which resolves it once for
  both sides (`_provider_function` unwraps the functions, since Litestar
  wraps a plain function in `Provide` only when it resolves it, and they
  are compared with `==`, never `is`: each read of `auth.current_user` is
  a new bound method object, equal to the last);
- a key the parent provides with another function is refused with a
  `TypeError` naming the key, since one key would resolve two ways;
- the child's context function is registered under `ferro_child_context` only
  when it is not the parent's own (compared the same way, so one bound method
  given to both routers as `context=` is one), so a function both routers
  share runs once and both sides read `ferro_context`;
- a function the parent provides under another key (`user` on one router and
  `current_user` on the other, or one router's `context=` and the other's
  dependency) is refused with a `TypeError` naming both keys when the parent
  router is built, since Litestar would refuse it only at `Litestar(...)`.

The prototype that found it is on the branch `prototype/1156-sub-route-checks`
(`uv run pytest tests/test_rest_subroutes.py --no-cov -q`, red at `20de9d03`,
green at `b386e814`).

## How to recognize

An `ImproperlyConfiguredException` reading `Provider for key X is already
defined under the different key Y` at app startup, after code moved or copied
dependencies between routers or onto a handler. Check whether an outer layer
already provides an equal `Provide`, under any key.
