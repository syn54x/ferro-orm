---
title: A custom __init__ makes pydantic-core validate JSON in Python mode
type: issue
tags: [python, pydantic, validation, gotcha]
related_files:
  - src/ferro/models.py
  - tests/test_strict_json_validation.py
related_issues: [1070]
captured: 2026-12-04
---

# A custom __init__ makes pydantic-core validate JSON in Python mode

A model that defines `__init__` refuses a strict field's JSON spelling, which a plain Pydantic model takes:

```python
class Event(Model):
    id: int | None = Field(default=None, primary_key=True)
    at: datetime = Field(strict=True)

Event.model_validate_json('{"at": "2026-03-01T15:00:00Z"}')
# before the fix: ValidationError: datetime_type, Input should be a valid datetime
```

The takeaway: a Ferro model's core schema has `custom_init` turned off, so validation never runs `Model.__init__`, and the constructor's refusals live elsewhere on the validate path.

## Why it happens

Pydantic sets `custom_init=True` on the core schema of any model whose `__init__` is not `BaseModel.__init__`. pydantic-core then parses the JSON, hands the result to `__init__` as Python keyword arguments, and `__init__` validates them in Python mode. In Python mode a strict `datetime` takes only a `datetime` object, so the JSON string is refused. Strict `datetime`, `date`, `timedelta`, `UUID`, `bytes`, enum, `Decimal`, `tuple` and `set` all break this way; `int`, `str`, `float` and `bool` read the same in both modes.

`Model.__init__` exists to refuse three keywords with a `TypeError` that names the fix: a retired field, a generated column and a relation.

## The fix

`Model.__get_pydantic_core_schema__` (the public schema hook) sets `custom_init` to `False` on the model schema when the class's `__init__` is `Model.__init__`. A subclass that writes its own `__init__` keeps `custom_init`, and its `__init__` runs on validation as Pydantic intends. Pydantic's private marker `__init__.__pydantic_base_init__` would do the same in one line, but it is private, so Ferro does not use it.

The constructor still runs `Model.__init__`, so `Player(team=team)` keeps its `TypeError`. On the validate path the three refusals move:

- A generated column gets a before validator on its inner schema, inside its default wrapper. A body that sets it is a `ValidationError` of type `generated_column` at that key, ending `; drop <name> from the input`. A body without the key still takes the default, and the JSON schema reads the inner schema, so it does not change. The default schema carries `validate_default=False`, because under `validate_default=True` Pydantic would run the placeholder `None` through the refusal for a body that never set the key. The refusal also reaches `model_validate(obj, from_attributes=True)`: an object with an attribute named after the generated column is refused. The hook reads `generated` from each field's `FerroField` metadata, because `__ferro_generated__` is published later, by the schema compile.
- A retired field's name or a relation's name is Pydantic's own `extra_forbidden` (`Extra inputs are not permitted`), which no longer names the fix.

## Why a relation or retired name reads `extra_forbidden`

1. Pydantic has no hook to reword `extra_forbidden`.
2. A `before` or `wrap` model validator that could name the fix puts strict `datetime` and `Decimal` from JSON back in Python mode, on a plain Pydantic model too, which is this bug again.
3. A retired or relation name cannot be a refusing entry in the core schema: a `model-fields` entry cannot be optional, so no default reports it as missing, and a `default_factory` that raises `PydanticOmit` escapes as an exception.
4. A retired or relation name is not a field, so "extra input" is true of it, and an HTTP route gets a 422 where it got a `TypeError`.

## What still refuses strict JSON

A model with a `before` or `wrap` model validator of its own still refuses a strict `datetime` from JSON. That is Pydantic's behaviour on a plain model too: the model validator sees Python values, so the fields validate in Python mode.

## How to recognize it

A strict field fails from `model_validate_json` with a `*_type` or `is_instance_of` error on an input that is the field's normal JSON spelling, and the same field on a plain `BaseModel` passes. Look for a custom `__init__`, or a `before` / `wrap` model validator, on the model.
