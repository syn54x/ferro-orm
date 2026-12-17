"""Column specs: each column fact derived exactly once.

One frozen ``ColumnSpec`` per column, built from the field declaration at
class-body time (provisional) and replaced during relationship resolution
(resolved). The SchemaIR compiler renders specs; runtime consumers read
``cls.__ferro_columns__`` at use time.
"""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache, reduce
from operator import or_
from typing import (
    Annotated,
    Any,
    ForwardRef,
    Literal,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from pydantic import (
    BaseModel,
    EncodedBytes,
    EncodedStr,
    Json,
    PydanticUserError,
    SecretBytes,
    SecretStr,
    TypeAdapter,
)
from pydantic_core import PydanticUndefined

from ._stored_json import stored_json
from ._annotation_utils import (
    annotation_allows_none,
    annotation_is_decimal,
    enum_subclass_from_annotation,
    validate_db_type_declaration,
    _is_json_family,
    _scalar_part_of_annotation,
    _strip_optional_and_annotated,
    _strip_optional_union,
)
from .base import FerroField, ForwardRelation
from .fields import annotation_text

__all__ = [
    "ColumnSpec",
    "ForeignKeyRef",
    "RelationSpec",
    "RetiredField",
    "ReverseSpec",
    "build_column_specs",
    "build_relation_specs",
    "build_reverse_specs",
    "fk_column_spec",
    "primary_key_field_name",
    "retired_clause",
    "retired_column_specs",
]

# The options of a field that declares none; shared, never mutated.
_NO_FIELD_OPTIONS = FerroField()


def primary_key_field_name(model_name: str, specs: dict[str, ColumnSpec]) -> str | None:
    """Derive the model's single PK field name from its column specs.

    The one derivation site for "which column is the primary key" — cached on
    the class as ``__ferro_pk__`` at the compile choke point, so every
    consumer (save, descriptors, foreign-key column typing, traversal) reads the cached
    fact instead of re-looping specs. At most one ``primary_key=True`` column
    is legal; zero is a valid declaration (``None``) and the operations that
    need a PK raise their own errors.

    Args:
        model_name: The model's name, for the error message.
        specs: The model's column specs, keyed by column name.

    Returns:
        The primary key's field name, or `None` when no column is one.

    Raises:
        TypeError: More than one column declares `primary_key=True`. It is
            raised at class definition, naming the model and the fields,
            rather than settling the ambiguity by declaration order;
            `TypeError` is the declaration error the metaclass surfaces
            unwrapped.
    """
    pks = [name for name, spec in specs.items() if spec.primary_key]
    if len(pks) > 1:
        raise TypeError(
            f"Model {model_name!r} declares multiple primary-key columns: "
            f"{sorted(pks)!r}. At most one primary_key=True column is supported."
        )
    return pks[0] if pks else None


@dataclass(frozen=True, slots=True)
class ForeignKeyRef:
    """The target of a column's foreign key."""

    to_table: str
    """The referenced table's name."""
    on_delete: str | None
    """The `ON DELETE` action, such as `"CASCADE"`, or `None` for the database's default."""


@dataclass(frozen=True, slots=True)
class RelationSpec:
    """One declared forward relation's traversal facts.

    Built alongside `ColumnSpec` at the same compile choke point
    (`compile_model_schema_ir`) and exposed as
    `cls.__ferro_relation_specs__`, complete from class definition.
    Relation-traversal query planning resolves an attribute access like
    `post.author` to its target model and foreign-key column through this
    lookup, hop by hop.
    """

    field_name: str
    """The relation field's name on the declaring model."""
    fk_column: str
    """The foreign-key column holding the target's primary key, the one
    `Forward` names."""
    nullable: bool
    """Whether the foreign-key column is nullable."""
    relation: ForwardRelation
    """The declaration `target` reads, which holds the target's name until
    relation resolution binds its class."""

    @property
    def target(self) -> type:
        """The model the relation points at.

        A target declared by name is bound when the modelset resolves, which
        the first read does when it has not run yet.

        Raises:
            RuntimeError: No model takes the declared name, or another
                relation in the modelset names a model that is not defined.
            TypeError: A declaration in the modelset is refused once its
                relations are known, this one or another model's.
        """
        target = self.relation.to
        if not isinstance(target, type):
            from . import ensure_resolved_modelset

            ensure_resolved_modelset()
            target = self.relation.to
        return target


@dataclass(frozen=True, slots=True)
class ReverseSpec:
    """One reverse (`Reverse` or many-to-many) relation's existence-test facts.

    Built beside `RelationSpec` at the same compile choke point and exposed
    as `cls.__ferro_reverse_specs__`. A reverse or many-to-many relation
    supports one predicate form, the existence test
    `author.posts.exists()`, so the spec carries only what a correlated
    `EXISTS` needs: the related model and the correlation columns (the
    child-side foreign key for a reverse relation, the join-table triple for
    a many-to-many one). Reverse relations are tested, never traversed;
    traversal facts stay on `RelationSpec`.
    """

    field_name: str
    """The relation field's name on this model."""
    target: type
    """The related model, which the inner lambda's parameter resolves against.

    It is the child that declares the foreign key for a reverse relation,
    or the far side of a many-to-many one.
    """
    child_fk_column: str | None
    """The child table's foreign-key column the `EXISTS` correlates on; `None` for many-to-many."""
    is_one_to_one: bool = False
    """Whether the child's foreign-key column is `unique=True`, a one-to-one `Reverse`.

    The rendering is the same correlated `EXISTS` at every cardinality; this
    is a compile-side fact, not a render switch.
    """
    is_m2m: bool = False
    """Whether the test correlates through a join table (two hops) instead of a child's foreign key."""
    join_table: str | None = None
    """Many-to-many only: the join table's name."""
    source_col: str | None = None
    """Many-to-many only: the join table's column referencing this side."""
    target_col: str | None = None
    """Many-to-many only: the join table's column referencing the target side."""


@dataclass(frozen=True, slots=True)
class ColumnSpec:
    """Every fact about one column, derived once from the field declaration."""

    name: str
    """The column's name."""
    logical_type: str
    """The JSON-schema type the column's storage is derived from, such as `"integer"`."""
    nullable: bool
    """Whether the column accepts `NULL`."""
    primary_key: bool
    """Whether the column is the table's primary key."""
    autoincrement: bool
    """Whether the database generates the column's values."""
    unique: bool
    """Whether the column has a single-column unique constraint."""
    index: bool
    """Whether the column has a single-column index."""
    default: Any
    """The JSON-schema default, or `None` when the field has none."""
    format: str | None
    """The JSON-schema format, such as `"uuid"` or `"date-time"`, or `None`."""
    python_type: Any
    """The field's Python type, with `Annotated` stripped.

    Producers differ: `build_column_specs` stores the stripped annotation,
    which may still be a union (`int | None` for an optional primary key);
    `fk_column_spec` stores the bare scalar. A consumer that
    needs the scalar unwraps it (`_scalar_part_of_annotation`, or union
    handling).
    """
    enum_values: tuple[Any, ...] | None = None
    """An enum column's values, or `None`."""
    enum_type_name: str | None = None
    """An enum column's Postgres type name, or `None`."""
    enum_class: type[Enum] | None = None
    """An enum column's `Enum` class, or `None`."""
    secret_class: type[SecretStr] | type[SecretBytes] | None = None
    """The `SecretStr` or `SecretBytes` class of a secret column, or `None`: the column stores the raw value and hydrates it wrapped in this class again."""
    json_adapter: TypeAdapter[Any] | None = field(
        default=None, compare=False, repr=False
    )
    """The Pydantic type adapter a JSON column's decoded value is validated through on hydration, or `None` when the annotation is native to JSON (or the column is not JSON)."""
    encoded_adapter: TypeAdapter[Any] | None = field(
        default=None, compare=False, repr=False
    )
    """The Pydantic type adapter that decodes the stored text of a field declared with `EncodedBytes` or `EncodedStr` (`Base64Bytes`, `Base64Str`), or `None` for any other column."""
    db_type: str | None = None
    """The column's SQL type token, or `None` for the derived type."""
    db_type_explicit: bool = False
    """Whether `db_type` was declared rather than derived."""
    db_check: bool = False
    """Whether the column has a `CHECK` constraint on an enum's values."""
    foreign_key: ForeignKeyRef | None = None
    """The column's foreign key, or `None`."""
    retired: bool = False
    """Whether the column is retired.

    A retired column stays in the schema snapshot, nullable, and is never in
    `__ferro_columns__`, the mapped columns the model reads and writes.
    """


_JSON_NATIVE = (str, int, float, bool, dict, list, type(None), Any, object)


def _json_needs_validation(hint: Any) -> bool:
    """Whether the JSON decoder cannot produce ``hint`` from a stored document.

    Native: ``str``, ``int``, ``float``, ``bool``, ``None``, ``Any``, ``dict``
    (string keys only, since JSON object keys are strings), ``list``,
    ``Literal`` and unions and ``Annotated`` of these. Anything else (a model,
    ``set``, ``tuple``, ``datetime``, ``UUID``, an enum, ...) is validated.
    """
    origin = get_origin(hint)
    if origin is Annotated:
        return _json_needs_validation(get_args(hint)[0])
    if origin is Union or origin is types.UnionType:
        return any(_json_needs_validation(a) for a in get_args(hint))
    if origin is Literal:
        # An enum member in a Literal comes back as its value, not the member.
        return any(isinstance(a, Enum) for a in get_args(hint))
    if origin is list:
        return any(_json_needs_validation(a) for a in get_args(hint))
    if origin is dict:
        key, value = get_args(hint) or (str, Any)  # a bare ``Dict`` has no args
        return key not in (str, Any) or _json_needs_validation(value)
    return hint not in _JSON_NATIVE


def _derive_autoincrement(
    explicit: bool | None, primary_key: bool, integer_typed: bool
) -> bool:
    """Single derivation rule for autoincrement (ADR-0002).

    Explicit declaration wins; otherwise a primary key auto-increments iff it
    is integer-typed. Supersedes the raw-path ``pk``-only fallback from #153.
    """
    if explicit is not None:
        return explicit
    return primary_key and integer_typed


def _derive_nullable(
    *,
    explicit: bool | None,
    primary_key: bool,
    allows_none: bool,
) -> bool:
    """Single derivation site for nullability (PK clamp included, FF-B B5).

    Precedence: PK clamp (NOT NULL) > explicit > annotation.
    """
    if primary_key:
        return False
    if explicit is not None:
        return explicit
    return allows_none


def _target_table_name(target: Any) -> str:
    from .registry import REGISTRY

    if isinstance(target, ForwardRef):
        target = target.__forward_arg__
    if isinstance(target, str):
        try:
            model = REGISTRY.resolve_reference(target, default=None)
        except RuntimeError:
            # Ambiguous short ref during first-pass schema build: defer the
            # loud, candidate-listing error to resolve_relationships (the
            # authoritative resolution point), same as a not-yet-defined
            # forward ref. Falling back here keeps the single-resolution-site
            # invariant instead of raising twice from two different phases.
            model = None
        if model is not None:
            return model.__ferro_table__
        # Provisional first-pass fallback for a not-yet-defined forward ref:
        # resolve_relationships' second pass (loud since FF-E E4) re-registers
        # with the target's real table before any DDL consumer runs.
        return target.lower()
    table = getattr(target, "__ferro_table__", None)
    if isinstance(table, str):
        return table
    if hasattr(target, "__name__"):
        return target.__name__.lower()
    return str(target).lower()


def _resolve_ref(schema: dict[str, Any], col_info: dict[str, Any]) -> dict[str, Any]:
    """Inline a local ``#/$defs/...`` reference into a property schema."""
    ref_path = col_info.get("$ref")
    if not isinstance(ref_path, str):
        return col_info
    if not ref_path.startswith("#/$defs/"):
        return col_info
    def_name = ref_path.split("/")[-1]
    resolved = schema.get("$defs", {}).get(def_name)
    if not isinstance(resolved, dict):
        return col_info
    return {
        **resolved,
        **{k: v for k, v in col_info.items() if k != "$ref"},
    }


def _resolve_nested_refs(
    schema: dict[str, Any], col_info: dict[str, Any], depth: int = 2
) -> dict[str, Any]:
    """Resolve local refs among the members of an ``anyOf`` or ``oneOf``.

    Pydantic writes a plain union as ``anyOf`` and a discriminated one as
    ``oneOf``, and nests the second in the first when the union is nullable,
    so the members are read ``depth`` levels down.
    """
    resolved = col_info
    for key in ("anyOf", "oneOf"):
        members = col_info.get(key)
        if not isinstance(members, list):
            continue
        resolved = {
            **resolved,
            key: [
                _resolve_union_member(schema, member, depth)
                if isinstance(member, dict)
                else member
                for member in members
            ],
        }
    return resolved


def _resolve_union_member(
    schema: dict[str, Any], member: dict[str, Any], depth: int
) -> dict[str, Any]:
    member = _resolve_ref(schema, member)
    return _resolve_nested_refs(schema, member, depth - 1) if depth > 1 else member


def _union_members(col_info: dict[str, Any]) -> list[dict[str, Any]]:
    """The members of a schema's ``anyOf`` or ``oneOf``, a nested union's inlined."""
    members: list[dict[str, Any]] = []
    for key in ("anyOf", "oneOf"):
        for member in col_info.get(key) or ():
            if not isinstance(member, dict):
                continue
            nested = _union_members(member) if member.get("type") is None else []
            members.extend(nested or [member])
    return members


def secret_class_from_annotation(
    hint: Any,
) -> type[SecretStr] | type[SecretBytes] | None:
    """Return the secret type ``hint`` declares, or ``None``.

    ``Annotated`` and ``| None`` are stripped first, so
    ``Annotated[SecretBytes | None, ...]`` gives ``SecretBytes``.
    """
    hint = _strip_optional_and_annotated(hint)
    if isinstance(hint, type) and issubclass(hint, (SecretStr, SecretBytes)):
        return hint
    return None


def _build_stored_type(annotation: Any) -> dict[str, Any]:
    schema = TypeAdapter(annotation).json_schema()
    prop = _resolve_nested_refs(schema, _resolve_ref(schema, schema))
    if annotation_is_decimal(annotation):
        fmt = "decimal"
    elif secret_class_from_annotation(annotation) is SecretBytes:
        # Pydantic schemas both secrets as ``format: password``; the
        # column stores what the secret wraps, and SecretBytes wraps bytes.
        fmt = "binary"
    else:
        return prop
    return {**prop, "format": fmt}


# Annotations that compare equal (``Lo | Hi`` and ``Hi | Lo``) share an entry:
# the schema is read for the column's type only, never to validate a value.
_cached_stored_type = lru_cache(maxsize=1024)(_build_stored_type)


_ENCODERS = (EncodedBytes, EncodedStr)


def _says_what_a_field_accepts(metadata: Any) -> bool:
    return (
        hasattr(metadata, "json_schema_input_type")  # a validator
        or metadata is Json
        or isinstance(metadata, (Json, FerroField))
    )


def _stored_form(annotation: Any, metadata: tuple[Any, ...] = ()) -> Any:
    """Return ``annotation`` without the metadata that says what a field accepts.

    A validator and ``Json`` describe the input; ``FerroField`` holds database
    options. What is left under ``Annotated`` (a constraint, a UUID version, a
    declared schema) describes the stored value, in a union's members too.
    ``metadata`` is what Pydantic moved off the annotation into the field.
    """
    base, inner = annotation, ()
    if get_origin(annotation) is Annotated:
        base, *inner = get_args(annotation)
    members = base
    if get_origin(base) in (Union, types.UnionType):
        written = get_args(base)
        parts = tuple(_stored_form(arg) for arg in written)
        if any(part is not arg for part, arg in zip(parts, written)):
            # ``|`` and never ``Union[...]``, which Python 3.13 caches on
            # members that compare equal: ``list[Lo | Hi] == list[Hi | Lo]``,
            # and a fetch validates in the order written.
            members = reduce(or_, parts)
    kept = tuple(m for m in (*inner, *metadata) if not _says_what_a_field_accepts(m))
    if not metadata and members is base and len(kept) == len(inner):
        return annotation  # as written: nothing to drop
    return Annotated[(members, *kept)] if kept else members


def _encoded_adapter(annotation: Any, metadata: Any) -> TypeAdapter[Any] | None:
    """Return the adapter that decodes an encoded field's stored text, or ``None``.

    A field declared with ``EncodedBytes`` or ``EncodedStr`` (``Base64Bytes``,
    ``Base64Str``, a custom encoder) dumps its encoded text and holds the
    decoded value. The column stores the dump, so a fetch decodes it. The
    adapter carries the encoder and none of the field's other metadata: a
    fetch reads a stored value, which no validator or constraint runs on.
    """
    encoders = tuple(m for m in metadata if isinstance(m, _ENCODERS))
    form = _stored_form(annotation)
    if not encoders and not any(
        isinstance(m, _ENCODERS)
        for member in _stored_members(form)
        if get_origin(member) is Annotated
        for m in get_args(member)[1:]
    ):
        return None
    return TypeAdapter(Annotated[(form, *encoders)] if encoders else form)


def _encoded_default(
    owner: str, adapter: TypeAdapter[Any], field_info: Any, validates: bool
) -> Any:
    """Return an encoded column's schema default: the text a new row stores.

    The model's schema prints the default as declared, and the column stores
    the encoder's text of the value a new instance holds: the declared default
    as it is, or validated first (decoded) when ``validate_default`` is on.

    Raises:
        TypeError: The default is not a value the field can hold.
    """
    default = field_info.default
    if default is PydanticUndefined or default is None:
        return None
    try:
        held = adapter.validate_python(default) if validates else default
        return adapter.dump_python(held, mode="json")
    except Exception:
        raise TypeError(
            f"{owner}: the default {default!r} is not a value the field holds, "
            "so it has no encoded text to store. Declare the decoded value "
            '(b"hi" for a Base64Bytes field, "hi" for a Base64Str one), or '
            "declare the encoded text and pass validate_default=True."
        ) from None


def _stored_type(annotation: Any) -> dict[str, Any]:
    """Return the JSON schema of the type a field stores.

    ``annotation`` is the field's stored form, which holds no validator or
    ``Json`` marker. So the schema, its local refs inlined, says what the
    column holds, where the model's schema says what the field accepts
    (validation side) or prints (serialization side). Its ``format`` is
    Ferro's own where
    the schema's is not the storage (``Decimal``, ``SecretBytes``). It is shared by every field with the same
    annotation and must not be mutated.
    """
    try:
        hash(annotation)
    except TypeError:  # unhashable ``Annotated`` metadata
        return _build_stored_type(annotation)
    return _cached_stored_type(annotation)


def _union_args(annotation: Any) -> tuple[Any, ...]:
    """The members of a union as written, ``None`` included; empty for any other type."""
    hint = annotation
    while True:
        alias_value = getattr(hint, "__value__", None)
        if alias_value is not None:
            hint = alias_value
        elif get_origin(hint) is Annotated:
            hint = get_args(hint)[0]
        else:
            break
    return get_args(hint) if get_origin(hint) in (Union, types.UnionType) else ()


def _stored_members(annotation: Any) -> list[Any]:
    """The members of ``annotation`` a column stores: a union's, without ``None``."""
    args = _union_args(annotation)
    if not args:
        return [annotation]
    return [
        member
        for arg in args
        if arg is not type(None)
        for member in _stored_members(arg)
    ]


def _member_name(member: Any, scope: dict[str, Any]) -> str:
    """``member`` as the model's module writes it.

    An alias such as `UUID4` is an `Annotated` with no name of its own, so it
    is named by the global of ``scope`` bound to it, or else by the type it
    stores.
    """
    if member is type(None):
        return "None"
    if get_origin(member) is Annotated:
        bound = (
            name
            for name, value in scope.items()
            if get_origin(value) is Annotated and value == member
        )
        return next(bound, None) or annotation_text(member)
    return getattr(member, "__name__", None) or repr(member)


def _stored_logical_type(owner: str, annotation: Any, scope: dict[str, Any]) -> str:
    """Return the logical type of the column that stores ``annotation``.

    A union's members are each typed as a column of their own. One stored as
    JSON makes the whole column JSON, whichever member comes first; members
    stored alike share that type. ``scope`` is the globals of the model's
    module, which a refusal reads to name each member as written.

    Raises:
        TypeError: Two members are stored as different column types.
        PydanticUserError: Pydantic has no schema for a member.
    """
    members = _stored_members(annotation)
    kinds = [_logical_type(_stored_type(member)) for member in members]
    if "json" in kinds:
        return "json"
    other = next((i for i, kind in enumerate(kinds) if kind != kinds[0]), None)
    if other is not None:
        written = " | ".join(
            _member_name(member, scope) for member in _union_args(annotation)
        )
        raise TypeError(
            f"{owner} is declared {written}, and {_member_name(members[0], scope)} "
            f"and {_member_name(members[other], scope)} are stored as different "
            "column types. Declare the column as one of them, or as a type "
            "stored as JSON (a Pydantic model, a list or a dict)."
        )
    return kinds[0]


_UUID_FORMATS = frozenset({"uuid", *(f"uuid{version}" for version in range(1, 9))})


def _logical_type(col_info: dict[str, Any]) -> str:
    """Map schema type metadata to SchemaIR ``logical_type``."""
    field_type, field_format = _effective_type_and_format(col_info)
    if field_type == "integer":
        return "integer"
    if field_type == "number":
        return "decimal" if field_format == "decimal" else "number"
    if field_type == "boolean":
        return "boolean"
    if field_type == "string":
        if field_format == "date-time":
            return "datetime"
        if field_format == "date":
            return "date"
        if field_format == "time":
            return "time"
        # A version alias (`UUID4` is `uuid4`) stores a UUID; the version is
        # only what the field accepts.
        if field_format in _UUID_FORMATS:
            return "uuid"
        if field_format == "binary":
            return "binary"
        return "string"
    if field_type in {"object", "array"}:
        return "json"
    return "unknown"


def _column_default(prop: dict[str, Any], field_info: Any, annotation: Any) -> Any:
    """JSON-schema default, or a one-shot json-family factory snapshot (#373).

    Pydantic omits ``default_factory`` from JSON Schema. On json-family fields
    (``dict`` / ``list`` / nested model) we call the factory once, JSON-dump,
    and store the result. Scalar factories are never invoked. A factory that
    raises, needs arguments, or dumps a non-container leaves the spec unset.
    """
    if "default" in prop:
        return prop["default"]
    if field_info is None or annotation is None:
        return None
    if not _is_json_family(_strip_optional_and_annotated(annotation)):
        return None
    factory = getattr(field_info, "default_factory", None)
    if factory is None or factory is PydanticUndefined or not callable(factory):
        return None
    try:
        value = factory()
    except Exception:
        return None
    if not isinstance(value, (dict, list, BaseModel)):
        return None
    try:
        return stored_json(value)
    except Exception:
        return None


def _effective_type_and_format(col_info: dict[str, Any]) -> tuple[Any, Any]:
    """Resolve concrete type/format from direct fields or a union's members."""
    field_type = col_info.get("type")
    field_format = col_info.get("format")
    if field_type is not None:
        return field_type, field_format
    for candidate in _union_members(col_info):
        candidate_type = candidate.get("type")
        if candidate_type is None or candidate_type == "null":
            continue
        # A top-level format on a union is Ferro's own override (decimal,
        # SecretBytes → binary), so it outranks the member's.
        return candidate_type, field_format or candidate.get("format")
    return field_type, field_format


def _enum_values(col_info: dict[str, Any]) -> list[Any] | None:
    direct = col_info.get("enum")
    if isinstance(direct, list):
        return direct
    any_of = col_info.get("anyOf")
    if isinstance(any_of, list):
        for candidate in any_of:
            if not isinstance(candidate, dict):
                continue
            enum_values = candidate.get("enum")
            if isinstance(enum_values, list):
                return enum_values
    return None


# Each field option a `json_schema_extra` key once declared, and the `Field()`
# argument that declares it now.
_SCHEMA_EXTRA_OPTIONS = {
    "primary_key": "primary_key",
    "unique": "unique",
    "index": "index",
    "autoincrement": "autoincrement",
    "db_type": "db_type",
    "db_check": "db_check",
    "ferro_nullable": "nullable",
}

# The key the old `Field()` wrote its options under: a dict keyed by the
# `Field()` arguments themselves.
_OLD_FIELD_OPTIONS_KEY = "ferro_field"


def _refuse_options_in_schema_extra(
    model: str, field_name: str, extra: dict[str, Any]
) -> None:
    """Refuse a field option given through ``json_schema_extra``.

    ``extra`` is the dict as written, or for a callable the field's schema
    property it wrote into, so both are refused alike. The options live in
    the field's metadata, so a key there would be printed into the JSON
    schema and read by nothing.
    """
    for key, value in extra.items():
        if key == _OLD_FIELD_OPTIONS_KEY:
            arguments = (
                ", ".join(f"{option}={given!r}" for option, given in value.items())
                if isinstance(value, dict) and value
                else "its options"
            )
        elif key in _SCHEMA_EXTRA_OPTIONS:
            arguments = f"{_SCHEMA_EXTRA_OPTIONS[key]}={value!r}"
        else:
            continue
        raise TypeError(
            f"{model}.{field_name} declares {key!r} in json_schema_extra, "
            f"which Ferro does not read. Pass {arguments} to Field() "
            "instead of json_schema_extra"
        )


def foreign_key_ref(options: FerroField) -> ForeignKeyRef | None:
    """Return the foreign key a column's options declare, or `None`.

    The one place a foreign-key column's target table is read: a target
    written by name reads the table of the model the name resolves to now,
    so a column compiled again once relations resolve points at it.

    Args:
        options: The column's declared options.

    Returns:
        The foreign key, or `None` when the column declares none.
    """
    if options.foreign_key is None:
        return None
    return ForeignKeyRef(
        to_table=_target_table_name(options.foreign_key),
        on_delete=options.on_delete,
    )


def build_column_specs(model_cls: type[Any]) -> dict[str, ColumnSpec]:
    """Build one `ColumnSpec` per schema property, in model-field order.

    A column's type (its logical type and format) is read from the field's
    own annotation, the type the field stores. A validator's
    `json_schema_input_type`, a serializer and `Json[...]` never change it.

    Which fields are columns, and each one's default and enum values, are
    read from Pydantic's `model_json_schema()`, by field name. It is read
    exactly once, here and nowhere else in Ferro. Callers store the result
    on `cls.__ferro_columns__` and must replace it, never mutate it.

    Args:
        model_cls: The model class.

    Returns:
        The column specs, keyed by column name.

    Raises:
        TypeError: A field's ``json_schema_extra`` names a field option,
            which `Field()` declares instead.
        TypeError: A union field's members are stored as different column
            types, and none of them as JSON.
        TypeError: An encoded field's default is not a value the field holds.
    """
    # By field name: an alias names the input and the `by_alias` dump, never
    # the column.
    schema = model_cls.model_json_schema(by_alias=False)
    # A model that refers to itself is a reference to its own definition.
    schema = _resolve_ref(schema, schema)
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    required_raw = schema.get("required", [])
    required = set(required_raw) if isinstance(required_raw, list) else set()
    model_fields = getattr(model_cls, "model_fields", {})
    declared_fields = getattr(model_cls, "__ferro_fields__", {}) or {}
    try:
        resolved_annotations = get_type_hints(model_cls, include_extras=True)
    except Exception:
        resolved_annotations = {}

    specs: dict[str, ColumnSpec] = {}
    for field_name, raw_prop in properties.items():
        if not isinstance(raw_prop, dict):
            continue
        prop = _resolve_nested_refs(schema, _resolve_ref(schema, raw_prop))

        field_info = model_fields.get(field_name)
        extra = field_info.json_schema_extra if field_info is not None else None
        if extra is not None:
            # A dict as written; a callable by what it wrote into the schema.
            _refuse_options_in_schema_extra(
                model_cls.__name__,
                field_name,
                extra if isinstance(extra, dict) else raw_prop,
            )
        ann = resolved_annotations.get(
            field_name, field_info.annotation if field_info is not None else None
        )
        if isinstance(ann, str):
            ann = field_info.annotation if field_info is not None else None
        python_type = _scalar_part_of_annotation(ann) if ann is not None else None

        # The type facts come from the annotation, the type the field stores;
        # ``prop`` says what the field accepts.
        stored_annotation = (
            _stored_form(field_info.annotation, tuple(field_info.metadata))
            if field_info is not None
            else ann
        )
        type_prop, logical_type = prop, "unknown"
        if stored_annotation is not None:
            try:
                type_prop = _stored_type(stored_annotation)
                logical_type = _stored_logical_type(
                    f"{model_cls.__name__}.{field_name}",
                    stored_annotation,
                    getattr(sys.modules.get(model_cls.__module__), "__dict__", {}),
                )
            except PydanticUserError:
                pass  # a class Pydantic has no schema for
        if logical_type == "unknown":
            # The annotation has no type of its own (``Any``, or a class its
            # metadata defines), so the field's schema is the only place the
            # type is written.
            type_prop, logical_type = prop, _logical_type(prop)

        # The field options come from the field alone, never the JSON schema.
        declared = declared_fields.get(field_name, _NO_FIELD_OPTIONS)

        is_pk = bool(declared.primary_key)
        autoincrement = _derive_autoincrement(
            declared.autoincrement, is_pk, logical_type == "integer"
        )

        fk_ref = foreign_key_ref(declared)

        explicit_nullable = (
            declared.nullable if isinstance(declared.nullable, bool) else None
        )
        allows_none = (
            annotation_allows_none(field_info.annotation)
            if field_info is not None
            else field_name not in required
        )
        nullable = _derive_nullable(
            explicit=explicit_nullable,
            primary_key=is_pk,
            allows_none=allows_none,
        )

        # Path-blind db_type validation (ADR-0003): `Field()` and
        # `FerroField()` converge here, so token validity and annotation
        # compatibility are checked once, syntax-blind, at class definition.
        # A class derived from an IR snapshot (``__ferro_historical__``) skips
        # the author-facing compatibility half only; the token half still runs.
        compat = not model_cls.__dict__.get("__ferro_historical__", False)
        db_type = validate_db_type_declaration(
            field_name, declared.db_type, ann, check_compatibility=compat
        )
        db_check = bool(declared.db_check)

        secret_cls = secret_class_from_annotation(ann)
        encoded_adapter = (
            _encoded_adapter(field_info.annotation, field_info.metadata)
            if field_info is not None and logical_type == "string"
            else None
        )

        # The field's own annotation, with none of the field's metadata and
        # no validator or ``Json`` inside a union: a fetch reads a stored
        # value, which no validator or constraint runs on.
        field_annotation = (
            _stored_form(field_info.annotation) if field_info is not None else ann
        )
        json_adapter = (
            TypeAdapter(field_annotation)
            if logical_type == "json"
            and secret_cls is None
            and field_annotation is not None
            and _json_needs_validation(field_annotation)
            else None
        )

        enum_cls = enum_subclass_from_annotation(ann)
        if enum_cls is not None:
            enum_type_name: str | None = enum_cls.__name__.lower()
        else:
            raw_enum_name = prop.get("enum_type_name")
            enum_type_name = (
                raw_enum_name
                if isinstance(raw_enum_name, str) and raw_enum_name
                else None
            )
        enum_values = _enum_values(prop)

        specs[field_name] = ColumnSpec(
            name=field_name,
            logical_type=logical_type,
            nullable=nullable,
            primary_key=is_pk,
            autoincrement=autoincrement,
            unique=bool(declared.unique),
            index=bool(declared.index),
            # A secret's default never becomes a schema default: the JSON
            # schema holds its mask, and the real value has no place in DDL,
            # snapshots or migration files.
            default=(
                None
                if secret_cls is not None
                else _encoded_default(
                    f"{model_cls.__name__}.{field_name}",
                    encoded_adapter,
                    field_info,
                    bool(
                        model_cls.model_config.get("validate_default")
                        if field_info.validate_default is None
                        else field_info.validate_default
                    ),
                )
                if encoded_adapter is not None
                else _column_default(prop, field_info, ann)
            ),
            format=type_prop.get("format"),
            python_type=python_type,
            enum_values=tuple(enum_values) if isinstance(enum_values, list) else None,
            enum_type_name=enum_type_name,
            enum_class=enum_cls,
            secret_class=secret_cls,
            json_adapter=json_adapter,
            encoded_adapter=encoded_adapter,
            db_type=db_type,
            db_type_explicit=bool(db_type),
            db_check=db_check,
            foreign_key=fk_ref,
        )
    return specs


def build_relation_specs(
    model_cls: type[Any], columns: dict[str, ColumnSpec]
) -> dict[str, RelationSpec]:
    """Build one `RelationSpec` per declared forward relation.

    Reads the `ForwardRelation` entries of ``__ferro_relations__`` and pairs
    each with the already-compiled ColumnSpec of the key column it names —
    the single-source nullability derivation lives there, not here (design
    pin: do not re-derive). Reverse and many-to-many entries are skipped, and
    so is a relation whose key column is not a mapped column.

    The result is complete at class definition: a target still declared by
    name is read through the declaration, so `RelationSpec.target` returns
    its class once the modelset resolves.

    Callers store the result on ``cls.__ferro_relation_specs__`` and must
    replace, never mutate — same convention as ``__ferro_columns__``.

    Args:
        model_cls: The model class.
        columns: The model's compiled column specs, keyed by column name.

    Returns:
        One spec per forward relation over a mapped column, keyed by field
            name.
    """
    declared_relations = getattr(model_cls, "__ferro_relations__", {}) or {}
    specs: dict[str, RelationSpec] = {}
    for field_name, meta in declared_relations.items():
        if not isinstance(meta, ForwardRelation):
            continue
        fk_spec = columns.get(meta.fk_column)
        if fk_spec is None:
            continue
        specs[field_name] = RelationSpec(
            field_name=field_name,
            fk_column=meta.fk_column,
            nullable=fk_spec.nullable,
            relation=meta,
        )
    return specs


def build_reverse_specs(model_cls: type[Any]) -> dict[str, ReverseSpec]:
    """Build one `ReverseSpec` per resolved reverse (`Reverse`) or many-to-many relation.

    Reads the `RelationshipDescriptor`
    instances ``resolve_relationships`` installs on the class — the facts a
    correlated EXISTS needs (related model, child FK column or join-table
    triple, one-to-one flag) already live there, so this derives, never
    re-computes. At provisional class-body time no descriptors exist yet and
    the map is empty; the resolved second pass recompiles with descriptors
    installed, so the lookup is complete once resolution finishes (same
    lifecycle as `build_relation_specs`).

    Many-to-many descriptors map to a join-table spec; each side's descriptor
    already orients ``source_col``/``target_col`` for that side, so the spec
    is a straight copy of resolution's facts on both the declaring and the
    `Reverse` side.

    Callers store the result on ``cls.__ferro_reverse_specs__`` and must
    replace, never mutate — same convention as ``__ferro_columns__``.

    Args:
        model_cls: The model class.

    Returns:
        One spec per resolved reverse relation, keyed by field name.
    """
    # Late imports: columns.py is a low-level leaf module; the relations
    # package (and the registry it pulls in) imports back into it.
    from .registry import REGISTRY
    from .relations.descriptors import RelationshipDescriptor

    specs: dict[str, ReverseSpec] = {}
    # The class's own descriptors only: a relation is never inherited, so a
    # base's descriptor says nothing about a subclass's rows.
    for name, attr in vars(model_cls).items():
        if not isinstance(attr, RelationshipDescriptor):
            continue
        target = REGISTRY.resolve_reference(attr.target_model_name, default=None)
        if target is None:
            continue
        if attr.is_m2m:
            specs[name] = ReverseSpec(
                field_name=name,
                target=target,
                child_fk_column=None,
                is_m2m=True,
                join_table=attr.join_table,
                source_col=attr.source_col,
                target_col=attr.target_col,
            )
            continue
        specs[name] = ReverseSpec(
            field_name=name,
            target=target,
            child_fk_column=attr.fk_column,
            is_one_to_one=attr.is_one_to_one,
        )
    return specs


def fk_column_spec(
    name: str,
    key: ColumnSpec,
    *,
    to_table: str,
    on_delete: str = "CASCADE",
    unique: bool = False,
    index: bool = False,
    nullable: bool = False,
) -> ColumnSpec:
    """Build the spec of a foreign-key column stored as the key it points at.

    Join tables use it. The column takes the key's type and storage and
    nothing else: it is never a primary key, numbered by the database,
    defaulted, checked or retired.

    Args:
        name: The column's name.
        key: The column spec of the primary key the column points at.
        to_table: The target table's name.
        on_delete: The `ON DELETE` action. Defaults to `"CASCADE"`.
        unique: Add a unique constraint. Defaults to `False`.
        index: Add an index. Defaults to `False`.
        nullable: Allow `NULL`. Defaults to `False`.

    Returns:
        The column spec.
    """
    return ColumnSpec(
        name=name,
        logical_type=key.logical_type,
        nullable=nullable,
        primary_key=False,
        autoincrement=False,
        unique=unique,
        index=index,
        default=None,
        format=key.format,
        python_type=_strip_optional_union(key.python_type),
        enum_values=key.enum_values,
        enum_type_name=key.enum_type_name,
        enum_class=key.enum_class,
        secret_class=key.secret_class,
        json_adapter=key.json_adapter,
        db_type=key.db_type,
        db_type_explicit=key.db_type_explicit,
        foreign_key=ForeignKeyRef(to_table=to_table, on_delete=on_delete),
    )


@dataclass(frozen=True, slots=True)
class RetiredField:
    """A retired field: its column as compiled while it was a field, and its options."""

    spec: ColumnSpec
    """The column, flagged retired and nullable, compiled at class creation."""
    options: FerroField
    """The options the field declared, its `foreign_key` among them."""


def retired_column_specs(model_cls: type[Any]) -> dict[str, ColumnSpec]:
    """Return the retired columns of `model_cls`, flagged and nullable.

    A retired field's spec was derived once at class creation, before the
    field left the Pydantic model (`__ferro_retired_fields__`). Its foreign
    key is read again on every compile, as a live column's is, so a target
    written by name points at the table it resolves to.

    Args:
        model_cls: The model class.

    Returns:
        The retired columns' specs, keyed by column name.
    """
    retired: dict[str, RetiredField] = model_cls.__dict__.get(
        "__ferro_retired_fields__", {}
    )
    return {
        name: replace(field.spec, foreign_key=foreign_key_ref(field.options))
        for name, field in retired.items()
    }


def retired_clause(model_cls: type[Any], name: str) -> str:
    """Return the clause an unknown-column error adds for a retired name.

    The usual unknown-column errors carry it, so the reader learns the name
    is gone on purpose, not misspelled.

    Args:
        model_cls: The model class.
        name: The field or column name the error is about.

    Returns:
        A sentence saying `name` is retired, or `""` when it is not one of
        the model's retired fields or columns.
    """
    retired = getattr(model_cls, "__ferro_retired_names__", frozenset())
    if name not in retired:
        return ""
    return (
        f" {model_cls.__name__}.{name} is retired in this release: the model "
        "no longer reads or writes it."
    )
