---
description: "API reference for Read, Write and Update, the DTO declarations a model lists in __ferro_dtos__."
---

# Read, Write and Update

A model lists its DTOs in `__ferro_dtos__`, each a `Read`, `Write` or `Update` around a lambda naming its columns, and [`Model.dtos`][ferro.Model.dtos] returns them resolved. `ferro dto sync` writes each one as a Pydantic class beside the model's module. The [DTOs guide](../guide/dtos.md) declares, generates and serves all three.

- `Read` declares a read DTO, the columns a saved row carries out. It checks types only, and may nest a forward relation as one of the related model's read DTOs.
- `Write` declares a write DTO, the columns a client may send to make a row. It refuses any field it does not list.
- `Update` declares an update DTO, the columns a client may change. Every field is optional, and a field left out is unchanged. [`Model.patch`][ferro.Model.patch] applies one to a row.

::: ferro.Read

::: ferro.Write

::: ferro.Update
