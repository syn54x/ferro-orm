"""Model inputs: the class a write or update DTO resolves to, whose instance is a body a client sent.

`class ArticleDraft(ModelInput[Article])` lists the columns a client may send
to make a row, and `Write(...)` in a model's `__ferro_dtos__` makes the same
kind of class; `class ArticleEdit(ModelUpdate[Article])` and `Update(...)` do
the same for a change to a saved row. An instance holds the keys as sent,
after one key check, and its values unvalidated; `create_instance()` hands
them to the model, which validates the whole new row once, and
`update_instance(row)` applies them to a fetched row through `patch`. The
class is a `Mapping`, not a Pydantic model, and gives Pydantic its own core
schema, so a framework takes it as a route's body.

`_ModelBody` holds what a write and an update body share; `ModelInput` is the
write form and `ModelUpdate` the update form.
"""

from __future__ import annotations

import abc
import inspect
import logging
import types
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Generic,
    Literal,
    NoReturn,
    TypeVar,
    dataclass_transform,
    get_args,
    get_origin,
)

from pydantic import AliasChoices, AliasPath, ValidationError
from pydantic.fields import FieldInfo
from pydantic_core import ErrorDetails, SchemaValidator, core_schema

from .dto import Dto, Update, Write, declared_field_refusal, _field_line, _resolve_dto

if TYPE_CHECKING:
    from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler

    from .models import Model

M = TypeVar("M", bound="Model")

_MARKER = "_ferro_model_input"
"""The attribute a model refusal raised through a body carries: the refused body."""

_CLASS_BODY = frozenset(
    {
        "__module__",
        "__qualname__",
        "__doc__",
        "__annotations__",
        "__annotate__",
        "__annotate_func__",
        "__firstlineno__",
        "__static_attributes__",
        "__orig_bases__",
        "__classcell__",
        "__classdictcell__",
        "__type_params__",
    }
)
"""The names Python itself puts in a class body."""

_FORMS: dict[type, Literal["write", "update"]] = {}
"""Each base a model input is declared on, and the kind of DTO it makes."""


def _paths(model: type[Model], name: str) -> list[list[str | int]]:
    """Each path the model's validator reads field `name` from, in the order it tries them."""
    field = model.model_fields[name]
    config = model.model_config
    alias = (
        field.validation_alias if field.validation_alias is not None else field.alias
    )
    paths: list[list[str | int]] = []
    if alias is not None and config.get("validate_by_alias", True):
        choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
        for choice in choices:
            paths.append(
                list(choice.path) if isinstance(choice, AliasPath) else [choice]
            )
    if (
        alias is None
        or config.get("validate_by_name")
        or config.get("populate_by_name")
    ):
        paths.append([name])
    return paths


def _keys(paths: list[list[str | int]]) -> tuple[str, ...]:
    """The top-level keys among `paths`, in the order the validator tries them."""
    return tuple(p[0] for p in paths if len(p) == 1 and isinstance(p[0], str))


class _ModelBodyMeta(abc.ABCMeta):
    """The metaclass of a model input: it checks a declared class and answers what it is."""

    def __new__(
        mcs,
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        /,
        dto: Dto | None = None,
        **kwargs: Any,
    ) -> _ModelBodyMeta:
        declared_parent = next(
            (b for b in bases if "__ferro_dto__" in b.__dict__), None
        )
        form = next((b for b in bases if b in _FORMS), None)
        if dto is None and form is None and declared_parent is None:
            # a base of the forms, or a form itself
            return super().__new__(mcs, name, bases, namespace, **kwargs)
        # No instance attribute: a body's values are its mapping, never set apart.
        cls = super().__new__(
            mcs, name, bases, {"__slots__": (), **namespace}, **kwargs
        )
        if dto is None:
            dto = _declared_dto(cls, bases, namespace, form, declared_parent)
        paths = {field: _paths(dto.model, field) for field in dto.model.model_fields}
        _refuse_unkeyable(dto, paths)
        accepted = {column: _keys(paths[column]) for column in dto.columns}
        setattr(cls, "__ferro_dto__", dto)
        setattr(cls, "__ferro_accepted__", accepted)
        setattr(
            cls,
            "__ferro_keys__",
            SchemaValidator(_keys_schema(accepted), core_schema.CoreConfig(title=name)),
        )
        return cls

    @property
    def dto_name(cls) -> str:
        """The DTO's name: the class's own name."""
        return _record(cls).name

    @property
    def dto_kind(cls) -> Literal["write", "update"]:
        """`"write"` for a body that makes a row, `"update"` for one that changes it."""
        _record(cls)
        return _FORMS[next(b for b in cls.__mro__ if b in _FORMS)]

    @property
    def dto_model(cls) -> type[Model]:
        """The model whose columns the DTO lists."""
        return _record(cls).model

    @property
    def dto_columns(cls) -> tuple[str, ...]:
        """The field names a client may send, in the order the model declares them."""
        return _record(cls).columns


def _record(cls: type) -> Dto:
    """The checked DTO record a model input class keeps, refused on a base."""
    dto = cls.__dict__.get("__ferro_dto__")
    if dto is None:
        raise AttributeError(
            f"{cls.__name__} names no DTO: declare one on it, as "
            f"class ArticleDraft({cls.__name__}[Article])"
        )
    return dto


def _keys_schema(accepted: Mapping[str, tuple[str, ...]]) -> core_schema.CoreSchema:
    """The one key check: each key the listed fields accept, and no other."""
    return core_schema.typed_dict_schema(
        {
            key: core_schema.typed_dict_field(core_schema.any_schema(), required=False)
            for keys in accepted.values()
            for key in keys
        },
        extra_behavior="forbid",
    )


def _declared_dto(
    cls: type,
    bases: tuple[type, ...],
    namespace: dict[str, Any],
    form: type | None,
    declared_parent: type | None,
) -> Dto:
    """Check a class declared on a model input's base and return its DTO record."""
    from .models import Model

    name = cls.__name__
    if declared_parent is not None:
        form = next(b for b in declared_parent.__mro__ if b in _FORMS)
        raise TypeError(
            f"{name} subclasses {declared_parent.__name__}, a declared model input: "
            f"declare it as class {name}({form.__name__}"
            f"[{_record(declared_parent).model.__name__}]) and list each "
            "column it takes."
        )
    assert form is not None
    line = (
        f"declare it as class {name}({form.__name__}[<Model>]), with the Model "
        "whose columns it lists in place of <Model>."
    )
    alias = next(
        (b for b in namespace.get("__orig_bases__", ()) if get_origin(b) is form), None
    )
    if alias is None:
        raise TypeError(f"{name} subclasses {form.__name__} without a model: {line}")
    [model] = get_args(alias)
    if not (isinstance(model, type) and issubclass(model, Model)):
        shown = getattr(model, "__name__", repr(model))
        raise TypeError(
            f"{name} subclasses {form.__name__}[{shown}], and {shown} is not a "
            f"Model: {line}"
        )
    if len(bases) > 1:
        other = next(b for b in bases if b is not form)
        raise TypeError(
            f"{name} has a second base, {other.__name__}: declare it as class "
            f"{name}({form.__name__}[{model.__name__}]), and write a class of your "
            "own for what is not a column."
        )
    annotations = inspect.get_annotations(cls, eval_str=True)
    for key, value in namespace.items():
        if key in _CLASS_BODY or key in annotations:
            continue
        _refuse_not_a_column(
            name,
            key,
            model,
            "a method"
            if callable(value)
            or isinstance(value, (classmethod, staticmethod, property))
            else "an attribute",
        )
    for key, annotation in annotations.items():
        if annotation is ClassVar or get_origin(annotation) is ClassVar:
            _refuse_not_a_column(name, key, model, "a ClassVar")
    if not annotations:
        key = model.__ferro_pk__
        first = next((f for f in model.model_fields if f != key), key)
        raise TypeError(
            f"{name} lists no column: declare each column it takes by annotation, "
            f"written as {model.__name__} declares it, such as "
            f"`{_field_line(first, model.model_fields[first])}`."
        )
    columns = tuple(annotations)
    declaration = Update if _FORMS[form] == "update" else Write
    dto = _resolve_dto(
        name,
        model,
        declaration(lambda *row: tuple(getattr(row[0], column) for column in columns)),
        where=name,
    )
    for field, annotation in annotations.items():
        declared = (
            FieldInfo.from_annotated_attribute(annotation, namespace[field])
            if field in namespace
            else FieldInfo.from_annotation(annotation)
        )
        refusal = declared_field_refusal(
            f"{name}.{field}",
            field,
            declared,
            model.model_fields[field],
            source=model.__name__,
        )
        if refusal is not None:
            raise TypeError(refusal)
    return dto


def _refuse_not_a_column(name: str, key: str, model: type[Model], what: str) -> None:
    raise TypeError(
        f"{name}.{key} is {what}, which is not a column of {model.__name__}: a "
        "model input lists its model's columns by annotation and nothing else. "
        "To accept a value that is not a column, write a class of your own and "
        f"hand its column values to the input, as TypeAdapter({name}).validate_python(values)."
    )


def _refuse_unkeyable(dto: Dto, paths: dict[str, list[list[str | int]]]) -> None:
    """Refuse a listed field whose keys no key check can tell apart from the model's."""
    model = dto.model.__name__
    for field in dto.columns:
        fix = (
            f"drop that alias form from {model}.{field}, or leave {field} out of "
            f"{dto.name} and set it as a server value, create_instance({field}=...)."
        )
        nested = next(
            (p for p in paths[field] if len(p) > 1 or not isinstance(p[0], str)), None
        )
        if nested is not None:
            raise TypeError(
                f"{dto.name} lists {model}.{field}, which {model} reads from the "
                f"nested path {'.'.join(map(str, nested))}, and no key check can "
                f"follow a nested path: {fix}"
            )
        for key in _keys(paths[field]):
            other = next(
                (
                    o
                    for o, read in paths.items()
                    if o != field
                    and any(isinstance(p[0], str) and p[0] == key for p in read)
                ),
                None,
            )
            if other is not None:
                raise TypeError(
                    f"{dto.name} lists {model}.{field}, which {model} reads from "
                    f"the key {key!r}, as it reads {model}.{other}, so no key "
                    f"check can tell them apart: {fix}"
                )


def _refuse_without_ferro_plugin(model_input: type) -> NoReturn:
    """Refuse a body a Litestar app decodes without `FerroPlugin`, naming the fix."""
    message = (
        f"{model_input.__name__} is a Ferro model input, and this Litestar app has no "
        "FerroPlugin to decode it. Fix it: Litestar(..., plugins=[FerroPlugin()]), "
        "with FerroPlugin imported from ferro.rest.litestar."
    )
    # Litestar answers a 500 with `Internal Server Error` alone and logs it only
    # in debug mode.
    logging.getLogger("ferro.rest").error(message)
    # Not a `TypeError` or `ValueError`, which msgspec would answer as a 400.
    raise RuntimeError(message)


class _ModelBody(Mapping[str, Any], Generic[M], metaclass=_ModelBodyMeta):
    """A body a client sent, its keys checked and its values not yet validated.

    The shared base of a write body and an update body: the key check, the
    core and JSON schemas, and the methods a body offers.
    """

    # `_sent`: the keys a body made by validation was given, which a client
    # sent; `None` for a body built by keyword in code, whose values are the
    # server's.
    __slots__ = ("_values", "_sent")

    if TYPE_CHECKING:
        __ferro_dto__: ClassVar[Dto]
        __ferro_accepted__: ClassVar[dict[str, tuple[str, ...]]]
        __ferro_keys__: ClassVar[SchemaValidator]

    # Litestar reads a body type's `_decoder` before the app's type decoders
    # (litestar/_signature/model.py, `_deserializer`), and sets the decoder of
    # an app's matching type decoder there in its place, as FerroPlugin's is.
    @staticmethod
    def _decoder(model_input: type, value: Any) -> NoReturn:
        _refuse_without_ferro_plugin(model_input)

    def __init__(self, **values: Any) -> None:
        keys = type(self).__dict__.get("__ferro_keys__")
        if keys is None:
            raise TypeError(
                f"{type(self).__name__} is a base: declare a class on it, as "
                f"class ArticleDraft({type(self).__name__}[Article]), and build that"
            )
        keys.validate_python(values)
        self._values = values
        self._sent: frozenset[str] | None = None

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        def accept(raw: Any, check: Callable[[Any], Any]) -> _ModelBody[M]:
            check(raw)
            body = cls.__new__(cls)
            body._values = dict(raw)
            # A body validated again keeps what it was given; any other input
            # is what a client sent.
            body._sent = raw._sent if isinstance(raw, _ModelBody) else frozenset(raw)
            return body

        _record(cls)
        return core_schema.no_info_wrap_validator_function(
            accept,
            _keys_schema(cls.__ferro_accepted__),
            ref=f"{cls.__module__}.{cls.__qualname__}:{id(cls)}",
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> dict[str, Any]:
        fields, definitions = _model_fields(cls.dto_model)
        listed: dict[str, Any] = {}
        for column in cls.dto_columns:
            # Listed under the first key the body accepts, so no alias is left on it.
            field = {
                k: v
                for k, v in fields[column].items()
                if k not in ("validation_alias", "serialization_alias")
            }
            listed[cls.__ferro_accepted__[column][0]] = field
        body = core_schema.model_fields_schema(listed)
        used = _referenced(body, definitions)
        made = handler(core_schema.definitions_schema(body, used) if used else body)
        if cls.dto_kind == "write":
            return {
                "title": cls.dto_name,
                **made,
                "required": made.get("required", []),
                "additionalProperties": False,
            }
        # A key left out of an update leaves its column alone: nothing is
        # required, no default stands in for a missing key, and null is
        # offered only where the column stores it.
        made.pop("required", None)
        properties = made["properties"]
        columns = cls.dto_model.__ferro_columns__
        for column in cls.dto_columns:
            key = cls.__ferro_accepted__[column][0]
            entry = {k: v for k, v in properties[key].items() if k != "default"}
            properties[key] = (
                entry if columns[column].nullable else _without_null(entry)
            )
        return {"title": cls.dto_name, **made, "additionalProperties": False}

    def create_instance(self, **server_values: Any) -> M:
        """Build an unsaved row from a write body and the values only the server knows.

        The model validates the client's values and the server values together,
        once, in Python mode, as its constructor would. An update body changes
        a saved row instead, so it refuses this call and names
        [`update_instance`][ferro.ModelUpdate.update_instance].

        Args:
            **server_values: Values for fields the client may not send, by
                field name, such as `owner_id=user.id`. Each is passed to the
                model as given, like a constructor argument.

        Returns:
            An unsaved model instance equal to the constructor's for the same
                values.

        Raises:
            ValidationError: The model refused a value. It is the model's own
                error, with a note naming the framework hook that answers it.
            TypeError: The body is an update body, or a server value sets a
                field the client sent or names no field of the model.
        """
        cls = type(self)
        if cls.dto_kind == "update":
            raise TypeError(
                f"{cls.__name__} is an update DTO: apply its body to a fetched row "
                "with body.update_instance(row) and save the columns it returns; to "
                "build a new row, declare a Write DTO and call its "
                "create_instance(**server_values)."
            )
        model = cls.dto_model
        merged: dict[str, Any] = dict(self._values)
        for field, value in server_values.items():
            call = f"{cls.__name__}.create_instance({field}=...)"
            if field not in model.model_fields:
                raise TypeError(
                    f"{call} names no field of {model.__name__}: pass only "
                    f"{model.__name__}'s fields as server values."
                )
            paths = _paths(model, field)
            if any(key in self._values for key in _keys(paths)):
                raise TypeError(
                    f"{call} sets {field}, which the client sent in the body: leave "
                    f"{field} out of {cls.__name__}, or out of create_instance()."
                )
            path = next((p for p in paths if all(isinstance(s, str) for s in p)), None)
            if path is None:
                raise TypeError(
                    f"{call} sets {field}, which {model.__name__} reads only through "
                    f"a list index: give {model.__name__}.{field} an alias of keys "
                    "alone, or build the row with the model's own constructor."
                )
            _place(merged, [str(step) for step in path], value)
        return self._validated(lambda: model.model_validate(merged))

    def update_instance(self, row: M) -> frozenset[str]:
        """Apply an update body to a fetched row through [`Model.patch`][ferro.Model.patch].

        Each sent field is validated once, as an assignment, in Python mode;
        the model's cross-field rules then run once on the row it makes, and
        an unsent column is not validated. A column a model validator
        changes is applied with the sent ones. A `None` clears a nullable
        column and is refused for one the model declares non-nullable. On
        any refusal the row is left as it was. A write body builds a new row
        instead, so it refuses this call and names
        [`create_instance`][ferro.ModelInput.create_instance].

        Args:
            row: A row of the DTO's model, or of a subclass of it, such as one
                fetched with `get`.

        Returns:
            The names of the fields the client sent, an aliased key under its
                field's name, and of any column a model validator changed, fit
                to pass as `row.save(only=...)`; an empty set for an empty body.

        Raises:
            ValidationError: The model refused a value. It is the error
                [`Model.patch`][ferro.Model.patch] raises, with a note naming
                the framework hook that answers it.
            TypeError: The body is a write body, `row` is not a row of the
                DTO's model, `patch` refused a sent name, or a validator
                changed a column `patch` never writes (the primary key, a
                generated column or a frozen field).
        """
        cls = type(self)
        if cls.dto_kind == "write":
            raise TypeError(
                f"{cls.__name__} is a write DTO: build a new row with "
                "body.create_instance(**server_values); to change a row, declare an "
                "Update DTO and call its update_instance(row)."
            )
        model = cls.dto_model
        if not isinstance(row, model):
            name = model.__name__
            article = "an" if name[:1] in "AEIOU" else "a"
            raise TypeError(
                f"{cls.__name__} updates {article} {name} row, and got "
                f"{type(row).__name__}. Pass a row fetched from {name}."
            )
        return self._validated(lambda: row.patch(self.as_builtins()))

    def as_builtins(self) -> dict[str, Any]:
        """Return the client's values by field name, before the model validates them.

        Returns:
            Each sent field's value under its field's name, an aliased key
                included; where a body sends two keys of one field, the value the
                model's validator would take.
        """
        built: dict[str, Any] = {}
        for column, keys in type(self).__ferro_accepted__.items():
            sent = next((key for key in keys if key in self._values), None)
            if sent is not None:
                built[column] = self._values[sent]
        return built

    def _validated(self, validate: Callable[[], Any]) -> Any:
        """Run the model's validation; mark and note a refusal, then raise it as is."""
        cls = type(self)
        try:
            return validate()
        except ValidationError as error:
            setattr(error, _MARKER, self)
            error.add_note(
                f"{cls.__name__} refused this body. To answer it as the framework's "
                "validation response, call ferro.rest.fastapi.install(app) on "
                "FastAPI, or add FerroPlugin() from ferro.rest.litestar to your "
                "Litestar app."
            )
            raise

    # Hidden from the type checker, or every misspelt attribute would read as Any.
    if not TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any:
            # Reached only when normal lookup fails, and reads class state only,
            # so copy and pickle, which probe before `_values` is set, pass.
            cls = type(self)
            keys = cls.__dict__.get("__ferro_accepted__", {}).get(name)
            if keys is None:
                raise AttributeError(
                    f"{cls.__name__!r} object has no attribute {name!r}",
                    name=name,
                    obj=self,
                )
            sent = (
                f'body["{name}"]' if name in keys else f'body.as_builtins()["{name}"]'
            )
            validated = (
                f"apply it with body.update_instance(row) and read row.{name}"
                if cls.dto_kind == "update"
                else f"body.create_instance().{name}"
            )
            raise AttributeError(
                f"{cls.__name__}.{name} is not validated yet. Read {sent} for the "
                f"value sent, or {validated} for the validated one.",
                name=name,
                obj=self,
            )

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._values!r})"


def _place(merged: dict[Any, Any], path: list[str], value: Any) -> None:
    """Put a server value where the model's validator reads it, nested by its path."""
    *outer, last = path
    for step in outer:
        merged = merged.setdefault(step, {})
    merged[last] = value


def _without_null(entry: dict[str, Any]) -> dict[str, Any]:
    """A field's JSON schema with its `null` choice taken out."""
    choices = entry.get("anyOf")
    if not choices or {"type": "null"} not in choices:
        return entry
    rest = [choice for choice in choices if choice != {"type": "null"}]
    outer = {k: v for k, v in entry.items() if k != "anyOf"}
    return {**rest[0], **outer} if len(rest) == 1 else {"anyOf": rest, **outer}


def _model_fields(
    model: type[Model],
) -> tuple[dict[str, Any], dict[str, core_schema.CoreSchema]]:
    """The model's core schema of each field, and the definitions they may refer to."""
    from ._patch import fields_schema

    node, definitions, _ = fields_schema(
        model,
        reader="A model input's JSON schema",
        fix="declare the request body as a Pydantic class of your own and pass "
        "its fields to the model",
    )
    return node["fields"], {d["ref"]: d for d in definitions}


def _referenced(
    schema: Any, definitions: Mapping[str, core_schema.CoreSchema]
) -> list[core_schema.CoreSchema]:
    """The definitions `schema` refers to, directly or through another definition."""
    found: dict[str, core_schema.CoreSchema] = {}
    pending = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            ref = (
                node.get("schema_ref") if node.get("type") == "definition-ref" else None
            )
            if ref in definitions and ref not in found:
                found[ref] = definitions[ref]
                pending.append(definitions[ref])
            pending.extend(node.values())
        elif isinstance(node, (list, tuple)):
            pending.extend(node)
    return list(found.values())


@dataclass_transform(kw_only_default=True)
class _ModelInputMeta(_ModelBodyMeta):
    """The write form's metaclass: the editor reads a declared class's fields as its keywords."""


class ModelInput(_ModelBody[M], metaclass=_ModelInputMeta):
    """A write DTO's model input: the columns a client may send to make a row.

    Declare one with `class ArticleDraft(ModelInput[Article])`, listing each
    column by annotation as the model types it (its options are the model's
    and are not repeated), or take the one a `Write` in the model's
    `__ferro_dtos__` makes. An instance is a body a client sent: building it
    checks the keys and keeps the values as sent, and
    [`create_instance`][ferro.ModelInput.create_instance] hands them to the
    model, which validates the whole new row once.

    A body is built by keyword, `ArticleDraft(title="Hi")`, by a framework
    from a route's body parameter, `body: ArticleDraft`, or from a mapping or
    JSON bytes with `pydantic.TypeAdapter(ArticleDraft)`. Each runs the same
    key check: a key the class does not list, or one the model does not take,
    is a `pydantic.ValidationError` of type `extra_forbidden` at that key,
    raised before the model runs. A key the class lists but the body leaves
    out is the model's to refuse, in `create_instance`. The keys a client may
    send for a field are the keys the model's validator takes for it, its
    alias included.

    A body is validated in Python mode, as FastAPI validates one, so a column
    the model declares `strict=True` needs a real value from the caller: a
    strict `datetime` sent as JSON text is refused with `datetime_type`.
    Convert the value first, or drop `strict`.

    The class answers what it is through `dto_name`, `dto_kind` (`"write"`),
    `dto_model` and `dto_columns` (field names in the model's order); a body
    does not. A body reads as a `Mapping` over the keys sent. Reading a
    listed field as an attribute, `body.title`, raises `AttributeError`
    naming `body["title"]` and `body.create_instance().title`, since the value
    is not validated yet. A type checker reads the class's annotations, so it
    types `body.title` as the field and only the run time refuses it.

    To a type checker, a declared class's constructor takes its fields as
    keywords, each one required: `ArticleDraft(title=5)` is flagged, and so
    is a declared key left out, though the run time accepts a body without
    it. The keywords are field names; for a field the model takes under an
    alias only, build the body from a mapping, `ArticleDraft(**values)`. A
    class made from `__ferro_dtos__` is a run-time value, so its constructor
    is not typed.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import ModelInput


        class PostDraft(ModelInput[Post]):
            title: str
            published: bool


        body = PostDraft(title="Notes on sorting", published=True)
        assert dict(body) == {"title": "Notes on sorting", "published": True}
        post = body.create_instance(author_id=1)
        await post.save()
        assert (await Post.get(post.id)).title == "Notes on sorting"
        ```
    """

    __slots__ = ()


_FORMS[ModelInput] = "write"


class ModelUpdate(_ModelBody[M]):
    """An update DTO's model input: the columns a client may change on a saved row.

    Declare one with `class ArticleEdit(ModelUpdate[Article])`, listing each
    column by annotation as the model types it, or take the one an `Update`
    in the model's `__ferro_dtos__` makes. It is the sibling of
    [`ModelInput`][ferro.ModelInput], not a subclass of it: a body is built
    and key-checked the same way, by keyword, by a framework from a route's
    body parameter or with `pydantic.TypeAdapter`, and
    [`update_instance`][ferro.ModelUpdate.update_instance] applies it to a
    fetched row through [`Model.patch`][ferro.Model.patch] and returns the
    names sent. An update never lists the primary key, a frozen column or a
    generated column.

    A key the body leaves out leaves its column unchanged, so the class's
    JSON schema requires nothing, gives no property a default, and admits
    `null` only for a column that stores it. Reading a listed field as an
    attribute, `body.title`, raises `AttributeError` naming `body["title"]`
    and `update_instance`. `dto_kind` is `"update"`.

    To a type checker, the constructor takes any keywords, `(**values: Any)`,
    since a partial body is the usual one: `ArticleEdit()` and
    `ArticleEdit(summary=None)` pass, as the key check accepts them, and a
    value of the wrong type is not flagged; the model refuses it in
    `update_instance`.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import ModelUpdate


        class PostRetitle(ModelUpdate[Post]):
            title: str


        post = await Post.get(1)
        await post.save(only=PostRetitle(title="New").update_instance(post))
        assert (await Post.get(1)).title == "New"
        ```
    """

    __slots__ = ()


_FORMS[ModelUpdate] = "update"


def input_from_dto(dto: Dto) -> type[_ModelBody[Any]]:
    """Make the model input class of a resolved write or update DTO.

    It is the class a declared statement writing the model's own annotation
    for each listed column would make, named as the DTO.

    Args:
        dto: The checked record of a write or update DTO.

    Returns:
        A `ModelInput[dto.model]` subclass for a write DTO, or a
            `ModelUpdate[dto.model]` subclass for an update DTO, named
            `dto.name`.

    Raises:
        TypeError: The DTO is a read DTO, or lists a field whose alias no key
            check can follow.
    """
    form = next((f for f, kind in _FORMS.items() if kind == dto.kind), None)
    if form is None:
        raise TypeError(f"{dto.name} is a {dto.kind} DTO, which has no model input")
    namespace = {
        "__module__": dto.model.__module__,
        "__qualname__": dto.name,
        "__annotations__": {
            column: dto.model.model_fields[column].rebuild_annotation()
            for column in dto.columns
        },
    }
    return types.new_class(
        dto.name,
        (form[dto.model],),  # ty: ignore[not-subscriptable]
        {"dto": dto},
        lambda body: body.update(namespace),
    )


def refused_by_model_input(error: BaseException) -> _ModelBody[Any] | None:
    """Return the body the model refused, if `error` is that refusal.

    Args:
        error: Any exception.

    Returns:
        The model input instance whose `create_instance` or `update_instance`
            raised the `ValidationError`, holding the keys and values as the
            client sent them; `None` for any other exception, the model's own
            constructor's and `patch`'s included.
    """
    marked = getattr(error, _MARKER, None)
    return marked if isinstance(marked, _ModelBody) else None


def sent_key(
    model_input: type[_ModelBody[Any]], sent: Mapping[str, Any], name: str | int
) -> str | None:
    """Return the key the client sent for the field a refusal names, if it sent one.

    `update_instance` names a field by its name; `create_instance` names it
    by the key the model read, its alias where it has one.

    Args:
        model_input: The class of the body `refused_by_model_input` returned
            for the refusal.
        sent: The body the client sent.
        name: The first place in one of the refusal's errors.

    Returns:
        The key in `sent` the DTO took that field's value from; `None` when
            the client sent none, so the value the model refused, if any,
            came from the server.
    """
    accepted = model_input.__ferro_accepted__
    if model_input.dto_kind == "write" and name in sent:
        if any(name in keys for keys in accepted.values()):
            return str(name)
    keys = accepted.get(name, ()) if isinstance(name, str) else ()
    return next((key for key in keys if key in sent), None)


def as_sent(error: ErrorDetails, body: _ModelBody[Any]) -> ErrorDetails | None:
    """Place one of the model's errors at the key the client sent, if it is the client's.

    Only a body made by validation (a framework decoding a request, or
    `pydantic.TypeAdapter` in a route) holds keys a client sent. A body built
    by keyword in code holds the server's values, so every error on it is the
    server's. On a validated body, the model validated the sent values merged
    with the server values, so an error at a field the client did not send is
    about a server value; a field the DTO lists that the client left out is
    the client's missing field.

    Args:
        error: One error of the refusal `refused_by_model_input` recognised.
        body: The refused body it returned.

    Returns:
        The error with its first place replaced by the key the client sent;
            the error unchanged when it has no place or is a listed field the
            client left out; `None` when it is about a server value.
    """
    if body._sent is None:
        return None
    loc = error["loc"]
    if not loc:
        return error
    sent = {key: body[key] for key in body._sent}
    key = sent_key(type(body), sent, loc[0])
    if key is not None:
        return ErrorDetails(**{**error, "loc": (key, *loc[1:])})
    listed = any(loc[0] in keys for keys in type(body).__ferro_accepted__.values())
    return error if error["type"] == "missing" and len(loc) == 1 and listed else None


def server_values_refusal(
    body: _ModelBody[Any], servers: Iterable[ErrorDetails], client_status: int
) -> str:
    """Word the server error a refusal of server values is answered with.

    Args:
        body: The refused body.
        servers: The refusal's errors `as_sent` found to be about server
            values.
        client_status: The status the framework answers a client's refusal
            with, which this one is not.

    Returns:
        The message naming the model, the first place of each server error
            and the fix.
    """
    keys = ", ".join(dict.fromkeys(str(e["loc"][0]) for e in servers))
    cls = type(body)
    return (
        f"{cls.dto_model.__name__} refused values the client did not send, at "
        f"{keys}, so they came from the server. Ferro answers this as a server "
        f"error rather than show them to the client in a {client_status}. Fix the "
        f"server values passed to {cls.__name__}.create_instance()."
    )


def _value_sent(sent: Mapping[str, Any], error: ErrorDetails) -> Any:
    """The client's own value at an error's place; a missing field's is the mapping lacking it.

    Read from what was sent and never from the model's error, whose input may
    hold a server value.
    """
    node: Any = sent
    loc = error["loc"]
    for step in loc[:-1] if error["type"] == "missing" else loc:
        if isinstance(node, Mapping):
            # A step that is not a key is a union's tag: its value is this mapping.
            node = node.get(step, node)
        elif isinstance(node, list) and isinstance(step, int) and step < len(node):
            node = node[step]
        else:
            break
    return node


@dataclass(frozen=True)
class ClientRefusal:
    """A model's refusal of values the client sent, for the framework's validation answer."""

    body: _ModelBody[Any]
    """The refused body, holding the keys and values the client sent."""
    errors: tuple[ErrorDetails, ...]
    """Each error at the key the client sent, its input the client's value there."""


@dataclass(frozen=True)
class ServerRefusal:
    """A model's refusal of a value the client did not send, for a server error."""

    body: _ModelBody[Any]
    """The refused body."""
    message: str
    """The server error's message, naming the model, the places and the fix."""


def classify_refusal(
    error: BaseException, client_status: int
) -> ClientRefusal | ServerRefusal | None:
    """Decide whose error a model's refusal of a body is: the client's or the server's.

    One error about a value the client did not send makes the whole refusal
    the server's, so none of it is shown to the client.

    Args:
        error: Any exception.
        client_status: The status the framework answers a client's refusal
            with, which the server's message names.

    Returns:
        A `ClientRefusal` when every error is about a value the client sent;
            a `ServerRefusal` when any is not; `None` when `error` is no
            model refusal of a body.
    """
    body = refused_by_model_input(error)
    if body is None or not isinstance(error, ValidationError):
        return None
    errors = error.errors(include_url=False)
    placed = [as_sent(e, body) for e in errors]
    servers = [e for e, at in zip(errors, placed) if at is None]
    if servers:
        return ServerRefusal(body, server_values_refusal(body, servers, client_status))
    sent = {key: body[key] for key in body._sent or ()}
    return ClientRefusal(
        body,
        tuple(
            ErrorDetails(**{**at, "input": _value_sent(sent, at)})
            for at in placed
            if at is not None
        ),
    )
