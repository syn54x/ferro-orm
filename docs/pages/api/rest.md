---
description: "API reference for Resource, Page, Problem, problem_for, FastAPIRouter and LitestarRouter, which serve a model over FastAPI or Litestar, and for install and FerroPlugin, which register Ferro once on an app."
---

# ferro.rest, ferro.rest.fastapi and ferro.rest.litestar

`ferro.rest` describes how a model is served, with no web framework in it. Each framework module serves a resource through its own router and registers Ferro once on its app, so a route you write can take a write or update DTO class as its body and raise a problem body.

- `ferro.rest` offers `Resource`, `Page`, `Problem` and `problem_for`.
- `ferro.rest.fastapi` installs with `pip install "ferro-orm[fastapi]"` and offers `FastAPIRouter` and `install(app)`.
- `ferro.rest.litestar` installs with `pip install "ferro-orm[litestar]"` and offers `LitestarRouter` and `FerroPlugin()`.

The [REST router guide](../guide/rest-router.md) serves a model on each framework, and the DTOs guide shows a route you write in [In a route you write](../guide/dtos.md#in-a-route-you-write).

::: ferro.rest.Resource

::: ferro.rest.Page

::: ferro.rest.Problem

::: ferro.rest.problem_for

::: ferro.rest.fastapi.FastAPIRouter

::: ferro.rest.fastapi.install

::: ferro.rest.litestar.LitestarRouter

::: ferro.rest.litestar.FerroPlugin
