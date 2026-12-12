"""The session a route runs in: the request's own when one is open, else one for the route."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from ferro.session import current_session, engines

_RECIPE = "https://ferro-orm.x54.sh/guide/row-level-security/#web-framework-middleware"


@dataclass(frozen=True)
class RouteSession:
    """The connection a route runs on and whether it needs the request's session."""

    using: str | None
    """The connection, `None` for the default one."""
    require_session: bool
    """Whether a request with no current session is refused."""
    sub_route_routers: str | None = None
    """For a sub-route, the routers whose `using=` names the connection, as a refusal names them."""


def served_session(
    router: Any, child: Any = None, name: str | None = None
) -> RouteSession:
    """Decide the connection and session requirement of a router's route or sub-route.

    A sub-route runs on the connection either router names with `using=`
    (two that name two connections are refused when the parent router is
    built), and needs a session when either router has
    `require_session=True`.

    Args:
        router: The router serving the route, the parent of a sub-route.
        child: The child router of a sub-route. Defaults to `None`, the
            router's own routes.
        name: The child router's name in `children=`. Defaults to `None`.

    Returns:
        Where the route runs, and for a sub-route the routers that name it.
    """
    if child is None:
        return RouteSession(router.using, router.require_session)
    named = [
        label
        for label, using in (
            ("the parent router", router.using),
            (f"the {name} router", child.using),
        )
        if using is not None
    ]
    routers = " and ".join(named)
    return RouteSession(
        router.using if router.using is not None else child.using,
        router.require_session or child.require_session,
        f"both {routers}" if len(named) == 2 else routers,
    )


@asynccontextmanager
async def route_session(served: RouteSession) -> AsyncIterator[None]:
    """Run a route in the current session, or in its own `engines.session(using)` when none is open.

    It opens no transaction: a read route reads in whatever the current
    session has open. It never opens a session while one is current, so it
    never opens one inside another session's transaction.

    Args:
        served: Where the route runs, from `served_session`.

    Raises:
        RuntimeError: The route requires a session and none is current.
        ValueError: The route's connection is not the current session's.
    """
    using = served.using
    current = current_session()
    if current is not None:
        if using is not None and using != current.connection_name:
            routers = served.sub_route_routers
            if routers is None:
                serves = f"This router serves its routes on the connection {using!r}"
                routers, runs = "the router", "its routes run"
            else:
                serves = (
                    f"This sub-route runs on the connection {using!r}, named "
                    f"with using= by {routers}"
                )
                runs = "this sub-route runs"
            raise ValueError(
                f"{serves}, but the request's session is on "
                f"{current.connection_name!r}. Fix it: open the request's session "
                f"on {using!r} for these routes, with engines.session({using!r}), "
                f"or drop using= from {routers} so {runs} in the request's session."
            )
        yield
        return
    if served.require_session:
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
