# A nested value is stored as held, or the write is refused

```python
from pydantic import BaseModel
from ferro import Field, Model, field_serializer   # the serializer comes from ferro


class Card(BaseModel):
    number: str

    @field_serializer("number", skip_on_save=True)
    def mask(self, v):
        return "****" + v[-4:]


class Lamp(Model):
    id: int | None = Field(default=None, primary_key=True)
    card: Card


lamp = Lamp(id=1, card=Card(number="4111111111111111"))
lamp.model_dump()["card"]          # {'number': '****1111'}: output is still masked
await lamp.save()                  # the row holds {"number": "4111111111111111"}
(await Lamp.get(1)).card.number    # '4111111111111111', in a later session
```

A JSON column's stored form is the dump a write makes of the value: Pydantic's JSON dump, keyed by field name, made with Ferro's save marker as its context. A fetch reads it back by validating it. A write whose dump does not read back equal to the value held is refused with a `DataError` before any statement is sent, so a row never holds a value the instance did not. A serializer leaves the stored form in one way only: it is declared through Ferro's wrapper (`ferro.field_serializer`, `ferro.model_serializer`, `ferro.PlainSerializer`, `ferro.WrapSerializer`) with `skip_on_save=True`. The wrapper is Pydantic's own plus that keyword, and the function under it is written as for Pydantic. On a save the function is not called and the value is serialized as its declared type would be with no serializer on it; every other dump still calls it.

The same `Card` with the serializer imported from `pydantic` is refused at the write:

```text
DataError: Lamp.card would not read back as it was saved: number in the stored JSON does not read back as the value the instance holds. If a serializer changes the value, import it from ferro in place of pydantic and pass skip_on_save=True. If a validator changes or rejects the value it is given, import it from ferro in place of pydantic and pass skip_on_load=True. The nested model must read back what it dumps.
```

Before this, the row held `{"number": "****1111"}` and nothing raised: the real number was gone once the instance was.

Decided 2026-12-04 (Taylor): "Refuse at save is a reasonable first solution, but maybe isn't the best. Can Ferro provide an interface or some other means of allowing the user to skip a serializer during save?" and, on the shape of that interface, "The user basically gets to write their pydantic validators / serializers normally".

Rejected alternatives:

- **A `ferro.saving(info)` helper the user calls inside a normal Pydantic serializer.** The user has to change how the function is written, and every serializer grows a branch.
- **Ferro's own serializer-free walk of nested values.** It stores faithfully, but it is a second serialization engine beside Pydantic's: unions, dataclasses, `NamedTuple`, `RootModel` and every type whose only JSON form is a serializer would each need a rule.
- **Refusing at class definition every nested model with a serializer.** It costs nothing at runtime, but it refuses serializers that read back, such as one that writes a `Decimal` as text.

Consequences:

- One function, `refuse_changed_stored_form` in `src/ferro/_bind_payload.py`, makes the check, and every write that sets a JSON column with a hydration converter calls it: `save()` as insert, update and upsert, `bulk_create()` (every row before the first statement) and the `SET` literals of a query `update()` in both forms. A column a `save(only=...)` does not set is not checked.
- A value that is already plain JSON data (a `dict` given to `update()`) equals its dump and passes without a read-back.
- The read-back is compared with the value held as the column's type reads it, never by running a validator on the value held. A nested model is its fields and extras, since no dump carries a private attribute. A list and a tuple hold the same items in order, and a set holds the items of either, so `update(ids=[one])` on a `set[UUID]` column is stored. An item given as another type than the field declares (`'2026-01-01'` in a `tuple[date, date]`) is refused, naming the declared type.
- The refusal names the model, the column and the path to the difference (`number`, `[0]`), and prints neither value. A field a serializer masks is one its owner marked sensitive, and an exception's text reaches logs and error trackers. For the same reason a read-back that does not validate is named by Pydantic's error type (`value_error`), never by the validator's own message, which can quote its input.
- A read-back that raises anything but a validation error (a validator that fails on its own output) is refused the same way, naming the column and the exception's type.
- A nested `SecretStr` or `SecretBytes` (stored as its mask) and a nested `Field(exclude=True)` field holding a non-default value have no stored form and are refused, each with its own fix.
- The save marker is one object, `SAVING` in `src/ferro/_stored_json.py`, which that module's two writers pass as the dump's context. `src/ferro/serializers.py` holds the one function that reads it, by identity, so no context a user passes is taken for a save.
- The cost, measured: about 7 µs per save for one nested-model column, and nothing for a model without one.
- A serializer on the Ferro model's own column still runs on a save unless it is declared `skip_on_save=True`; top-level columns are not read back.
- A fetch re-runs a nested model's validators. That is the other half of the pair, decided in the amendment below.

## Amended 2026-12-04: a validator is skipped on a load by skip_on_load=True

```python
import hashlib

from pydantic import BaseModel
from ferro import Field, Model, field_validator   # the validator comes from ferro


class Account(BaseModel):
    pin: str

    @field_validator("pin", skip_on_load=True)
    @classmethod
    def hash_pin(cls, v):
        return hashlib.sha1(v.encode()).hexdigest()[:8]


class Wallet(Model):
    id: int | None = Field(default=None, primary_key=True)
    account: Account


wallet = Wallet(id=1, account=Account(pin="1234"))
wallet.account.pin                      # '7110eda4': the validator ran once, at construction
await wallet.save()                     # the row holds {"pin": "7110eda4"}
(await Wallet.get(1)).account.pin       # '7110eda4' in a later session; before this, '090b247f'
Account.model_validate({"pin": "1234"}) # still hashes: only Ferro's fetch skips it
```

A fetch validates the stored document with Ferro's load marker as the validation's context. A validator leaves a load in one way only: it is declared through Ferro's wrapper (`ferro.field_validator`, `ferro.model_validator`, `ferro.BeforeValidator`, `ferro.AfterValidator`, `ferro.PlainValidator`, `ferro.WrapValidator`) with `skip_on_load=True`. On a load an `after` or `before` validator is passed over, a `wrap` validator's handler runs alone, and a `plain` validator gives way to the declared type's own validation. Every other validation still calls the function.

Decided 2026-12-04 (Taylor): "Yes, skip_on_load" and "The user basically gets to write their pydantic validators / serializers normally".

Rejected alternatives:

- **Refusing at class definition every nested model with a validator.** Most validators are safe to run twice (a strip, a lower-casing, a range check), and nothing in a declaration says which are not.
- **Building a nested model without validating.** Validation is what turns stored JSON into the declared types: a `datetime` from its text, a nested model from its `dict`.
- **A helper the user calls inside a normal Pydantic validator.** The user has to change how the function is written.

Consequences:

- A validator without the keyword runs on every fetch, as before. A write whose value it would change or reject on the way back is refused by the read-back above, and the refusal names `skip_on_load=True`.
- `read_stored_json` in `src/ferro/_stored_json.py` is the one reader of a stored document and the one place that passes the load marker, `LOADING`. The read-back of a write goes through the same reader, so a validator skipped on a fetch is skipped there too. `src/ferro/validators.py` holds the one function that reads the marker, by identity.
- A row saved from an instance that was fetched before this change may already hold a value validated twice (the hash of a hash). Ferro can neither detect nor repair it.
- On the Ferro model's own fields a fetch runs no validator at all, so the keyword is accepted there and changes nothing.
- The cost, measured: passing the context adds nothing to a validate (650 ns against 652 ns). A wrapper without the keyword is Pydantic's own.
- Pydantic itself runs a model's `after` validator again when an instance is passed to another model's constructor. That is outside a load and outside this rule.
