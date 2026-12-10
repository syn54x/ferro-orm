# The REST router takes its request context and access checks from the framework's own dependencies

```python
async def context(user: User = Depends(current_user)) -> dict:
    return {"tenant_id": user.tenant_id}

router = FastAPIRouter(articles, context=context, dependencies=[Depends(require_admin)])
```

A route the router writes needs values from the request (the tenant a `scope` filters on, the author a create fills in) and an access check. The context is a function the framework's own dependency injection resolves (`Depends` on FastAPI, `Provide` on Litestar) that returns a dict, and the access check is the framework router's own `dependencies=` on FastAPI or `guards=` on Litestar, since each Ferro router subclasses its framework's router. The resource's methods still receive a plain dict, so a hand-written route declares the same dependency and calls them. The losing design, a Ferro callable `(request) -> dict` on the router and a Ferro guard `(headers) -> None` (map #843, #859 decision 1 and #864 decision 4), read the raw request, so an app could not reuse the `current_user` dependency its other routes use and wrote its authentication twice, once for Ferro.

Decided 2026-12-09 (Taylor), in the planning of the REST router (map #843, destination 3). Supersedes #859 decision 1 and the guard of #864 decision 4.

Consequences:

- One router serves one resource. A check for one resource's routes goes on its router, and a check shared by several goes on a parent router, as each framework groups routers. A router holding several resources would need per-resource checks, which the framework-free resource cannot carry, so the router plan of #862 holding several resources and the resource guard of #864 are retired with this decision.
