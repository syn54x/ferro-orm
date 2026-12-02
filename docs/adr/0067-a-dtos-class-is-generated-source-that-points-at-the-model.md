# A DTO's class is generated source that points at the model

```python
class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: Annotated[str, AfterValidator(lambda value: value.strip())] = Field(max_length=120)
    tags: list[str] = Field(default_factory=list)

    __ferro_dtos__ = {
        "ArticleWrite": Write(lambda article: (article.title, article.tags)),
    }
```

```python
# articles_dtos.py, written by `ferro dto sync`
class ArticleWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, column(Article, "title")]
    tags: list[str] = column(Article, "tags")
```

A model declares its DTOs once, as data, and `ferro dto sync` writes one class per DTO into a module beside the model's. The file holds what a type checker reads: each class's name, its fields, their types, and which are required. Each field's definition (its constraints, its default, its `Annotated` validators and serializers) is taken from the model's own field when the file is imported, with the field's database options left behind. A model's `@field_validator` over listed fields is attached the same way, through the model class.

A class built at runtime is invisible to a type checker: Python has no way to write "`Article` minus twelve fields" as a type, so `payload: ArticleWrite` is an error wherever user code names it. A class a checker can see is written in source, and a class written by hand repeats every field and type. So Ferro writes the source.

The file stores a fingerprint of what it was written from: each DTO's name and kind, its listed columns in order, their types, and the validators it carries. An import of a file whose fingerprint no longer matches the model is refused, naming `ferro dto sync`; `ferro dto check` reports the same for CI. A change to a constraint or a default needs no new file, because the file never held it.

Decided 2026-12-01 (Taylor), for the DTO spec of map #843. The generated file is from #853 (2026-11-06); pointing at the model replaces the sentence there and in #869 that the generator writes each field's constraints into the file.

Rejected alternatives:

- **Build the classes at runtime** (`create_model`): no type for user code to name.
- **Hand-written classes checked against the model**: every field and type written twice, which is what a DTO declaration exists to avoid.
- **A model composed from DTO mixins**: an instance of the model passes as its own read DTO, so the type is no boundary.
- **Write each field's constraints, defaults and validators into the file**: the file then shows every rule, but Ferro must turn every Pydantic field feature back into source, refuse what cannot be written (a lambda in `AfterValidator`, a default that is no literal), and the file is wrong between a model edit and the next sync.

Consequences:

- A reader of the generated file sees `column(Article, "title")` and reads the rule on the model.
- The generated module imports the model's module, so a model's module never imports its DTOs.
- A model with no `__ferro_dtos__` in its own class body has no DTOs; a subclass declares its own.

Amended (2026-12-02, Taylor, #1042): a DTO carries no validator, because a validator must run once, on a whole row. A write or update DTO checks the shape of a request: each field's type, the constraints its column declares (`max_length=120`, an `annotated_types` bound, `StringConstraints`), a null for a column that is not nullable, and a field it does not list. No `@field_validator`, no `@model_validator` and no `AfterValidator`, `BeforeValidator`, `WrapValidator` or `PlainValidator` in a column's `Annotated` metadata, or inside a `type` alias it names, is attached, and no serializer either, since a serializer says how a value is sent out and belongs to a read DTO, so the sentence above about a model's `@field_validator` no longer holds, and in the sample the `AfterValidator` that strips `title` runs on the model alone. The model runs every validator when `Article(**body.model_dump())`, `create()` or `patch()` builds the row, so a validator that transforms a value applies once and one that compares two columns sees both. A DTO takes a column in its declared type; if a validator accepts more, the model says so with `json_schema_input_type`: `tags: Annotated[list[str], BeforeValidator(split, json_schema_input_type=str | list[str])]` types the DTO field `str | list[str]`, with none of the column's constraints, which the model checks on the value after the validator (the input type may sit on a validator in the column's type or on a `@field_validator`, and the validator that runs first decides, as pydantic's JSON schema does). The sample class is also not what sync writes: a generated class takes its settings from the model, `model_config = config(Article, extra="forbid")`, and names the model and DTO it came from in `__ferro_dto__ = (Article, "ArticleWrite")`. The fingerprint is a digest of the generated file's text, apart from the `require_current(...)` call that holds it, so it changes exactly when a line of the file would: a DTO's name, kind or order, a field's type, whether a write field is required (so adding or removing a default makes the file stale), a nested relation's target and whether it may be `None`, and the field serializers a read class says it sends through. A constraint, a default's value or a validator needs no new file. The `require_current(...)` call comes ahead of the file's other imports, so a stale file is refused before it imports a model the module no longer has or a class reads a column that left the model.

Amended (2026-12-02, Taylor, #1042, panel round 2): `ferro dto sync` and `ferro dto check` import the models with each generated module served from memory. An application often imports its generated files on the way to its models (a package `__init__` that imports its routes, which import `app.models_dtos`), and the file on disk may be stale, which refuses its import, or not written yet, so the command that fixes it could not run. While the two verbs import the models, an import of a generated `<module>_dtos`, or of a missing one beside an importable models module, runs the source sync would write now; before it reads a module's DTOs it imports every configured models module, so a nested field's target is defined whichever module the import reached first. Those in-memory modules are removed when the import is done, so application code imported during the command sees the classes sync is about to write, never the file on disk. A generated file the application still imports for a module that declares no DTO any more is refused, naming the import to remove. Every other `ferro` verb imports the files from disk and still refuses a stale one, naming `ferro dto sync`. The `require_current(...)` call names the models modules its nested fields point into and imports them before it reads the DTOs, so a file imports on its own in a fresh interpreter, and a target module that no longer imports makes the file stale. Rejected: a process switch that turns `require_current` into a no-op while sync runs (a stale file's class bodies would still run and fail on a column the model dropped, and a missing file still fails to import), and refusing with an instruction to delete the file or comment out the application's import (the developer would edit code to run the command that writes it).
