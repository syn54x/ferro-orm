---
description: "API reference for Field, FerroField, DbType and the other field metadata."
---

# Field, FerroField and DbType

Fields are declared as type annotations on a [`Model`](model.md), with `Field(...)` supplying database options (primary key, unique, index, defaults). The other entries on this page (`FerroField`, `FerroNullable`, `varchar`, `DbType` and `DbTypeToken`) describe the field metadata and the explicit column types `db_type=` takes. `fn` holds the database functions a generated column's expression or a check can call. The serializers are Pydantic's own with one more keyword, `skip_on_save`, for a [nested model in a JSON column](../guide/models-and-fields.md#serializers-on-a-nested-model), and the validators are Pydantic's own with `skip_on_load`, for [a validator a fetch must not run again](../guide/models-and-fields.md#validators-on-a-nested-model).

::: ferro.Field
    options:
      show_overloads: false
      parameter_headings: true

::: ferro.FerroField

::: ferro.FerroNullable

::: ferro.varchar

::: ferro.DbType

::: ferro.DbTypeToken

::: ferro.fn

::: ferro.field_serializer

::: ferro.model_serializer

::: ferro.PlainSerializer

::: ferro.WrapSerializer

::: ferro.field_validator

::: ferro.model_validator

::: ferro.BeforeValidator

::: ferro.AfterValidator

::: ferro.PlainValidator

::: ferro.WrapValidator
