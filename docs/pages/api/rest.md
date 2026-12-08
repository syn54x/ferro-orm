---
description: "API reference for install and FerroPlugin, which register Ferro once on a FastAPI or Litestar app whose routes take DTO classes."
---

# ferro.rest.fastapi and ferro.rest.litestar

Each module registers Ferro once on one web framework's app, so a route you write can take a write or update DTO class as its body.

- `ferro.rest.fastapi` installs with `pip install "ferro-orm[fastapi]"` and offers `install(app)`.
- `ferro.rest.litestar` installs with `pip install "ferro-orm[litestar]"` and offers `FerroPlugin()`.

The DTOs guide shows a whole app on each framework in [In a route you write](../guide/dtos.md#in-a-route-you-write).

::: ferro.rest.fastapi.install

::: ferro.rest.litestar.FerroPlugin
