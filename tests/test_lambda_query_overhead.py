"""A lambda query reads its row name from the code object, and a key lookup builds no lambda.

`Order.where(lambda order: order.id == 1)` names its row `order` without
asking `inspect.signature`, and `Order.get(1)` adds its key condition as the
node that lambda builds, so it sends the lambda query's statement. Nothing a
lambda builds is cached by its code object: one code object can build two
different statements, and the last tests here pin three that do.
"""

import functools
import inspect
import json
import logging
import operator
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import pytest

import ferro
import ferro.query.builder
import ferro.query.nodes
from ferro import FerroField, Model, ModelDoesNotExist, Read, create_dto, engines
from ferro import transaction
from ferro.query.nodes import _POSITIONAL, _SIGNATURE_OPTIONS, _row_name, _snake
from ferro.query.wire import compile_query


class LookupOrder(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    customer_id: int = 0
    status: str | None = None


class LookupTicket(Model):
    code: Annotated[uuid.UUID, FerroField(primary_key=True)]
    title: str = ""


LookupOrderCard = create_dto(
    "LookupOrderCard",
    LookupOrder,
    Read(lambda order: (order.id, order.customer_id)),
)
LookupTicketCard = create_dto(
    "LookupTicketCard",
    LookupTicket,
    Read(lambda ticket: (ticket.code, ticket.title)),
)


# -- the row name --------------------------------------------------------------------


def _counting(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> list[int]:
    """Wrap `owner.name` in a call counter for the test; return the counter."""
    calls: list[int] = []
    real = getattr(owner, name)

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, counted)
    return calls


def test_a_lambda_query_does_not_call_inspect_signature(monkeypatch):
    calls = _counting(monkeypatch, ferro.query.nodes.inspect, "signature")
    LookupOrder.where(lambda order: order.id == 1)
    assert calls == []


def _inspect_row_name(selector: object, model_cls: type) -> str:
    """The row name as `inspect.signature` reads it."""
    try:
        parameters = inspect.signature(
            selector,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            **_SIGNATURE_OPTIONS,
        ).parameters.values()
    except (TypeError, ValueError):
        parameters = ()
    for parameter in parameters:
        if parameter.kind in _POSITIONAL:
            return parameter.name
    return _snake(model_cls.__name__)


def _a_def(order):
    return order.id == 1


def _wrapped_target(sale):
    return sale.id == 1


@functools.wraps(_wrapped_target)
def _a_wrapper(order):
    return _wrapped_target(order)


def _with_signature(order):
    return order.id == 1


_with_signature.__signature__ = inspect.Signature(  # type: ignore[attr-defined]  # ty: ignore[unresolved-attribute]
    [inspect.Parameter("ticket", inspect.Parameter.POSITIONAL_OR_KEYWORD)]
)


class _CallableObject:
    def __call__(self, line_item):
        return line_item.id == 1


class _Holder:
    def method(self, order):
        return order.id == 1

    def _scaled(self, scale, order):
        return order.id == scale

    partial_method = functools.partialmethod(_scaled, 1)


_SELECTORS: dict[str, Any] = {
    "lambda": lambda order: order.id == 1,
    "lambda with a default": lambda order, v=3: order.id == v,
    "positional-only": lambda sale, /: sale.id == 1,
    "keyword-only": lambda *, order: order.id == 1,
    "star args": lambda *rows: rows[0].id == 1,
    "no parameter": lambda: None,
    "def": _a_def,
    "functools.wraps wrapper": _a_wrapper,
    "__signature__ set": _with_signature,
    "partial": functools.partial(lambda scale, order: order.id == scale, 1),
    "callable object": _CallableObject(),
    "bound method": _Holder().method,
    "partialmethod read from its class": _Holder.partial_method,
    "builtin": len,
}


@pytest.mark.parametrize("kind", list(_SELECTORS))
def test_the_row_name_is_the_one_inspect_reads(kind):
    selector = _SELECTORS[kind]
    assert _row_name(selector, LookupOrder) == _inspect_row_name(selector, LookupOrder)


# -- a key lookup builds no lambda ---------------------------------------------------


def _sent(records: list[logging.LogRecord]) -> list[tuple[Any, Any]]:
    return [
        (record.sql, record.params)  # type: ignore[attr-defined]  # ty: ignore[unresolved-attribute]
        for record in records
        if record.operation not in ("migrate", "catalog")  # type: ignore[attr-defined]  # ty: ignore[unresolved-attribute]
    ]


def _dump(row: Any) -> Any:
    if row is None or isinstance(row, int):
        return row
    return row.model_dump() if hasattr(row, "model_dump") else dict(row)


def _by_key(model: type[Model], pk: Any) -> Callable[[Any], Any]:
    key: Any = model.__ferro_pk__
    return lambda row: getattr(row, key) == pk


async def _get(model, reader, pk):
    return await model.get(pk)


async def _get_lambda(model, reader, pk):
    return await model.where(_by_key(model, pk)).first()


async def _get_or_none(model, reader, pk):
    return await model.get_or_none(pk)


async def _get_for_update(model, reader, pk):
    async with transaction(immediate=True):
        return await model.get(pk, for_update=True)


async def _get_for_update_lambda(model, reader, pk):
    async with transaction(immediate=True):
        return await model.where(_by_key(model, pk)).for_update().first()


async def _using_get(model, reader, pk):
    async with engines.session("side"):
        return await model.using("side").get(pk)


async def _using_get_lambda(model, reader, pk):
    async with engines.session("side"):
        return await model.using("side").where(_by_key(model, pk)).first()


async def _using_get_for_update(model, reader, pk):
    async with engines.session("side"), transaction(immediate=True):
        return await model.using("side").get(pk, for_update=True)


async def _using_get_for_update_lambda(model, reader, pk):
    async with engines.session("side"), transaction(immediate=True):
        return await model.using("side").where(_by_key(model, pk)).for_update().first()


async def _refresh(model, reader, pk):
    instance = await model.get(pk)
    _RECORDS[0].clear()
    await instance.refresh()
    return instance


async def _refresh_lambda(model, reader, pk):
    await model.get(pk)
    _RECORDS[0].clear()
    return await (
        model.where(_by_key(model, pk)).select(*model.__ferro_columns__).first()
    )


async def _delete(model, reader, pk):
    instance = await model.get(pk)
    _RECORDS[0].clear()
    await instance.delete()
    return await model.get_or_none(pk)


async def _delete_lambda(model, reader, pk):
    await model.get(pk)
    _RECORDS[0].clear()
    await model.where(_by_key(model, pk)).delete()
    return await model.get_or_none(pk)


async def _reader_get(model, reader, pk):
    return await reader.get(pk)


async def _reader_get_lambda(model, reader, pk):
    return await reader.where(_by_key(model, pk)).first()


async def _reader_using_get(model, reader, pk):
    async with engines.session("side"):
        return await reader.using("side").get(pk)


async def _reader_using_get_lambda(model, reader, pk):
    async with engines.session("side"):
        return await reader.using("side").where(_by_key(model, pk)).first()


Lookup = Callable[[Any, Any, Any], Awaitable[Any]]

# Each key lookup and the lambda query it stands for.
_LOOKUPS: dict[str, tuple[Lookup, Lookup]] = {
    "Model.get": (_get, _get_lambda),
    "Model.get_or_none": (_get_or_none, _get_lambda),
    "Model.get(for_update=True)": (_get_for_update, _get_for_update_lambda),
    "Model.using(name).get": (_using_get, _using_get_lambda),
    "Model.using(name).get(for_update=True)": (
        _using_get_for_update,
        _using_get_for_update_lambda,
    ),
    "instance.refresh()": (_refresh, _refresh_lambda),
    "instance.delete()": (_delete, _delete_lambda),
    "reader.get": (_reader_get, _reader_get_lambda),
    "reader.using(name).get": (_reader_using_get, _reader_using_get_lambda),
}

# The statement log of the running test, for a lookup that first loads its row.
_RECORDS: list[list[logging.LogRecord]] = [[]]

_TICKET_CODE = uuid.UUID(int=7)


async def _connect(db_url: str) -> None:
    await ferro.connect(db_url, auto_migrate=True)
    await ferro.connect(db_url, name="side")


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", list(_LOOKUPS))
async def test_a_key_lookup_resolves_no_lambda(db_url, monkeypatch, lookup):
    await _connect(db_url)
    async with engines.session():
        await LookupOrder(id=1, customer_id=3).save()
    _RECORDS[0] = []
    direct, _ = _LOOKUPS[lookup]
    calls = _counting(monkeypatch, ferro.query.builder, "_resolve_where_node")
    async with engines.session():
        await direct(LookupOrder, LookupOrderCard, 1)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("lookup", list(_LOOKUPS))
@pytest.mark.parametrize("key", ["integer", "uuid"])
async def test_a_key_lookup_sends_its_lambda_querys_statement(
    db_url, statement_records, lookup, key
):
    await _connect(db_url)
    model, reader, pk = (
        (LookupOrder, LookupOrderCard, 1)
        if key == "integer"
        else (LookupTicket, LookupTicketCard, _TICKET_CODE)
    )
    _RECORDS[0] = statement_records
    sent, rows = [], []
    for run in _LOOKUPS[lookup]:
        async with engines.session():
            await LookupOrder.where(lambda order: order.id == 1).delete()
            await LookupTicket.where(
                lambda ticket: ticket.code == _TICKET_CODE
            ).delete()
            await LookupOrder(id=1, customer_id=3, status="open").save()
            await LookupTicket(code=_TICKET_CODE, title="t").save()
        async with engines.session():
            statement_records.clear()
            rows.append(_dump(await run(model, reader, pk)))
            sent.append(_sent(statement_records))
    direct, through_lambda = sent
    assert direct and direct == through_lambda
    assert rows[0] == rows[1]


@pytest.mark.asyncio
@pytest.mark.backend_matrix
@pytest.mark.parametrize("key", ["integer", "uuid"])
async def test_a_missing_key_is_none_or_model_does_not_exist(db_url, key):
    await _connect(db_url)
    model, reader, missing = (
        (LookupOrder, LookupOrderCard, 2)
        if key == "integer"
        else (LookupTicket, LookupTicketCard, uuid.UUID(int=8))
    )
    async with engines.session():
        assert await model.get_or_none(missing) is None
        assert await reader.get_or_none(missing) is None
        for get in (model.get, reader.get):
            with pytest.raises(ModelDoesNotExist):
                await get(missing)
    async with engines.session("side"):
        assert await model.using("side").get_or_none(missing) is None
        assert await reader.using("side").get_or_none(missing) is None
        for get in (model.using("side").get, reader.using("side").get):
            with pytest.raises(ModelDoesNotExist):
                await get(missing)


# -- why a lambda query is not cached by its code object -----------------------------


def _wire_where(query: Any) -> list[dict[str, Any]]:
    return json.loads(compile_query(query, "fetch").wire_json)["payload"]["where"]


def _conditional(flag: bool, value: int) -> Any:
    return lambda order: (order.customer_id == value) if flag else (order.id == value)


def _none_of(ids: list[int]) -> Any:
    return lambda order: functools.reduce(operator.and_, [order.id != i for i in ids])


def _status_is(status: str | None) -> Any:
    return lambda order: order.status == status


def test_a_closed_over_flag_picks_the_column():
    by_customer, by_id = _conditional(True, 1), _conditional(False, 1)
    assert by_customer.__code__ is by_id.__code__
    assert _wire_where(LookupOrder.where(by_customer))[0]["column"] == "customer_id"
    assert _wire_where(LookupOrder.where(by_id))[0]["column"] == "id"


def test_a_closed_over_list_picks_the_node_kind():
    one, three = _none_of([1]), _none_of([1, 2, 3])
    assert one.__code__ is three.__code__
    assert _wire_where(LookupOrder.where(one))[0]["node_kind"] == "leaf"
    assert _wire_where(LookupOrder.where(three))[0]["node_kind"] == "compound"


def test_a_closed_over_none_picks_the_value_kind():
    is_open, is_unset = _status_is("open"), _status_is(None)
    assert is_open.__code__ is is_unset.__code__
    kinds = [
        _wire_where(LookupOrder.where(selector))[0]["value"]["kind"]
        for selector in (is_open, is_unset)
    ]
    assert kinds[0] != kinds[1]
