"""prototype #1224: what a lambda's code object decides, and what it does not.

Question: how much of a one-row request's CPU goes away if a lambda query is
compiled once per lambda code object, and can that be done without changing
any result?

What this branch tries:

- the row name an error spells (`_row_name`) is read from the code object,
  where a plain function keeps its parameter names, in place of
  `inspect.signature`; it is exact, so it needs no cache;
- `Model.get_or_none(pk)` builds its key node directly, as the lambda would.

What it does not try, and the tests at the bottom say why: a cache of the
compiled predicate keyed by code object. One code object builds different
shapes from different closure values, so a shape cache keyed on it would
send the wrong statement.
"""

import functools
import inspect
import json
import logging
import operator
import uuid
from typing import Annotated

import pytest

import ferro
from ferro import Model, engines, transaction
from ferro.base import FerroField
from ferro.query.builder import Query
from ferro.query.nodes import (
    _POSITIONAL,
    _SIGNATURE_OPTIONS,
    QueryNode,
    _row_name,
    _snake,
)
from ferro.query.wire import compile_query


class PqOrder(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    customer_id: int = 0
    status: str | None = None


class PqTicket(Model):
    code: Annotated[uuid.UUID, FerroField(primary_key=True)]
    title: str = ""


def _inspect_row_name(selector: object, model_cls: type) -> str:
    """The row name as `main` computed it, through `inspect.signature`."""
    try:
        parameters = inspect.signature(selector, **_SIGNATURE_OPTIONS).parameters.values()  # type: ignore[arg-type]
    except (TypeError, ValueError):
        parameters = ()
    for parameter in parameters:
        if parameter.kind in _POSITIONAL:
            return parameter.name
    return _snake(model_cls.__name__)


def _nested(order):
    return order.id == 1


def _wrapped_target(sale):
    return sale.id == 1


@functools.wraps(_wrapped_target)
def _wrapper(order):
    return _wrapped_target(order)


def _with_signature(order):
    return order.id == 1


_with_signature.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
    [inspect.Parameter("ticket", inspect.Parameter.POSITIONAL_OR_KEYWORD)]
)


class _Callable:
    def __call__(self, line_item):
        return line_item.id == 1


class _Holder:
    def method(self, order):
        return order.id == 1


_SELECTORS = {
    "lambda": lambda order: order.id == 1,
    "lambda with a default": lambda order, v=3: order.id == v,
    "positional-only": eval("lambda sale, /: sale.id == 1"),
    "keyword-only": lambda *, order: order.id == 1,
    "star args": lambda *rows: rows[0].id == 1,
    "no parameter": lambda: None,
    "def": _nested,
    "functools.wraps": _wrapper,
    "__signature__": _with_signature,
    "partial": functools.partial(lambda a, order: order.id == a, 1),
    "callable object": _Callable(),
    "bound method": _Holder().method,
    "builtin": len,
}


@pytest.mark.parametrize("name", list(_SELECTORS))
def test_the_row_name_is_the_one_inspect_reads(name):
    selector = _SELECTORS[name]
    assert _row_name(selector, PqOrder) == _inspect_row_name(selector, PqOrder)


def _wire_where(query) -> list:
    return json.loads(compile_query(query, "fetch").wire_json)["payload"]["where"]


def _leaf_values(query) -> list:
    return [node["value"]["value"] for node in _wire_where(query)]


def test_each_call_sends_its_own_closure_value():
    def by_customer(customer_id):
        return PqOrder.where(lambda order: order.customer_id == customer_id)

    assert _leaf_values(by_customer(7)) == [7]
    assert _leaf_values(by_customer(8)) == [8]


def test_a_lambda_redefined_in_a_loop_sends_each_iterations_value():
    queries = [PqOrder.where(lambda order: order.id == i) for i in range(3)]
    assert [_leaf_values(q) for q in queries] == [[0], [1], [2]]


LIMIT = 1


def test_a_global_is_read_at_each_call():
    global LIMIT
    selector = lambda order: order.id == LIMIT  # noqa: E731
    LIMIT = 1
    first = _leaf_values(PqOrder.where(selector))
    LIMIT = 2
    second = _leaf_values(PqOrder.where(selector))
    assert (first, second) == ([1], [2])


def test_a_default_is_read_at_each_call():
    selector = lambda order, v=5: order.id == v  # noqa: E731
    first = _leaf_values(PqOrder.where(selector))
    selector.__defaults__ = (6,)
    assert (first, _leaf_values(PqOrder.where(selector))) == ([5], [6])


def test_a_nested_function_sends_its_own_value():
    def outer(n):
        def where(order):
            return order.id == n

        return PqOrder.where(where)

    assert _leaf_values(outer(4)) == [4]
    assert _leaf_values(outer(9)) == [9]


def test_an_error_names_the_lambdas_own_parameter():
    with pytest.raises(TypeError, match=r"^sale\.customer_id is a column"):
        PqOrder.where(lambda sale: sum(sale.customer_id) > 1)


# Why the shape is not cached by code object: each pair below is one code
# object whose two calls build different statements.


def _conditional(flag, value):
    return lambda order: (order.customer_id == value) if flag else (order.id == value)


def _all_of(ids):
    return lambda order: functools.reduce(operator.and_, [order.id != i for i in ids])


def _status_is(status):
    return lambda order: order.status == status


def test_one_code_object_builds_different_shapes():
    a, b = _conditional(True, 1), _conditional(False, 1)
    assert a.__code__ is b.__code__
    assert _wire_where(PqOrder.where(a))[0]["column"] == "customer_id"
    assert _wire_where(PqOrder.where(b))[0]["column"] == "id"

    one, three = _all_of([1]), _all_of([1, 2, 3])
    assert one.__code__ is three.__code__
    assert _wire_where(PqOrder.where(one))[0]["node_kind"] == "leaf"
    assert _wire_where(PqOrder.where(three))[0]["node_kind"] == "compound"

    open_, unset = _status_is("open"), _status_is(None)
    assert open_.__code__ is unset.__code__
    kinds = {
        _wire_where(PqOrder.where(f))[0]["value"]["kind"] for f in (open_, unset)
    }
    assert len(kinds) == 2


def test_the_get_query_compiles_as_the_lambda_query():
    for model, pk in ((PqOrder, 12345), (PqTicket, uuid.UUID(int=7))):
        name = model.__ferro_pk__
        direct = Query(model)
        direct.where_clause.append(QueryNode(name, "==", pk, owner=model))
        direct._limit = 1
        through_lambda = model.where(lambda row: getattr(row, name) == pk).limit(1)
        assert (
            compile_query(direct, "fetch").wire_json
            == compile_query(through_lambda, "fetch").wire_json
        )


def _sent(records: list[logging.LogRecord]) -> list[tuple]:
    return [
        (r.sql, r.params)
        for r in records
        if r.operation not in ("migrate", "catalog")
    ]


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_get_sends_the_statement_the_lambda_query_sends(
    db_url, statement_records
):
    await ferro.connect(db_url, auto_migrate=True)
    code = uuid.UUID(int=7)
    async with engines.session():
        await PqOrder(id=1, customer_id=3).save()
        await PqTicket(code=code, title="t").save()
    for model, pk, missing in ((PqOrder, 1, 2), (PqTicket, code, uuid.UUID(int=8))):
        name = model.__ferro_pk__
        async with engines.session():
            statement_records.clear()
            got = await model.get(pk)
            via_get = _sent(statement_records)
            statement_records.clear()
        async with engines.session():
            first = await model.where(lambda row: getattr(row, name) == pk).first()
            via_lambda = _sent(statement_records)
        assert via_get and via_get == via_lambda
        assert got.model_dump() == first.model_dump()
        async with engines.session():
            assert await model.get_or_none(missing) is None
            with pytest.raises(ferro.ModelDoesNotExist):
                await model.get(missing)


@pytest.mark.asyncio
@pytest.mark.backend_matrix
async def test_get_for_update_sends_the_locked_lambda_statement(
    db_url, statement_records
):
    await ferro.connect(db_url, auto_migrate=True)
    async with engines.session():
        await PqOrder(id=1, customer_id=3).save()
    async with engines.session(), transaction(immediate=True):
        statement_records.clear()
        await PqOrder.get(1, for_update=True)
        via_get = _sent(statement_records)
        statement_records.clear()
        await PqOrder.where(lambda order: order.id == 1).for_update().first()
        via_lambda = _sent(statement_records)
    assert via_get and "FOR" in via_get[0][0] or db_url.startswith("sqlite")
    assert via_get == via_lambda
