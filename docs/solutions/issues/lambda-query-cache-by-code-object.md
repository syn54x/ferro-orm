---
title: A lambda query cached by its code object sends the wrong statement
type: issue
tags: [python, performance, gotcha]
related_files:
  - src/ferro/query/nodes.py
  - src/ferro/query/builder.py
  - tests/test_lambda_query_overhead.py
related_issues: [1224, 1232]
captured: 2026-12-19
---

## Problem

Caching a lambda query's compiled shape keyed by the lambda's `__code__`
looks safe, since the same line of source makes the same code object on every
call, and it sends the wrong statement.

## Takeaway

A code object fixes the lambda's parameter names and nothing else, so only
the row name may be read from it.

## Why

What a lambda builds depends on the values it reads when it runs: closed-over
variables, globals and defaults. The code object is shared by every closure a
function makes, so each pair below is one `__code__` that builds two
different statements:

- A closed-over flag picks the column:

  ```python
  def by(flag, v):
      return lambda order: (order.customer_id == v) if flag else (order.id == v)
  ```

  `by(True, 1)` filters on `customer_id`, `by(False, 1)` on `id`.

- A `functools.reduce` over a closed-over list picks the node's shape:

  ```python
  def none_of(ids):
      return lambda order: functools.reduce(operator.and_, [order.id != i for i in ids])
  ```

  `none_of([1])` builds one comparison (a `leaf`), `none_of([1, 2, 3])` a
  `compound` of three.

- A closed-over `None` changes the SQL:

  ```python
  def status_is(status):
      return lambda order: order.status == status
  ```

  `status_is("open")` binds a parameter; `status_is(None)` renders
  `"status" IS NULL`.

The row name is safe because it is read from the parameter list alone:
`_row_name` in `src/ferro/query/nodes.py` reads `co_varnames[0]` for a plain
function, where `inspect.signature` reads the same name more slowly.

## How to recognize

A proposal to memoize anything a lambda builds (its `QueryNode`, its wire
payload, its compiled SQL) keyed by its code object, its `id` or its source
text. The value has to be rebuilt on each call; only what the parameter list
decides can be keyed that way.

`tests/test_lambda_query_overhead.py` pins the three cases:
`test_a_closed_over_flag_picks_the_column`,
`test_a_closed_over_list_picks_the_node_kind` and
`test_a_closed_over_none_picks_the_value_kind`.
