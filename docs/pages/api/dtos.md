---
description: "API reference for Read, Write, Update, create_dto, ModelReader, ModelInput and ModelUpdate, which declare and make a model's DTOs."
---

# Read, Write, Update, create_dto, ModelReader, ModelInput and ModelUpdate

A model lists its DTOs in `__ferro_dtos__`, a dict from each DTO's name to a `Read`, `Write` or `Update` around a lambda that names its columns. Ferro checks every entry when the class is defined, and [`Model.dtos`][ferro.Model.dtos] returns them: a read DTO as a `ModelReader` class, a write DTO as a `ModelInput` class and an update DTO as a `ModelUpdate` class. `create_dto` makes one more DTO, through the same checks, for a model you cannot edit.

- `Read` declares a read DTO: the columns a saved row carries out.
- `Write` declares a write DTO: the columns a client may send to make a row.
- `Update` declares an update DTO: the columns a client may change on a saved row.

A DTO lists its model's own columns only. Anything else it names is refused with the fix, and for a value that is not a column the fix is to write that class yourself.

The [DTOs guide](../guide/dtos.md) walks through declaring, reading, creating and updating with one running example.

## What each kind may list

Ferro checks every listed name when the DTO is made, and refuses one its kind may not carry, naming the fix:

| A model's | `Read` | `Write` | `Update` |
| --- | --- | --- | --- |
| primary key | yes | yes, which makes the write an upsert | no |
| generated column | yes | no | no |
| frozen field, or any column of a model whose `model_config` sets `frozen=True` | yes | yes | no |
| secret column (`SecretStr`, `SecretBytes`) | no | yes | yes |
| column the model sends through a `@field_serializer` method | no | yes | yes |
| column of a model with a `@model_serializer` | no | yes | yes |
| forward relation | only nested, `Read(..., nested={"author": "AuthorCard"})`, one level deep | no: list its foreign-key column | no: list its foreign-key column |
| anything that is not a column (a computed field, a property, a reverse or many-to-many relation, a retired column) | no | no | no |

A read DTO leaves out a secret or serialized column because a reader sends what is stored, without the model's serializers, so it would send what the model never shows. An update leaves out the key and frozen columns because it never changes them.

## What a DTO says about itself

Every DTO class, made from `__ferro_dtos__`, by `create_dto` or declared as a class, answers four questions:

| Property | Type | Value |
| --- | --- | --- |
| `dto_name` | `str` | The DTO's name |
| `dto_kind` | `str` | `"read"`, `"write"` or `"update"` |
| `dto_model` | the model class | The model whose columns it lists |
| `dto_columns` | `tuple[str, ...]` | The columns it lists, in the model's declaration order |

Each is a property of the class's metaclass, on a reader, a write input and an update input alike. The class answers it, and a row or a body never does, so a column may carry any of these names:

```python {test=run prelude=reference}
from ferro import ModelReader


class PostCard(ModelReader[Post]):
    id: int
    title: str


print(PostCard.dto_name, PostCard.dto_kind, PostCard.dto_model.__name__, PostCard.dto_columns)
```

It prints:

<!-- prints: above -->
```text
PostCard read Post ('id', 'title')
```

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
