"""The session a route runs in: the request's own when one is open, else one for the route."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from ferro.session import current_session, engines


@asynccontextmanager
async def route_session() -> AsyncIterator[None]:
    """Run a route in the current session, or in its own `engines.session()` when none is open.

    It opens no transaction: a read route reads in whatever the current
    session has open, and opens no session inside it.
    """
    if current_session() is not None:
        yield
        return
    async with engines.session():
        yield
