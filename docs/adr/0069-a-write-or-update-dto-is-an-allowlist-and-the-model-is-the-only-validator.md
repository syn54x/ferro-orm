# A write or update DTO is an allowlist, and the model is the only validator

```python
class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=120)
    body: str
    is_featured: bool = False


ArticleWrite = create_dto(
    "ArticleWrite", Article, Write(lambda article: (article.title, article.body))
)
```

```http
POST /articles
{"title": "On sorting", "body": "...", "is_featured": true}
```

`ArticleWrite` lists `title` and `body` and not `is_featured`, so building an `ArticleWrite` from that body, by a framework from the request or by hand as `ArticleWrite(**request_body)`, refuses it with a Pydantic validation error of the "extra forbidden" kind naming `is_featured`, before the model runs. Without that key, the `ArticleWrite` instance is the accepted body, and its `create_instance()` hands the values to `Article`, which validates the whole new row once.

A write or update DTO is a model input: the list of columns a client may send, as a class that subclasses `ModelInput[M]` for a write or its sibling base `ModelUpdate[M]` for an update. It is a `Mapping` and not a Pydantic model, and it gives Pydantic its own core schema, so a framework takes the class itself as a route's body parameter. An instance is the accepted body: constructing one checks the keys, refuses a key the DTO does not list or the model does not have, and keeps the values unvalidated. The values are then validated by the model itself, once: `create_instance(**server_values)` builds an unsaved instance exactly as the model's constructor would from the same values, and `update_instance(row)` applies the sent values to a fetched row through the model's partial update and returns the sent names plus any column a validator changed, so `save(only=...)` writes them. Epic #1034 passed a body through a generated Pydantic class and then through the model, and a value the first class had processed was not always valid input for the second: JSON text held as a list, base64 text held as bytes, a nested model with a masking serializer, a validator that changes its input. Five review rounds each found another such case, and the code that handed a validated body to the model ended with stated limits it could not remove. With the model as the only validator there is no second pass for a value to break in, so the model's own rules are the only rules.

Decided 2026-12-04 (Taylor), for Epic #1074, replacing the generated classes of Epic #1034 and PR #1055. Refusing an unlisted key keeps the ruling of 2026-11-06 (Taylor, #856). Two prototypes of 2026-12-04 ran the model as the only validator on FastAPI and Litestar (68 of 68 rows equal to the constructor's on each), then on Postgres, aliases, strict JSON, client generators and concurrent updates.

Amended 2026-12-07 (Taylor, "Adopt with fixes"), for Epic #1074: a model input is a class, a subclass of `ModelInput[M]` (for an update, `ModelUpdate[M]`, below), and an instance is the accepted body. This replaces the first design, in which `accept()` returned a separate `InputData` bound to the body and a route reached it through `body()`. A prototype of 2026-12-07 (`prototype/1074-input-class-core-schema`) took the class as a bare body parameter on FastAPI and Litestar, with the model validating the values once. The same day Taylor narrowed a body to Python mode ("Yes, narrow story 46 and simplify both"), and made the Litestar piece a plugin alone ("1B"), superseding the decision of 2026-12-04 that built it on Litestar's DTO layer. Taylor also decided that a declared update DTO is `class ArticleEdit(ModelUpdate[Article])` ("B: ModelUpdate[Article]"): `ModelUpdate[M]` is a sibling base of the write form `ModelInput[M]`, and its constructor keeps untyped keywords, so a partial body raises no editor error.

Amended 2026-12-08, for Epic #1074 (the main gate's rounds 1 and 2, Chief of Staff wording): an update's patch carries the columns a validator changes, as the consequences below say, where the decision first said an update never validates an unsent column. A validator that derives a column from a sent one is common Pydantic, and dropping its result would save the new `title` beside a stale `slug` with no error. The empty update saves as a no-op (Taylor, 2026-12-08).

Amended 2026-12-16, for #1085 (Chief of Staff as Proxy for Taylor, citing this decision and AGENTS.md I-13 and I-19): a query's `update(**values)` is validated by the model too. Each keyword, and each recipe value that is a literal, is validated as an assignment by its field, in field order, before the statement is built, and the value bound is what `save()` writes for the validated value. A refused value raises the `ValidationError` `patch()` raises, naming each refused field. The model's `@model_validator`s do not run, since an update has no row to run them on, and a field validator's `info.data` holds only the update's earlier keywords in field order. A frozen field is refused, as an assignment refuses it.

Rejected alternatives:

- **A Pydantic class per DTO that parses the body before the model does** (Epic #1034): the two-class pass above. Turned down by Taylor on 2026-12-04.
- **`accept()` returning a separate `InputData` bound to the body** (the design of 2026-12-04): two objects for one body, and a route needed a wrapper to reach it. Replaced by Taylor on 2026-12-07 ("Adopt with fixes").
- **An update DTO declared on the write base with a class keyword, `class ArticleEdit(ModelInput[Article], kind="update")`**: the write form's typed constructor would require every key, so an editor would flag a partial body. Turned down by Taylor on 2026-12-07 ("B: ModelUpdate[Article]").
- **The Litestar piece built on Litestar's DTO layer, with a `FerroDTO.of(...)`** (decided 2026-12-04): superseded by Taylor on 2026-12-07 ("1B"); Litestar takes the class through Ferro's plugin, as FastAPI takes it through `install(app)`.
- **Pydantic's default, dropping an unlisted key**: a client that sends `is_featured` gets a success and no change, and never learns the field was ignored. A privileged field in a body is a bug or a probe, and both are better seen than dropped.
- **Reading a validated object back into model input**: the code Epic #1034 needed to hand a DTO's instance to the model, and the source of its stated limits. Ferro never reads a class it did not make.

Consequences:

- A write DTO may list the key, which makes it an upsert, and never a generated column. An update DTO never lists the key, a frozen column or a generated column.
- The key check reads the same alias data the model's validator reads, so the keys a client may send for an aliased field are exactly the keys the model accepts. A model whose alias makes one key feed two fields, or reaches into a nested path, is refused when the DTO is made, since no key check can honour it.
- A refused key is the same kind of error the model raises for a bad value, so one handler covers both.
- A body is validated in Python mode, as FastAPI does, so a strict date, UUID or enum column needs a real value from the caller (Taylor, 2026-12-07: "Yes, narrow story 46 and simplify both").
- `as_builtins()` returns the client's values keyed by field name, after the key check and before the model has validated them.
- `create_instance()` on an update DTO's body, and `update_instance()` on a write DTO's body, are refused with the fix named.
- An update validates each sent field once, as an assignment, then runs the model's cross-field rules once on the resulting row, so an old row is patchable when the patch leaves an old value alone. A column a validator changes is part of the patch: it is validated as an assignment when a `before` or `wrap` model validator supplies it, kept and returned when an `after` validator, a validator with `info` or `model_post_init` changes it, and refused when `patch` never writes it (a generated column, say). `update_instance()` and `patch()` return the sent names plus those columns, so `save(only=...)` writes the derived `slug` beside the new `title`, and a column nothing changed stays as it was. A `null` for a column the model declares non-nullable is refused, and a `null` for a nullable one clears it. A failed cross-field rule carries what the caller sent as its input, not the merged row (#1072).
- `patch()` on a model takes a mapping and refuses a Pydantic object, naming the fix.
- An empty update saves as a no-op: `save(only=frozenset())`, and an `only=` that names only the primary key, write nothing, so an empty body through a route answers success with the row unchanged. `exclude=` that leaves no column to write is still refused (Taylor, 2026-12-08, "Escalation 2: (A)").
- A value that is not a column of the model (a password to be hashed) is refused when the DTO is made, naming the hand-written path: the developer writes that request class and builds a model input from its column values, as a mapping.
- A developer may declare a model input as a class of their own, `class ArticleCreate(ModelInput[Article])`, listing its columns by annotation, and a declared update DTO as `class ArticleEdit(ModelUpdate[Article])`. A generated Update DTO is a `ModelUpdate` subclass, and a generated Write DTO a `ModelInput` subclass. `ModelUpdate`'s constructor keeps untyped keywords, so building a partial body by hand raises no editor error. An annotation that differs from the model's field is refused at class definition, with the line to write as the model declares it, as a declared reader's is (ADR-0070).
- A model input class gives a JSON schema cut from the model's own: for an update DTO nothing is required, and a field is nullable only if its column is.
- `create_instance`, `update_instance` and `as_builtins` are Litestar's names for the same acts, and a model input uses them whether a framework built it from a request or the developer built it by hand.
- A hand-written route takes the model input class itself as its body parameter (`body: ArticleCreate` on FastAPI, `data: ArticleCreate` on Litestar), with no wrapper. Each framework registers Ferro once per app: FastAPI with `install(app)`, which answers the model's validation error in FastAPI's usual error form, and Litestar with the plugin `FerroPlugin()` through Litestar's own plugin hooks, never its DTO layer. A body met without that registration is refused naming it.
