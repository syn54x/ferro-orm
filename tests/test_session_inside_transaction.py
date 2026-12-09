"""A call runs in one session; a transaction belongs to the session it opened in."""

import asyncio

import pytest
import pytest_asyncio

from ferro import Field, Model, connect, engines, execute, transaction

pytestmark = pytest.mark.backend_matrix

URL = "https://ferro-orm.x54.sh/guide/transactions/#sessions-inside-a-transaction"


class Note(Model):
    id: int | None = Field(default=None, primary_key=True)
    text: str = ""


@pytest_asyncio.fixture(autouse=True)
async def _connected(db_url):
    await connect(db_url, auto_migrate=True)
    await connect(db_url, name="other")


async def _count() -> int:
    async with engines.session():
        return await Note.select().count()


def _refused(error: pytest.ExceptionInfo[RuntimeError]) -> None:
    assert str(error.value).endswith(URL)


async def _inner_count():
    await Note.select().count()


async def _inner_save():
    await Note(text="x").save()


async def _inner_transaction():
    async with transaction():
        pass


async def _inner_execute():
    await execute("SELECT 1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call", [_inner_count, _inner_save, _inner_transaction, _inner_execute]
)
async def test_a_call_in_a_session_opened_inside_a_transaction_is_refused(call):
    async with engines.session():
        async with transaction():
            async with engines.session():
                with pytest.raises(RuntimeError) as error:
                    await call()
    _refused(error)
    assert await _count() == 0


@pytest.mark.asyncio
async def test_an_inner_session_on_a_second_connection_is_refused_not_a_value_error():
    async with engines.session():
        async with transaction():
            async with engines.session("other"):
                with pytest.raises(RuntimeError) as error:
                    await Note.select().count()
    _refused(error)


@pytest.mark.asyncio
async def test_the_ambient_session_inside_a_transaction_of_another_session_is_refused():
    async with engines.session() as other:
        async with engines.session():
            async with transaction(session=other):
                with pytest.raises(RuntimeError) as error:
                    await Note.select().count()
    _refused(error)


@pytest.mark.asyncio
async def test_an_explicit_other_session_inside_the_ambient_transaction_is_refused():
    async with engines.session() as other:
        async with engines.session():
            async with transaction():
                with pytest.raises(RuntimeError) as error:
                    await Note.select(session=other).count()
    _refused(error)


@pytest.mark.asyncio
async def test_a_session_opened_inside_a_sessionless_transaction_is_refused():
    async with transaction(using="default"):
        async with engines.session():
            with pytest.raises(RuntimeError) as error:
                await Note.select().count()
    _refused(error)


@pytest.mark.asyncio
async def test_a_sessionless_call_inside_a_transaction_of_a_session_is_refused():
    opened: asyncio.Future = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def hold_a_session():  # its own task, so no session is ambient here
        async with engines.session() as handle:
            opened.set_result(handle)
            await release.wait()

    holder = asyncio.create_task(hold_a_session())
    handle = await opened
    try:
        async with transaction(session=handle):
            with pytest.raises(RuntimeError) as error:
                await Note.select().count()
    finally:
        release.set()
        await holder
    _refused(error)


@pytest.mark.asyncio
async def test_a_sessionless_transaction_keeps_working():
    async with transaction(using="default"):
        await Note(text="x").save(using="default")
    assert await _count() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_an_inner_write_passing_the_transactions_session_joins_it(fail):
    async with engines.session() as outer:
        try:
            async with transaction():
                async with engines.session():
                    await Note(text="x").save(session=outer)
                if fail:
                    raise ValueError("abandon")
        except ValueError:
            pass
    assert await _count() == (0 if fail else 1)


@pytest.mark.asyncio
async def test_an_inner_session_runs_raw_sql_through_the_transactions_handle():
    async with engines.session():
        async with transaction() as tx:
            async with engines.session():
                await tx.execute("INSERT INTO note (text) VALUES ('x')")
    assert await _count() == 1
