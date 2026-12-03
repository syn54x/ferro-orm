# A read DTO checks types only

```python
class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=120)
```

```python
# articles_dtos.py
class ArticleRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
```

Row 7 was saved with a 130-character title before `max_length=120` was added. `GET /articles/7` still returns it.

A read DTO carries a saved row's columns out. It is built with `model_validate`, so a value of the wrong type is refused at the boundary, and it carries none of the model's constraints or validators: those are rules for what a client may send, and the row passed them when it was written. A fetched model instance is not validated again either. A serializer in a column's `Annotated` metadata stays, because it says how the value is sent. The key is typed without `None`, because a read DTO is only ever built from a saved row.

Decided 2026-12-01 (Taylor), for the DTO spec of map #843.

Rejected alternative:

- **Carry every constraint and validator, as a write DTO does**: the read schema then documents `maxLength`, but a rule tightened after rows exist turns every read of an older row into a validation error, a 500 the client cannot fix.

Consequences:

- A read DTO's JSON schema shows a column's type and no `maxLength`, `pattern` or range.
- Bringing old rows under a new rule is a data migration, never something a read does.

Amended (2026-12-02, Taylor, #1042): the sample class above is not what sync writes. A generated read class takes `model_config = config(Article, kind="read")`, which sets `from_attributes=True` and leaves out the model settings that constrain or change a value, and names its model in `__ferro_dto__ = (Article, "ArticleRead")`. A serializer the model applies to a column stays whether it sits in the column's `Annotated` metadata or is a `@field_serializer` on the model that takes no `self`, so the DTO sends the value the way the model does. A `@field_serializer` that takes `self` may read a column the DTO does not hold, so a read DTO refuses that column, naming the `@staticmethod` and `Annotated` spellings.

Amended (2026-12-02, Taylor, #1042, the type by reference): a generated read class prints each field as the model spells it, `type` alias names kept and the key without `None`, and takes the type it checks from `read_column(Article, "title")` in the field's `Annotated`, as ADR-0067 amended the same day describes. That type is the column's type with every constraint and validator left behind, at any depth, and its serializers kept where they sat; two different serializers in one type are no longer refused, since each stays where it is. Metadata that builds its own schema and both validates and serializes, such as the encoder in `Base64Bytes`, keeps how it sends a value and leaves behind how it reads one, because the stored value is already what it made. The walk that leaves them behind is the one place Ferro still reads annotations by hand, so it works under a closed list: it rebuilds `Annotated`, unions, `list`, `tuple`, `dict` and a `type` alias whose parameters are plain type variables each given an argument, which the DTO grid (`tests/test_dto_grid.py`) proves place by place against the model. A constraint or validator anywhere else (inside another generic class, inside an alias that refers to itself, or inside an alias whose parameter is left to its default) is refused, naming the fix, never kept or dropped in silence. A key through an alias whose parameter is left to its default is refused the same way, since whether it holds `None` cannot be read. A read field keeps the model field's output settings (`exclude`, `exclude_if`, `serialization_alias`), so a column the model excludes from its dump is read into the DTO and left out of what it sends, as the model leaves it out.
