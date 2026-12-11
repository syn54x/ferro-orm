"""The session a route runs in: the request's own when one is open, else one for the route."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from ferro.session import current_session, engines

_RECIPE = "https://ferro-orm.x54.sh/guide/row-level-security/#web-framework-middleware"


@asynccontextmanager
async def route_session(
    *,
    using: str | None = None,
    require_session: bool = False,
    named_by: str | None = None,
) -> AsyncIterator[None]:
    """Run a route in the current session, or in its own `engines.session(using)` when none is open.

    It opens no transaction: a read route reads in whatever the current
    session has open. It never opens a session while one is current, so it
    never opens one inside another session's transaction.

    Args:
        using: The connection of the session the route opens when none is
            current. Defaults to `None`, the default connection.
        require_session: Refuse a request that has no current session.
            Defaults to `False`.
        named_by: The children= name of the child router whose `using=`
            this is, for a sub-route whose own router sets none, so the
            refusal names that router. Defaults to `None`, the route's own
            router.

    Raises:
        RuntimeError: `require_session` is true and no session is current.
        ValueError: `using` names another connection than the current
            session's.
    """
    current = current_session()
    if current is not None:
        if using is not None and using != current.connection_name:
            serves, router = (
                ("This router serves its routes", "the router")
                if named_by is None
                else (
                    f"The {named_by} router serves this sub-route",
                    f"the {named_by} router",
                )
            )
            raise ValueError(
                f"{serves} on the connection {using!r}, "
                f"but the request's session is on {current.connection_name!r}. "
                f"Fix it: open the request's session on {using!r} for these "
                f"routes, with engines.session({using!r}), or drop using= from "
                f"{router} so its routes run in the request's session."
            )
        yield
        return
    if require_session:
        # The fix opens the session on the router's own connection, which `using=` joins.
        opener = "engines.session()" if using is None else f"engines.session({using!r})"
        raise RuntimeError(
            "A request reached a router built with require_session=True, and no "
            f"session is open. Fix it: open {opener} around every "
            "request, in a yield dependency on the FastAPI app or in a Litestar "
            f"middleware, as shown at {_RECIPE}"
        )
    async with engines.session(using):
        yield
