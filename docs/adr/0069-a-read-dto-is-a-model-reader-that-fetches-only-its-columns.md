# A read DTO is a model reader that fetches only its columns and validates nothing

```python
class Article(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(max_length=120)
    body: str
    is_featured: bool = False


ArticleRead = create_dto(
    "ArticleRead", Article, Read(lambda article: (article.id, article.title))
)

article = await ArticleRead.get(7)   # selects "id" and "title", and no other column
article.model_dump()                 # {'id': 7, 'title': 'On sorting'}: Article's dump of the same columns
article.title = "Sorted"             # refused: a reader row is frozen
await article.save()                 # refused, naming Article.get as the fetch to use
```

Row 7 was saved with a 130-character title before `max_length=120` was added. `ArticleRead.get(7)` still returns it.

A read DTO is a model reader: a class bound to one model that fetches only the columns it lists, so a column nobody listed never leaves the database. The core fills its rows as stored, as it fills every hydrated instance, with no validator run, and a row is sent exactly as the model would send the same columns. A reader is a sibling of `Model`, neither its base class nor a model: it owns no table, and borrows the table, columns, key and converters of the model it is bound to. Epic #1034's read DTO fetched every column of the row, the unlisted ones included, and then copied the listed ones into a second class.

Decided 2026-12-04 (Taylor), for Epic #1074. A prototype of 2026-12-04 on a real Ferro build showed the borrowed-table design works without a second registered class: a reader row's dump equalled the full row's on 16 column kinds on SQLite and Postgres, and a declared reader typed under two type checkers.

Amended 2026-12-07 (Taylor, "2A"), for Epic #1074: a declared reader is bound to its model through the generic, `class ArticleCard(ModelReader[Article])`, matching a declared model input (ADR-0068), and its fields follow the model's declaration order (Taylor, "3A").

Rejected alternatives:

- **Fetch the model's row and copy the listed columns into a read class** (Epic #1034): every column leaves the database, and each row is built twice.
- **Validate a row on the way out**: a rule tightened after rows exist would turn every read of an older row into an error the client cannot fix. A reader sends what is stored, as a fetched model instance does, and checks no type on the way out.
- **A reader as the base class of `Model`**: the prototype showed the two share four method bodies and nothing else, so they are siblings.
- **A reader spelled through a class attribute of the model**: tried in the prototype and not kept.
- **A declared reader bound by a class keyword, `class ArticleCard(ModelReader, of=Article)`**: `ty` cannot follow the keyword, so the reader's model has no type there. Turned down by Taylor on 2026-12-07 ("2A") for the generic, which lets the reader's model type as `type[Article]`.

Consequences:

- A reader row is a frozen projected record (ADR-0007, as amended for Epic #1074), outside the session's identity map. Assigning to it fails loudly, and saving, deleting or patching it is refused with the model fetch to use named.
- A reader's key is typed without `None`, since a reader is only ever filled from a saved row.
- A reader offers the model's read entry points (fetch by key, fetch by key or none, all, a predicate query, a named connection) and no further projection, since it already is one. A filter on a reader may use a column the reader does not list.
- A reader nests the reader of a forward-related model, one level deep, loaded in the same statement. A nested reader of the wrong model, or a non-optional one over a nullable key, is refused with the line to write. A reverse list, a many-to-many and a computed field are refused, naming the hand-written path: the developer fills a response class of their own from rows or reader rows, and Ferro never reads it.
- A reader that lists a secret column is refused, so a secret is never sent as stars or as its value. A reader over a column the model sends through a serializer method of the model is refused, naming the two fixes: move the rule into the column's type, or leave the column out.
- A declared reader is a class the developer writes, `class ArticleCard(ModelReader[Article])`, bound to its model through the generic, so a type checker has a name for its rows. Its class definition is checked against the model and refused, with the line to write as the model declares it, when a field is unknown or declared differently; a field's options need not be repeated. It and a reader made from the model's declaration are one mechanism. `Model.dtos()` does not list it, and a router is handed it explicitly.
- A reader's fields follow the model's declaration order, not the order the declaration's lambda names them, as writes and dumps do.
- The registry and migration planning never see a reader, so defining one changes nothing about the tables.
- The core fills a reader row's values directly, as AGENTS.md I-2 records; moving values in Python after the fetch is not the design.
