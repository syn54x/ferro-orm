# A write or update DTO refuses what it does not list

```http
POST /articles
{"title": "On sorting", "is_featured": true}
```

`ArticleWrite` lists `title` and not `is_featured`, so the body is refused with a validation error naming `is_featured`.

```http
PATCH /articles/7
{"title": null}
```

`title` is not nullable, so `ArticleUpdate` refuses the body with a validation error naming `title`.

A column nobody listed in a DTO is in no DTO, and a write or update DTO sets `extra="forbid"`: a body that carries an unlisted field is an error. A privileged field in a body is a bug or a probe, and both are better seen than dropped.

An update DTO types every field `<type> | None` with no value by default, so a field left out is unset and unchanged. A `null` for a nullable column clears it. A `null` for a column the model declares non-nullable is refused by the DTO class itself, before any validator carried from the model sees it, and the class's JSON schema types that field without `null`.

Decided 2026-11-06 (Taylor, #856: the unlisted field) and 2026-12-01 (Taylor: the null).

Rejected alternatives:

- **Pydantic's default, drop the unlisted field**: a client that sends `is_featured` gets a 200 and no change, and never learns the field was ignored.
- **Accept the null and let the whole-row validation refuse it**: a validator written for `str` receives `None` first and raises `TypeError`, which is no validation error, and the schema calls every field nullable.
- **An `UNSET` sentinel type for update fields**: a custom Pydantic type with a JSON schema of its own, to say what `exclude_unset` already says.

Consequences:

- A column that can be set at creation and never changed is one a write DTO lists and no update DTO does.
- The whole-row validation still refuses the same null from a caller that hands `patch()` a plain mapping.

Amended (2026-12-02, Taylor, #1042): a DTO carries no validator, because a validator must run once, on a whole row, so no validator is carried from the model for the null refusal to run ahead of: the DTO refuses the null as part of the request's shape, beside its type, its constraints and its unlisted fields. Every validator runs on the model, in `Article(**body.model_dump())`, `create()` or `patch()`, and `patch()` validates the whole row with the sent fields merged in.

Amended (2026-12-02, Taylor, #1042, the type by reference): the amendment above no longer holds where it says a DTO carries no validator and every validator runs on the model. As ADR-0067's amendment of the same day records, a model holds two kinds of validator. A validator written in a column's type (in its `Annotated` metadata, inside a `type` alias, under `| None` or on a container's item) is part of the type and runs on a write or update DTO, and again on the model that builds the row. A validator on the model class (`@field_validator`, `@model_validator`) runs on the model alone, in `Article(**body.model_dump())`, `create()` or `patch()`, and `patch()` still validates the whole row with the sent fields merged in. The null refusal still runs first: an update field over a column that is not nullable refuses a null before the column's type, and any validator written in it, runs, so such a validator never meets the null the refusal is for. A write or update field also leaves behind the model field's output settings (`exclude`, `exclude_if`, `serialization_alias`), so its dump holds what the client sent.

Amended (2026-12-02, Taylor, #1037, patch as validated assignment): `patch()` no longer validates the whole row with the sent fields merged in. It validates each sent field once, as an assignment, then runs the model's `@model_validator`s once on the resulting row, and never validates an unsent column, as ADR-0067's amendment of the same day records. A row saved before a rule was tightened is patchable when the patch leaves that column alone, and a column holding a retired enum label keeps it without the validation context that used to name the written columns. An update DTO is read as its round-trip dump, so a column whose type both validates and serializes (`Base64Bytes`) is patched as the constructor would store it. (Since ADR-0067's amendment of 2026-12-03, #1042, `patch()` and `from_dto` read a body by the values it holds, writing an encoded type back to its input, and no longer read its dump; a write or update field still leaves its serializers and output settings behind, as the amendment above says, so the body's own `model_dump()` holds what the client sent.)
