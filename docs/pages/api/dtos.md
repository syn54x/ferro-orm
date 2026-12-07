---
description: "API reference for Read, Write, Update, create_dto, ModelReader, ModelInput and ModelUpdate, which declare and make a model's DTOs."
---

# Read, Write, Update and create_dto

A model lists its DTOs in `__ferro_dtos__`, a dict from each DTO's name to a `Read`, `Write` or `Update` around a lambda that names its columns. Ferro checks every entry when the class is defined, and [`Model.dtos`][ferro.Model.dtos] returns them: a read DTO as a `ModelReader` class, a write DTO as a `ModelInput` class and an update DTO as a `ModelUpdate` class. `create_dto` makes one more DTO, through the same checks, for a model you cannot edit.

- `Read` declares a read DTO: the columns a saved row carries out.
- `Write` declares a write DTO: the columns a client may send to make a row.
- `Update` declares an update DTO: the columns a client may change on a saved row.

A DTO lists its model's own columns only. Anything else it names is refused with the fix, and for a value that is not a column the fix is to write that class yourself.

::: ferro.Read

::: ferro.Write

::: ferro.Update

::: ferro.create_dto

::: ferro.Dto

::: ferro.ModelReader

::: ferro.ModelInput
    options:
      inherited_members: [create_instance, update_instance, as_builtins]

::: ferro.ModelUpdate
    options:
      inherited_members: [create_instance, update_instance, as_builtins]
