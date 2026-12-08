---
title: patch validates by assignment through two validators built from the model's core schema
type: pattern
tags: [python, pydantic, validation, gotcha, invariant]
related_files:
  - src/ferro/_patch.py
  - src/ferro/models.py
  - src/ferro/model_input.py
  - tests/test_patch_grid.py
  - tests/test_patch.py
related_issues: [1097, 1072, 1074, 1037, 1034]
captured: 2026-12-07
---

# patch validates by assignment through two validators built from the model's core schema

**Problem:** Pydantic has no public call that validates several fields of an
existing instance as assignments and then runs the model validators once.
Validating the whole row re-runs every validator on every stored column, so
a transforming type (`Base64Bytes`, `Json[...]`) decodes a stored value
again and a row saved before a rule was tightened cannot be patched at all.

**Takeaway:** `ferro._patch.validate_patch` is the one place that reads a
model's `__pydantic_core_schema__`. Keep it that way, and let
`tests/test_patch_grid.py` tell you when a Pydantic release moves the layout.

## How it works

From the model's core schema, `_build` takes the `model-fields` node and
makes two `SchemaValidator`s:

- the node alone: `validate_assignment(row, name, value)` runs one field's
  type, constraints, type-level validators and `@field_validator`s, with
  `info.data` holding the rest of the row, and no model validator;
- the whole schema with that node swapped for a plain function that assigns
  each sent field through the first, in field order. One `validate_python`
  on it runs the model validators once, in Pydantic's order.

The swapped function reads the stored row, the sent names and the
instance's extras from the validation context key `ferro_patch`. Each class
keeps its validator in its own `__ferro_patch_validator__`: the validator
holds the class (its schema names it), so a cache keyed by the class would
keep every patched class alive.

## patch takes a mapping and nothing else

`row.patch({"ends": 20})` takes the fields to change as a mapping, such as
the JSON object a client sent. A Pydantic object is refused with
`TypeError`, naming the fix (pass its fields as a dict), and so is anything
else that is not a mapping. Ferro never reads a validated object back as
input: Epic #1034 did, and each review round found another value a first
class had processed that was no longer valid input for the model (JSON
text held as a list, base64 text held as bytes, a masking serializer). With
a mapping, the model is the only validator.

## patch refuses a model input body

A `ModelInput` or `ModelUpdate` body is a `Mapping`, but of the keys the
client sent, an alias included, so `row.patch(body)` would refuse an
aliased key as "no such column", and a refusal it raised would carry no
model-input marker, so a route would answer it as a 500. `patch` refuses a
body with `TypeError`, naming `body.update_instance(row)` (or
`body.create_instance()` for a write body), which applies it inside the
body's own refusal marking.

## A column a validator changes is part of the patch

```python
class Page(Model):
    title: str
    slug: str = ""

    @model_validator(mode="after")
    def derive_slug(self):
        self.slug = slugify(self.title)
        return self

page.patch({"title": "New Title"})   # frozenset({"title", "slug"})
```

Four things can change a column the patch did not send: a model
validator, a validator that receives `info` (a sent field's
`@field_validator` reaches the unsent stored values through `info.data`,
and can append to a stored list there), a type whose own
`__get_pydantic_core_schema__` adds such a validator, and an overridden
`model_post_init`. Two functions in `_patch.py` read them, because the two
questions they answer need opposite errors:

- `_copies` is a safety gate, so it over-counts. It reads the whole core
  schema, definitions included (any node of the path around the fields but
  the `model` node, the `model` node's `post_init`, any function node of
  type `with-info`), once per schema, cached beside the validator. A model
  with none of them copies and compares nothing: its patch returns the sent
  names, at no cost per column, which matters for a large JSON column. A
  validator that sits in a shared definition, such as a `TypeAliasType`
  two fields use, counts too; narrowing the walk to the fields lost it once
  and brought back the in-place change below.
- `blame` names what could have changed a column, for a refusal's fix, so it
  under-counts. It names only what the user declared: the model's
  decorators, the function behind a Ferro load-skipping wrapper, an
  overridden `model_post_init`, and on a create the column's validated
  default. Any other function, such as the `functools.partial` Pydantic
  runs for `Field(max_length=5)` beside an `AfterValidator`, is "a
  validator in the model's schema", never a repr. On a patch, `blame` is
  given the sent names: `patch()` validates only the sent fields, so a
  column it carried is put down to a model validator, the post-init hook,
  or a validator that reads `info` on a sent field. The carried column's
  own validators, with or without `info`, and those of any other unsent
  field never ran, so none is named. A server refusal is different: every
  field of the body was validated, so the refused column's own validators
  count there too.

On any other model the validators run over a deep copy of the stored row,
so one that changes a value in place changes the copy and never the
instance. After they run, `validate_patch` compares each unsent column of
the validated row with the stored row the caller passed, never the copy
(identity, then `==`; a comparison that raises counts as a change). Each one that differs is set on
the instance and returned with the sent names, so `save(only=...)` writes
the new slug beside the new title. Copying back only the sent names would
save the new title next to the stale slug, with no error (I-6).

A `before` or `wrap` validator gives an unsent column a new value in the
input dict, not on the row, or changes its held copy in place
(`data["tags"].append(5)`), so the swapped node compares the input with the
caller's stored row and validates a changed one as an assignment, as it
does a sent value; a value that validates back to the stored one is not a
change. A column patch never writes is refused with `TypeError` before it
is validated or kept, naming the model validators of the mode that could
have changed it. Which columns those are is one predicate,
`_patch.never_written` (the primary key, a generated column, a frozen
field), read by this refusal and by the sent-name refusal in
`Model.patch`.

## One walker reads the core schema

`fields_schema` walks `__pydantic_core_schema__` to the `model-fields`
node, following the `definition-ref` of a model that refers to itself, and
returns the node, its definitions and the wrappers around it. `_build` and
a model input's JSON schema (`_model_fields` in `ferro.model_input`) both
call it, so the grid's layout cases cover both. A second walker had drifted
already: without the `definition-ref` case, a model input over a
self-referencing model had no JSON schema and a FastAPI app using it failed
at startup with `KeyError: 'schema'`.

## A refusal reports only what was sent

```python
row = await Item.get(1)          # title "hello", starts 1, is_admin True
row.patch({"ends": -1})          # a @model_validator: ends must not be before starts
# error.errors()[0]["input"] == {"ends": -1}, never the stored row
```

A model validator runs over the merged row, so Pydantic gives its error the
whole row as `input`. A route that returns `error.errors()` to the client
would then send every column, including ones no DTO lists, such as
`is_admin` (#1072). `validate_patch` rebuilds the refusal through
`_rebuilt`: an error whose `loc` starts at a sent field keeps its own input,
which is part of the value the caller sent, and any other error carries
`dict(sent)`. The same function merges several refused sent fields into one
`ValidationError`. Each error keeps its `type`, `loc`, `msg` and `ctx`; a
custom error type is rebuilt as a `PydanticCustomError` whose template is
the rendered message, so it reads as it did.

## What it costs

- The layout of a core schema is not a promised interface. A node `_build`
  does not expect (a custom `__get_pydantic_core_schema__` that wraps the
  model in a `chain`, say) raises `TypeError` naming the node. The grid runs
  on the Pydantic floor and the locked version in CI.
- A `mode="wrap"` model validator gets a dict, where Pydantic's own
  assignment passes the old instance.
- A `@field_validator` on an unsent column does not run, the same gap as
  Pydantic's validated assignment: a rule over two columns is a
  `@model_validator`.

## When to apply

- Before reading `__pydantic_core_schema__` anywhere else: add the need to
  `ferro._patch` instead, so one module and one grid carry the risk.
- When a Pydantic upgrade breaks `tests/test_patch_grid.py`: read the new
  layout around the `model-fields` node and extend `_WRAPPERS` or `_build`;
  never fall back to whole-row validation in silence.
- When a new path rebuilds a `ValidationError` from patch: send it through
  `_rebuilt` with the sent mapping, so no stored column leaves in an error.
