# A DTO is made in memory and never written to a file

```python
class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=120)
    body: str
    is_featured: bool = False

    __ferro_dtos__ = {
        "ArticleRead": Read(lambda article: (article.id, article.title, article.body)),
        "ArticleWrite": Write(lambda article: (article.title, article.body)),
        "ArticleUpdate": Update(lambda article: (article.title, article.body)),
    }


Article.dtos()   # the three DTOs, resolved: each one's name, kind, model and columns
```

A model declares its DTOs once, on the model, in `__ferro_dtos__`: a dict from a DTO's name to `Read(...)`, `Write(...)` or `Update(...)` around a lambda that names the columns, its parameter named after the model as a query's is. Ferro makes them in memory. `Model.dtos()` returns each one resolved, and `create_dto(name, Model, declaration)` resolves one, which is what `Model.dtos()` calls per entry and what a developer calls for a model they cannot edit. No file is written and no command is run. Epic #1034 generated a class per DTO into a committed file, so that a type checker could see it, and the file needed two commands, a staleness check and an import hook to stay usable.

Decided 2026-12-04 (Taylor), for Epic #1074, with its known costs accepted: a name taken from `Model.dtos()` is a run-time value and not a type, nested readers are named by string, and `dtos` is a reserved name.

Amended 2026-12-07 (Taylor), for Epic #1074: a DTO's name, kind, model and columns are properties of its class's metaclass ("We can name the metaclass properties `dto_columns` and `dto_kind`, etc in order to mitigate field name conflicts."), and its columns follow the model's declaration order ("3A").

Rejected alternatives:

- **A generated source file, in any form, and a command to make one** (Epic #1034, PR #1055): turned down by Taylor on 2026-12-04, for the commands, the staleness check and the import hook above.
- **A second Pydantic class per DTO built at run time**: a write or update DTO is a model input, a `Mapping` and not a Pydantic model, so a body passes through no Pydantic class before the model (ADR-0068), and a read DTO is a model reader (ADR-0069).
- **A DTO's facts as a computed field of its class**: a computed field enters every dump, so a row or a body would carry them.

Consequences:

- Where a developer wants a name a type checker understands, they declare a reader or a model input as a class of their own, `class ArticleCard(ModelReader[Article])` or `class ArticleCreate(ModelInput[Article])` (ADR-0069, ADR-0068). An instance built from a write DTO's body is the model's own type.
- A reader class and a model input class each give `dto_name`, `dto_kind`, `dto_model` and `dto_columns` as properties of their metaclass, so the class answers and a row or a body never does, and a column may share any of those names. `dto_columns` follows the model's declaration order, as writes and dumps do, not the order the lambda names the columns.
- A model may declare several DTOs of one kind, such as a public read and an admin read. A subclass inherits none of its parent's DTOs, so two models never claim one DTO name, and `create_dto` refuses a name the model's declaration already uses.
- A declaration that lists something that is not a column of the model is refused when the DTO is made, at import, with a message naming the hand-written path. Every refused declaration names the DTO, the column and the fix.
- `dtos`, and every other name the feature adds to every model, is refused as a field name when a model is defined, with the fix named.
- What each kind may list is the table Epic #1034's guide settled, unchanged.
