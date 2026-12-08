"""A declared reader, `class EssayCard(ModelReader[Essay])`, is the reader the one builder makes.

Each declared class is checked against the reader `create_dto` makes for the
same columns as the oracle: the same metaclass, fields, schema, statement,
rows and refusals.
"""

import inspect
import re
import textwrap
from typing import Annotated, Any, ClassVar, TypeVar

import pytest
from pydantic import (
    AfterValidator,
    Base64Bytes,
    BaseModel,
    ConfigDict,
    SecretStr,
    ValidationError,
    computed_field,
    field_validator,
)
from pydantic.fields import FieldInfo

import ferro
from ferro import (
    Field,
    Forward,
    Model,
    ModelDoesNotExist,
    ModelReader,
    Read,
    Relation,
    Reverse,
    create_dto,
    field_serializer,
    model_serializer,
)
from ferro.dto import declared_field_refusal
from ferro.reader import nested_reader_refusal
from ferro.registry import REGISTRY

pytestmark = pytest.mark.backend_matrix

OWN_CLASS = (
    "For a value that is not a column, write a class of your own and fill it "
    "from the reader's rows."
)


def _models(*, nullable: bool = True) -> Any:
    """`Essay` over `Essayist`, who works for an `Imprint`, and `EssayRemark` over `Essay`.

    `nullable` decides whether `Essay.author_id` allows `None`.
    """

    class Imprint(Model):
        id: int | None = Field(default=None, primary_key=True)
        name: str

    class Essayist(Model):
        __ferro_dtos__ = {
            "EssayistCard": Read(lambda essayist: (essayist.id, essayist.name))
        }

        id: int | None = Field(default=None, primary_key=True)
        name: str
        email: str = ""
        imprint_id: int | None = Field(default=None, foreign_key=Imprint)

        imprint: Relation[Imprint | None] = Forward("imprint_id")

    class Essay(Model):
        __ferro_dtos__ = {"EssayPublic": Read(lambda essay: (essay.id,))}

        id: int | None = Field(default=None, primary_key=True)
        title: str = Field(max_length=80)
        body: str = ""
        is_draft: bool = False
        if nullable:
            author_id: int | None = Field(default=None, foreign_key=Essayist)
        else:
            author_id: int = Field(foreign_key=Essayist)

        if nullable:
            author: Relation[Essayist | None] = Forward("author_id")
        else:
            author: Relation[Essayist] = Forward("author_id")
        remarks: Relation[list["EssayRemark"]] = Reverse("essay_id")

    class EssayRemark(Model):
        id: int | None = Field(default=None, primary_key=True)
        essay_id: int = Field(foreign_key=Essay)

        essay: Relation[Essay] = Forward("essay_id")

    return Essay, Essayist, Imprint, EssayRemark


def _declare(source: str, **names: Any) -> Any:
    """Define the last class `source` writes, with `names` in scope, and return it."""
    scope: dict[str, Any] = {
        "__name__": __name__,
        "Annotated": Annotated,
        "AfterValidator": AfterValidator,
        "Base64Bytes": Base64Bytes,
        "ClassVar": ClassVar,
        "ConfigDict": ConfigDict,
        "Field": Field,
        "ModelReader": ModelReader,
        "computed_field": computed_field,
        "field_validator": field_validator,
        **names,
    }
    source = textwrap.dedent(source)
    exec(source, scope)
    return scope[re.findall(r"^class (\w+)", source, re.MULTILINE)[-1]]


def _fields(reader: Any) -> dict[str, str]:
    return {name: repr(info) for name, info in reader.model_fields.items()}


def _schema(reader: Any) -> dict[str, Any]:
    schema = reader.model_json_schema()
    schema.pop("title")
    return schema


def _as_named(value: Any, declared: Any, made: str) -> str:
    """`value` as text, a declared nested reader's name swapped for the made one's.

    A declared reader may not take a name the model's own `__ferro_dtos__`
    declares, so the nested reader declared beside a made one is named apart,
    and its qualified name says where it was written.
    """
    return (
        repr(value)
        .replace(declared.__qualname__, made)
        .replace(declared.__name__, made)
    )


# -- one mechanism ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_declared_reader_is_the_reader_the_builder_makes(db_url):
    Essay, *_ = _models()

    class EssayRead(ModelReader[Essay]):
        id: int
        title: str

    built = create_dto("EssayRead", Essay, Read(lambda essay: (essay.id, essay.title)))

    assert type(EssayRead) is type(built)
    assert _fields(EssayRead) == _fields(built)
    assert EssayRead.model_json_schema() == built.model_json_schema()
    assert EssayRead.dto_model is Essay
    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    async with ferro.engines.session():
        await Essay(title="Hello", body="x").save()
        [row] = await EssayRead.where(lambda essay: essay.body == "x").all()
        [twin] = await built.where(lambda essay: essay.body == "x").all()
    assert type(row) is EssayRead
    assert row.model_dump() == twin.model_dump() == {"id": 1, "title": "Hello"}


def test_a_declared_reader_keeps_the_models_order_and_where_it_was_written():
    Essay, *_ = _models()

    class EssayCard(ModelReader[Essay]):
        """An essay as a list shows it."""

        title: str
        id: int

    assert EssayCard.dto_name == "EssayCard"
    assert EssayCard.dto_kind == "read"
    assert EssayCard.dto_columns == ("id", "title")
    assert list(EssayCard.model_fields) == ["id", "title"]
    assert EssayCard.__doc__ == "An essay as a list shows it."
    assert EssayCard.__module__ == __name__
    assert EssayCard.__qualname__ == (
        "test_a_declared_reader_keeps_the_models_order_and_where_it_was_written"
        ".<locals>.EssayCard"
    )
    assert issubclass(EssayCard, ModelReader[Essay])


@pytest.mark.asyncio
async def test_a_declared_reader_behaves_as_create_dtos_reader(db_url):
    Essay, *_ = _models()

    class EssayCard(ModelReader[Essay]):
        id: int
        title: str

    made = create_dto("EssayCard", Essay, Read(lambda essay: (essay.id, essay.title)))

    for fact in ("dto_name", "dto_kind", "dto_model", "dto_columns"):
        assert getattr(EssayCard, fact) == getattr(made, fact)
    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    async with ferro.engines.session():
        await Essay(title="Hello", body="x").save()
        statements = [
            (
                await reader.where(
                    lambda essay: essay.is_draft == False  # noqa: E712
                ).all.sql()
            ).sql
            for reader in (EssayCard, made)
        ]
        row, twin = await EssayCard.get(1), await made.get(1)
        for reader in (EssayCard, made):
            with pytest.raises(ModelDoesNotExist):
                await reader.get(99)

    assert statements[0] == statements[1]
    assert type(row).__name__ == "EssayCard" and isinstance(row, EssayCard)
    assert row.model_dump() == twin.model_dump() == {"id": 1, "title": "Hello"}
    assert row.model_dump_json() == twin.model_dump_json()
    frozen = []
    for each in (row, twin):
        with pytest.raises(ValidationError) as refused:
            setattr(each, "title", "x")  # noqa: B010
        frozen.append(refused.value.errors(include_url=False))
    assert frozen[0] == frozen[1]
    saved = []
    for each in (row, twin):
        with pytest.raises(TypeError) as refused:
            await each.save()
        saved.append(str(refused.value))
    assert saved[0] == saved[1]


# -- each field restates its type and nothing else ------------------------------------


def bump(value: str) -> str:
    return value + "!"


def _broadsheets() -> list[Any]:
    """Two models with the same columns, their options in each declaration style."""

    class Broadsheet(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str = Field(max_length=80, unique=True)
        avatar: Base64Bytes
        shout: Annotated[str, AfterValidator(bump)]

    class AnnotatedBroadsheet(Model):
        id: Annotated[int | None, Field(primary_key=True)] = None
        title: Annotated[str, Field(max_length=80, unique=True)]
        avatar: Base64Bytes
        shout: Annotated[str, AfterValidator(bump)]

    return [Broadsheet, AnnotatedBroadsheet]


_CARD = """
class BroadsheetCard(ModelReader[Model]):
    id: int
    title: str
    avatar: Base64Bytes
    shout: Annotated[str, AfterValidator(bump)]
"""


def test_a_declared_field_need_not_repeat_the_models_options():
    for model in _broadsheets():
        card = _declare(_CARD, Model=model, bump=bump)
        assert card.dto_columns == ("id", "title", "avatar", "shout")


@pytest.mark.parametrize(
    ("field", "declared", "line"),
    [
        ("id", "int | None", "id: int"),
        ("title", "int", "title: str"),
        ("avatar", "bytes", "avatar: Base64Bytes"),
        ("shout", "str", "shout: Annotated[str, AfterValidator(bump)]"),
    ],
)
def test_a_field_declared_differently_is_refused_with_the_line_to_write(
    field, declared, line
):
    [Broadsheet, _] = _broadsheets()
    written = f"    {field}: " + _CARD.split(f"    {field}: ")[1].split("\n")[0]
    source = _CARD.replace(written, f"    {field}: {declared}")

    with pytest.raises(TypeError) as refused:
        _declare(source, Model=Broadsheet, bump=bump)

    built = create_dto(
        "BroadsheetCard",
        Broadsheet,
        Read(
            lambda broadsheet: (
                broadsheet.id,
                broadsheet.title,
                broadsheet.avatar,
                broadsheet.shout,
            )
        ),
    )
    scope = {"bump": bump, "Annotated": Annotated, "AfterValidator": AfterValidator}
    expected = declared_field_refusal(
        f"BroadsheetCard.{field}",
        field,
        FieldInfo.from_annotation(eval(declared, scope)),
        built.model_fields[field],
        source="the reader of Broadsheet",
    )
    assert str(refused.value) == expected
    assert str(refused.value).endswith(f"Write `{line}`.")
    assert str(refused.value).startswith(f"BroadsheetCard.{field} is declared ")
    repaired = _declare(
        source.replace(f"    {field}: {declared}", f"    {line}"),
        Model=Broadsheet,
        bump=bump,
    )
    assert repaired.dto_columns == ("id", "title", "avatar", "shout")


@pytest.mark.parametrize(
    ("body", "where", "fix"),
    [
        ('title: str = "x"', "EssayCard.title", "Write `title: str`."),
        ("title: str = Field(max_length=80)", "EssayCard.title", "Write `title: str`."),
        (
            "title: Annotated[str, Field(max_length=80)]",
            "EssayCard.title",
            "Write `title: str`.",
        ),
        (
            "def shout(self) -> str:\n    return self.title",
            "EssayCard.shout",
            OWN_CLASS,
        ),
        (
            '@field_validator("id")\n@classmethod\ndef positive(cls, value):\n'
            "    return value",
            "EssayCard.positive",
            OWN_CLASS,
        ),
        (
            "@computed_field\n@property\ndef loud(self) -> str:\n    return 'x'",
            "EssayCard.loud",
            OWN_CLASS,
        ),
        ("limit: ClassVar[int] = 3", "EssayCard.limit", OWN_CLASS),
        (None, "class EssayCard(ModelReader[Essay]) lists no column", "`id: int`"),
        ("titel: str", "EssayCard.titel", "Did you mean essay.title?"),
        (
            "remarks: list[EssayRemark]",
            "EssayCard.remarks",
            "read those rows through a reader of EssayRemark",
        ),
    ],
)
def test_a_class_body_holds_only_its_columns_restated(body, where, fix):
    Essay, _, _, EssayRemark = _models()
    before = dict(REGISTRY.models())
    lines = '"""Only a docstring."""' if body is None else "id: int\n" + body
    source = "class EssayCard(ModelReader[Essay]):\n" + textwrap.indent(lines, "    ")

    with pytest.raises(TypeError) as refused:
        _declare(source, Essay=Essay, EssayRemark=EssayRemark)

    message = str(refused.value)
    assert message.startswith(where), message
    assert fix in message, message
    assert dict(REGISTRY.models()) == before


def test_a_misspelled_column_is_refused_as_create_dto_refuses_it():
    Essay, *_ = _models()

    with pytest.raises(TypeError) as refused:

        class EssayCard(ModelReader[Essay]):
            titel: str

    assert str(refused.value) == (
        "EssayCard.titel reads essay.titel, but Essay has no column 'titel'. "
        "Did you mean essay.title? A DTO lists its model's own columns only: "
        "remove EssayCard.titel, or write that class yourself."
    )


def test_a_declared_reader_is_found_where_it_was_written():
    Essay, *_ = _models()

    class EssayCard(ModelReader[Essay]):
        id: int

    assert inspect.getsource(EssayCard).splitlines()[0].strip() == (
        "class EssayCard(ModelReader[Essay]):"
    )


# -- model configuration, as a class keyword or as model_config -----------------------

_SPELLINGS = {
    "keyword": "class EssayCard(ModelReader[Essay], {key}={value!r}):\n    id: int\n",
    "body": (
        "class EssayCard(ModelReader[Essay]):\n    id: int\n"
        "    model_config = ConfigDict({key}={value!r})\n"
    ),
}


@pytest.mark.parametrize("spelling", ["keyword", "body"])
@pytest.mark.parametrize(("key", "value"), [("frozen", True), ("extra", "forbid")])
def test_a_setting_the_reader_already_has_is_honoured(spelling, key, value):
    Essay, *_ = _models()

    card = _declare(_SPELLINGS[spelling].format(key=key, value=value), Essay=Essay)

    assert card.model_config[key] == value
    assert card.dto_columns == ("id",)


@pytest.mark.parametrize(
    ("key", "value", "reason", "fix"),
    [
        (
            "frozen",
            False,
            "but a reader's rows are always frozen",
            "",
        ),
        (
            "extra",
            "allow",
            "but a reader takes Essay's model_config, which sets extra='forbid'",
            " To change it for Essay and its readers, set it in Essay's model_config.",
        ),
        (
            "title_x",
            1,
            "but title_x is not a Pydantic model setting",
            "",
        ),
    ],
)
def test_a_setting_the_reader_does_not_honour_is_refused_in_either_spelling(
    key, value, reason, fix
):
    Essay, *_ = _models()
    before = dict(REGISTRY.models())
    messages = {}
    for spelling, source in _SPELLINGS.items():
        with pytest.raises(TypeError) as refused:
            _declare(source.format(key=key, value=value), Essay=Essay)
        messages[spelling] = str(refused.value)

    assert messages["keyword"] == (
        f"class EssayCard(ModelReader[Essay], {key}={value!r}) sets {key}={value!r}, "
        f"{reason}. Remove {key}={value!r} from the class line.{fix}"
    )
    assert messages["body"] == (
        f"EssayCard.model_config sets {key}={value!r}, {reason}. Remove {key!r} "
        f"from EssayCard.model_config.{fix}"
    )
    assert dict(REGISTRY.models()) == before


# -- a nested reader, declared --------------------------------------------------------


def _essayist_badge(Essayist: Any) -> Any:
    class EssayistBadge(ModelReader[Essayist]):
        id: int
        name: str

    return EssayistBadge


@pytest.mark.asyncio
async def test_a_declared_nested_reader_loads_in_one_statement(
    db_url, statement_records
):
    Essay, Essayist, *_ = _models()
    EssayistBadge = _essayist_badge(Essayist)

    class EssayWithAuthor(ModelReader[Essay]):
        id: int
        title: str
        author: EssayistBadge | None

    made = create_dto(
        "EssayWithAuthor",
        Essay,
        Read(lambda essay: (essay.id, essay.title), nested={"author": "EssayistCard"}),
    )

    assert EssayWithAuthor.__ferro_nested__ == {"author": EssayistBadge}
    assert list(EssayWithAuthor.model_fields) == ["id", "title", "author"]
    for facts in (_fields, _schema):
        assert _as_named(facts(EssayWithAuthor), EssayistBadge, "EssayistCard") == (
            repr(facts(made))
        )
    await ferro.connect(db_url, auto_migrate=True, identity_map=False)
    async with ferro.engines.session():
        ada = await Essayist.create(name="Ada")
        await Essay.create(title="Hello", author_id=ada.id)
        await Essay.create(title="Draft")
        statement_records.clear()
        rows = await (
            EssayWithAuthor.where(lambda essay: essay.id > 0)
            .order_by(lambda essay: essay.id)
            .all()
        )
        [statement] = [record.sql for record in statement_records]
        twins = (
            await made.where(lambda essay: essay.id > 0)
            .order_by(lambda essay: essay.id)
            .all()
        )
        sqls = [
            (await reader.where(lambda essay: essay.id > 0).all.sql()).sql
            for reader in (EssayWithAuthor, made)
        ]

    assert statement.count("LEFT JOIN") == 1
    assert type(rows[0].author) is EssayistBadge
    assert rows[1].author is None
    assert [row.model_dump() for row in rows] == [twin.model_dump() for twin in twins]
    assert [row.model_dump_json() for row in rows] == [
        twin.model_dump_json() for twin in twins
    ]
    assert rows[0].model_dump() == {
        "id": 1,
        "title": "Hello",
        "author": {"id": 1, "name": "Ada"},
    }
    assert sqls[0] == sqls[1]


def _nesting_reader(Essayist: Any, Imprint: Any) -> Any:
    class ImprintCard(ModelReader[Imprint]):
        id: int
        name: str

    class EssayistWithImprint(ModelReader[Essayist]):
        id: int

        imprint: ImprintCard | None

    return EssayistWithImprint


@pytest.mark.parametrize(
    ("nullable", "annotation", "fix"),
    [
        (True, "EssayistBadge", "Write `author: EssayistBadge | None`."),
        (True, "EssayCard | None", "Write `author: <a reader of Essayist> | None`."),
        (True, "int", "Write `author: <a reader of Essayist> | None`."),
        (
            True,
            "EssayistWithImprint | None",
            "Write `author: <a reader of Essayist without nested=> | None`.",
        ),
        (False, "EssayistBadge | None", "Write `author: EssayistBadge`."),
    ],
)
def test_a_nested_field_is_refused_with_the_line_to_write(nullable, annotation, fix):
    Essay, Essayist, Imprint, _ = _models(nullable=nullable)
    names = {
        "Essay": Essay,
        "EssayistBadge": _essayist_badge(Essayist),
        "EssayCard": create_dto("EssayCard", Essay, Read(lambda essay: (essay.id,))),
        "EssayistWithImprint": _nesting_reader(Essayist, Imprint),
    }
    before = dict(REGISTRY.models())
    source = f"""
    class EssayWithAuthor(ModelReader[Essay]):
        id: int

        author: {annotation}
    """

    with pytest.raises(TypeError) as refused:
        _declare(source, **names)

    message = str(refused.value)
    assert message.startswith("EssayWithAuthor.author "), message
    assert message.endswith(fix), message
    assert dict(REGISTRY.models()) == before
    if annotation == "EssayistBadge":
        assert message == nested_reader_refusal(
            Essay,
            "author",
            names["EssayistBadge"],
            optional=False,
            where="EssayWithAuthor.author",
        )


# -- what binds a declared class to its model ----------------------------------------


class Shade(BaseModel):
    width: int


T = TypeVar("T")


class Stamp:
    pass


@pytest.mark.parametrize(
    ("line", "fix"),
    [
        ("class EssayCard(ModelReader):", "class EssayCard(ModelReader[<Model>])"),
        (
            "class EssayCard(ModelReader[Shade]):",
            "class EssayCard(ModelReader[<Model>])",
        ),
        ("class EssayCard(ModelReader[T]):", "class EssayCard(ModelReader[<Model>])"),
        (
            "class EssayCard(ModelReader[Essay], Stamp):",
            "class EssayCard(ModelReader[Essay])",
        ),
        ("class EssayCard(EssayPreview):", "class EssayCard(ModelReader[Essay])"),
    ],
)
def test_a_class_line_names_its_model_in_the_generic_base(line, fix):
    Essay, *_ = _models()

    class EssayPreview(ModelReader[Essay]):
        id: int

    before = dict(REGISTRY.models())

    with pytest.raises(TypeError) as refused:
        _declare(
            f"{line}\n    id: int\n",
            Essay=Essay,
            Shade=Shade,
            T=T,
            Stamp=Stamp,
            EssayPreview=EssayPreview,
        )

    assert fix in str(refused.value), str(refused.value)
    assert str(refused.value).startswith(line.removesuffix(":")), str(refused.value)
    assert dict(REGISTRY.models()) == before


# -- the read-only refusals, as create_dto makes them ---------------------------------


def _read_only_models() -> list[tuple[Any, str]]:
    """A model per refusal `create_dto` makes for a `Read`, and the column it refuses."""

    class Strongbox(Model):
        id: int | None = Field(default=None, primary_key=True)
        token: SecretStr

    class Despatch(Model):
        id: int | None = Field(default=None, primary_key=True)
        note: str

        @field_serializer("note")
        def shout(self, note: str) -> str:
            return note.upper()

    class Almanac(Model):
        id: int | None = Field(default=None, primary_key=True)
        year: int

        @model_serializer
        def whole(self) -> dict[str, Any]:
            return {"year": self.year}

    return [(Strongbox, "token"), (Despatch, "note"), (Almanac, "year")]


@pytest.mark.parametrize("index", [0, 1, 2])
def test_a_read_only_column_is_refused_as_create_dto_refuses_it(index):
    model, column = _read_only_models()[index]
    row = model.__name__.lower()
    name = f"{model.__name__}Card"
    before = dict(REGISTRY.models())

    with pytest.raises(TypeError) as made:
        create_dto(name, model, Read(eval(f"lambda {row}: ({row}.{column},)")))
    with pytest.raises(TypeError) as declared:
        _declare(f"class {name}(ModelReader[Model]):\n    {column}: str\n", Model=model)

    made_where = f"create_dto({name!r}, {model.__name__}, ...) lists {row}.{column}"
    expected = (
        str(made.value)
        .replace(made_where, f"{name}.{column} reads {row}.{column}")
        .removesuffix(f"leave {row}.{column} out of the Read lambda")
    )
    assert str(declared.value).removesuffix(f"remove {name}.{column}") == expected
    assert str(declared.value).startswith(f"{name}.{column} reads {row}.{column}, ")
    assert dict(REGISTRY.models()) == before


def test_a_name_the_models_dtos_declare_is_refused_as_create_dto_refuses_it():
    Essay, *_ = _models()

    with pytest.raises(TypeError) as made:
        create_dto("EssayPublic", Essay, Read(lambda essay: (essay.id,)))
    with pytest.raises(TypeError) as declared:

        class EssayPublic(ModelReader[Essay]):
            id: int

    assert str(declared.value) == str(made.value).replace(
        "create_dto('EssayPublic', Essay, ...)", "EssayPublic"
    )


# -- not on the model ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_declared_reader_is_neither_listed_registered_nor_migrated(db_url):
    Essay, *_ = _models()
    await ferro.connect(db_url, auto_migrate=True)
    before = dict(REGISTRY.models())

    class EssayCard(ModelReader[Essay]):
        id: int
        title: str

    class EssayTeaser(ModelReader[Essay]):
        body: str

    report = await ferro.migrate(destructive=True)

    assert "EssayCard" not in Essay.dtos() and "EssayTeaser" not in Essay.dtos()
    assert dict(REGISTRY.models()) == before
    assert report.statements == ()
