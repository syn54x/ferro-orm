"""The metaclass that turns a model class declaration into a registered table."""

import __future__
import re
import sys
import warnings
from types import UnionType
from collections.abc import Iterable, Mapping
from dataclasses import replace
from functools import partial
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Callable,
    ClassVar,
    ForwardRef,
    Union,
    dataclass_transform,
    get_args,
    get_origin,
    get_type_hints,
)

from pydantic import (
    AfterValidator,
    BaseModel,
    SecretBytes,
    SecretStr,
    ValidationError,
    ValidationInfo,
)
from pydantic import Field as PydanticField
from pydantic.fields import PrivateAttr
from pydantic_core import PydanticCustomError, PydanticUndefined

from ._core import prune_stale_relations
from ._key import _Keyed, key_type_text
from ._annotation_utils import (
    annotation_allows_none,
    is_closed_domain_annotation,
)
from .base import (
    FerroField,
    ForwardRelation,
)
from .columns import RelationSpec, RetiredField, build_column_specs
from .fields import (
    Field,
    Forward,
    ManyToMany,
    Reverse,
    annotation_text,
    field_line,
    field_options,
)
from .ir import compile_model_schema_ir
from .ir.compiler import declared_retired_labels
from .registry import REGISTRY
from .relations import (
    _a,
    check_declared_foreign_keys,
    inherited_relation_refusal,
    is_table_name,
    none_assignment_refusal,
    own_annotations,
    read_relations,
)
from .relations.fixes import DeclarationRefusal, Edit
from .relations.descriptors import (
    ForwardDescriptor,
    UnresolvedRelation,
    own_relation,
)

if TYPE_CHECKING:
    from pydantic._internal._model_construction import NoInitField
else:
    # Pydantic's private name is for the checker only, the way Pydantic's own
    # metaclass holds its specifiers; a placeholder keeps the import public.
    NoInitField = object()


def _assert_weakref_support(cls: type) -> None:
    """Reject model classes whose instances cannot be weakly referenced.

    The identity map holds weak references to instances (FF-D D1). A class
    that suppresses ``__weakref__`` would force a silent strong-ref fallback,
    which is exactly the unbounded-memory failure F3 removed — so it fails
    loudly at class definition time instead.
    """
    if not any("__weakref__" in getattr(base, "__dict__", {}) for base in cls.__mro__):
        raise TypeError(
            f"{cls.__name__} instances do not support weak references "
            "(no __weakref__ slot in the MRO). Ferro model instances must be "
            "weakly referenceable for identity mapping; remove __slots__ "
            "declarations that suppress __weakref__."
        )


def _type_name(annotation: Any) -> str:
    """``str`` for ``str``, ``Team`` for ``Team`` or ``"Team"``."""
    if isinstance(annotation, ForwardRef):
        return annotation.__forward_arg__
    if isinstance(annotation, str):
        return annotation
    return getattr(annotation, "__name__", None) or repr(annotation)


_RESERVED_FIELDS = {
    "pk": "the primary-key accessor",
    "patch": "the method that applies a partial update",
    "dtos": "the method that returns the model's DTOs",
}
"""Each name every model defines, which a field would hide, and what it names."""


def _refuse_reserved_field(name: str, bases: tuple, annotations: dict) -> None:
    """Refuse a field named as something every model defines, such as `pk`."""
    for field, what in _RESERVED_FIELDS.items():
        if field in annotations or any(
            field in getattr(base, "__pydantic_fields__", ()) for base in bases
        ):
            raise TypeError(
                f"{name}.{field}: {field} is {what} and cannot be a field. "
                "Rename the field."
            )


def _key_type(annotation: Any) -> Any:
    """The key's declared type with `None` and `Annotated` metadata removed."""
    while get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    if get_origin(annotation) in (Union, UnionType):
        return Union[
            tuple(
                _key_type(member)
                for member in get_args(annotation)
                if member is not type(None)
            )
        ]
    return annotation


def _check_stated_key(cls: type) -> None:
    """Refuse a key type statement, or the lack of one, that would mistype `pk`.

    The statement is the nearest one along the MRO, so a subclass that
    redeclares the key is held to the type its base states.
    """
    name = cls.__name__
    key = cls.__ferro_pk__
    statement = next(
        (
            base
            for klass in cls.__mro__
            for base in vars(klass).get("__orig_bases__", ())
            if isinstance(base, _Keyed)
        ),
        None,
    )
    if statement is None:
        # A checker types `pk` from a field named `id` before anything else.
        if key not in (None, "id") and "id" in cls.model_fields:
            declared = _key_type(cls.model_fields[key].annotation)
            raise TypeError(
                f"{name}.id: a type checker reads pk from a field named id, but "
                f"the primary key is {key}. State the key type: "
                f"class {name}(Model[{key_type_text(declared)}])."
            )
        return
    stated = statement.__args__[0]
    if isinstance(stated, str):
        raise TypeError(
            f'{name} states Model["{stated}"], a string. '
            f"Write the type itself, Model[{stated}]."
        )
    states = f"{name} states Model[{key_type_text(stated)}], but"
    if key is None:
        raise TypeError(
            f"{states} declares no primary key. "
            "Declare one with Field(primary_key=True), or write Model."
        )
    declared = _key_type(cls.model_fields[key].annotation)
    if declared != stated:
        raise TypeError(
            f"{states} its primary key {key} is declared "
            f"{key_type_text(declared)}. Write Model[{key_type_text(declared)}]."
        )


def _retired_not_optional(model: str, field_name: str, annotation: Any) -> TypeError:
    return TypeError(
        f"{model}.{field_name} is retired but not optional: declare it "
        f"`{_type_name(annotation)} | None`"
    )


def _retired_not_nullable(model: str, field_name: str) -> TypeError:
    return TypeError(
        f"{model}.{field_name} is retired but declared `nullable=False`: a retired "
        "column stays nullable; drop `nullable=False`"
    )


def _retired_primary_key(model: str, field_name: str) -> TypeError:
    return TypeError(
        f"{model}.{field_name}: a primary key cannot be retired; drop "
        "`retired=True`. To remove the key, change the primary key first: see "
        "the Migrations docs § Changing a primary key"
    )


def _retired_and_renamed(model: str, field_name: str) -> TypeError:
    return TypeError(
        f"{model}.{field_name}: retire it or rename it, not both; drop "
        "`renamed_from` once its migration is generated"
    )


def _refuse_foreign_key_options(cls: type, declared_fields: dict) -> None:
    """Refuse ``on_delete`` on a column with no ``foreign_key``, naming the fix.

    A foreign-key column's own refusals (the primary key, generated,
    ``on_delete="SET NULL"`` on a required column) are `check_key_column`'s,
    which writes its fix from the target key.

    Raises:
        TypeError: ``on_delete`` without ``foreign_key``.
    """
    for name, meta in declared_fields.items():
        if meta.foreign_key is None and meta.on_delete is not None:
            info = cls.model_fields[name]
            line = field_line(
                name,
                annotation_text(info.annotation),
                field_options(meta, on_delete=None),
                info.default,
            )
            raise DeclarationRefusal(
                cls.__name__,
                name,
                "on_delete is a foreign-key option and this column has no foreign_key",
                [Edit(cls.__name__, name, "replace", (line,))],
            )


def _defined_names(frame: Any) -> frozenset[str] | None:
    """The names defined where a class statement runs, read from its frame.

    ``None`` when the module postpones its annotations
    (``from __future__ import annotations``): every annotation stays text
    there, so a fix line never needs to quote a target. A whole annotation
    quoted in a module without the import is evaluated, and gets quotes.
    """
    if frame.f_code.co_flags & __future__.annotations.compiler_flag:
        return None
    return frozenset(frame.f_globals) | frozenset(frame.f_locals)


class SecretHydrator:
    """A hydration converter that wraps a decoded value in its secret type.

    The database stores what the secret hides, so a ``SecretStr`` column hands
    back ``str`` and a ``SecretBytes`` column ``bytes``; any other value is
    corrupt data and is refused. The refusal names the types only, never the
    value, which may be the secret itself.
    """

    __slots__ = ("secret_class", "_stored_type")

    def __init__(self, secret_class: type[SecretStr] | type[SecretBytes]) -> None:
        self.secret_class = secret_class
        self._stored_type = bytes if issubclass(secret_class, SecretBytes) else str

    def __call__(self, value: Any) -> SecretStr | SecretBytes:
        if type(value) is not self._stored_type:
            raise TypeError(
                f"{self.secret_class.__name__} stores {self._stored_type.__name__}, "
                f"but the column holds {type(value).__name__}"
            )
        return self.secret_class(value)

    def __repr__(self) -> str:
        return f"SecretHydrator({self.secret_class.__name__})"


def _written_retired_label(value: Any, labels: frozenset[str]) -> str | None:
    """The retired label ``value`` would write, or ``None``.

    Compared by value: a ``StrEnum`` member, a plain ``Enum`` member and the
    raw label string all write the member's value, so each is caught.
    """
    raw = value.value if isinstance(value, Enum) else value
    if isinstance(raw, str) and raw in labels:
        return raw
    return None


def refuse_retired_label(
    enum_cls: type[Enum], labels: frozenset[str], value: Any
) -> Any:
    """Refuse a value that would write one of an enum's retired labels.

    Every path that writes an enum column refuses a retired label the same
    way: Pydantic validation calls this function, and
    [`refuse_retired_label_write`][ferro.metaclass.refuse_retired_label_write]
    calls it for the writes that skip validation. Each surfaces as a
    `ValidationError` of type `retired_enum_label`. See
    [Retiring an enum label](../guide/schema/renames-and-retirements.md#retiring-an-enum-label).

    Args:
        enum_cls: The column's enum class.
        labels: The enum's retired labels.
        value: The value being written: a member or a raw label.

    Returns:
        `value`, unchanged, when it writes no retired label.

    Raises:
        PydanticCustomError: The value writes a retired label; the error
            names the member.
    """
    label = _written_retired_label(value, labels)
    if label is None:
        return value
    member = next(m for m in enum_cls if m.value == label)
    raise PydanticCustomError(
        "retired_enum_label",
        f"{enum_cls.__name__}.{member.name} ('{label}') is retired in this release: "
        "the previous release may still write it, this one does not",
    )


#: The validation context key naming the columns a validation writes. A row
#: validated with it writes only those, so an unwritten column may hold a
#: stored retired label; without it every validated column is written.
WRITTEN_COLUMNS = "ferro_written_columns"


def _refuse_retired_label_validated(
    enum_cls: type[Enum], labels: frozenset[str], value: Any, info: ValidationInfo
) -> Any:
    """Run `refuse_retired_label` on a validated field the validation writes.

    The context is the caller's own and need not be a mapping; only a
    mapping can name the written columns.
    """
    context = info.context
    written = context.get(WRITTEN_COLUMNS) if isinstance(context, Mapping) else None
    if written is not None and info.field_name not in written:
        return value
    return refuse_retired_label(enum_cls, labels, value)


def refuse_retired_label_write(model_cls: type, column: str, value: Any) -> None:
    """Refuse a retired enum label written without Pydantic validation.

    Assigning an attribute (without `validate_assignment`) and `update()`
    write a column without validating it, so they check here and raise the
    `ValidationError` that validation would have raised.

    Args:
        model_cls: The model class being written.
        column: The column being written.
        value: The value being written.

    Raises:
        ValidationError: The value writes a retired label of the column's
            enum, with error type `retired_enum_label` at `(column,)`.
    """
    enum_cls = getattr(model_cls, "_enum_fields", {}).get(column)
    if enum_cls is None:
        return
    try:
        refuse_retired_label(enum_cls, declared_retired_labels(enum_cls), value)
    except PydanticCustomError as refusal:
        raise ValidationError.from_exception_data(
            model_cls.__name__,
            [{"type": refusal, "loc": (column,), "input": value}],
        ) from None


def _guarded_setattr(guarded: frozenset[str], inherited: Any):
    def __setattr__(self: BaseModel, name: str, value: Any) -> None:
        if name in guarded:
            refuse_retired_label_write(type(self), name, value)
        inherited(self, name, value)

    return __setattr__


def generated_refusal(model_cls: type, name: str) -> str:
    """The sentence a write to a generated column is refused with."""
    inputs = ", ".join(sorted(model_cls.__ferro_generated__[name]))
    return (
        f"{model_cls.__name__}.{name} is a generated column: the database "
        f"computes it from {inputs} on every write"
    )


def clear_stale_generated(instance: BaseModel, changed: Iterable[str]) -> None:
    """Set to None each generated column that reads one of the `changed` columns.

    The instance holds the value the database returned. Once a column the
    expression reads changes, that value is stale, so the field reads `None`
    until the next save reads it back.
    """
    changed = frozenset(changed)
    for name, inputs in type(instance).__ferro_generated__.items():
        if not inputs.isdisjoint(changed):
            instance.__dict__[name] = None


def _generated_setattr(inherited: Any):
    """Refuse assigning a generated field; clear it when an input is assigned."""

    def __setattr__(self: BaseModel, name: str, value: Any) -> None:
        if name in type(self).__ferro_generated__:
            raise TypeError(
                f"{generated_refusal(type(self), name)}; assign those columns "
                "and save() instead"
            )
        inherited(self, name, value)
        clear_stale_generated(self, (name,))

    return __setattr__


def forward_spec(model_cls: type, name: str) -> RelationSpec:
    """Return the spec of one forward relation of a model.

    Every forward relation over a mapped key column has one from class
    definition. One without is a declaration relation resolution refuses, so
    the modelset resolves here to raise that refusal.

    Args:
        model_cls: The model declaring the relation.
        name: The relation's field name.

    Returns:
        The relation's spec from `__ferro_relation_specs__`.

    Raises:
        TypeError: The relation's key column is not a mapped column of the
            model, or another declaration in the modelset is refused.
        RuntimeError: A relation in the modelset names a model that is not
            defined.
    """
    spec = model_cls.__ferro_relation_specs__.get(name)
    if spec is None:
        from . import ensure_resolved_modelset

        ensure_resolved_modelset()
        spec = model_cls.__ferro_relation_specs__[name]
    return spec


def _assign_relation(self: BaseModel, name: str, value: Any) -> None:
    """Set the foreign-key column behind a forward relation and cache `value` as loaded.

    Every refusal raises before the key column or the cache changes.
    """
    model = type(self).__name__
    spec = forward_spec(type(self), name)
    target = spec.target.__name__
    if value is None:
        if not spec.nullable:
            raise none_assignment_refusal(type(self), name)
        key = None
    # The exact class: a subclass model has a table of its own, so its key
    # would name another table's row.
    elif type(value) is not spec.target:
        raise TypeError(
            f"{model}.{name}: expected {_a(target)}, got {type(value).__name__}. "
            f"Assign a saved {target} instance, or set {spec.fk_column} directly"
        )
    else:
        pk = spec.target.__ferro_pk__
        key = getattr(value, pk)
        if key is None:
            raise ValueError(
                f"{model}.{name}: the {target} has no {pk} yet. Save it first, "
                "then assign it"
            )
    setattr(self, spec.fk_column, key)
    self.__dict__[name] = value


def prune_cached_relations(instance: BaseModel) -> None:
    """Drop each forward relation `instance` caches that its key no longer points at.

    The refresh rule of ADR-0008, for a key changed in memory. A relation
    nothing cached has nothing to check.
    """
    if not instance.__dict__.keys().isdisjoint(type(instance).__ferro_relation_specs__):
        prune_stale_relations(instance)


def _is_class_var(annotation: Any) -> bool:
    """Whether an annotation, evaluated or as text, is `ClassVar`."""
    if isinstance(annotation, str):
        return re.match(r"\s*(?:\w+\.)*ClassVar\b", annotation) is not None
    return annotation is ClassVar or get_origin(annotation) is ClassVar


def _lift_inherited_relation_marks(cls: type) -> None:
    """Drop the ClassVar mark a class inherits from a relation it does not inherit.

    A relation is hidden from Pydantic as a ClassVar, and Pydantic hands that
    mark to every subclass, though the relation itself stops at the class
    that declares it. A name belongs to the nearest class in the resolution
    order that declares it: where that declaration is a column, a property or
    any other attribute, with the relation's mark further up, the name is
    assigned as what it is, not refused as a ClassVar. A mark the nearest
    declaration writes itself (a relation, a `ClassVar` annotation) stays.
    """
    marked = {
        name
        for name in cls.__class_vars__
        if own_relation(cls, name) is None
        and any(own_relation(klass, name) is not None for klass in cls.__mro__[1:])
    }
    if not marked:
        return
    lifted = set()
    for name in marked:
        nearer = False
        for klass in cls.__mro__:
            annotations = own_annotations(klass)
            if name in annotations and _is_class_var(annotations[name]):
                # The nearest mark: a relation's is lifted for a nearer owner.
                if nearer and own_relation(klass, name) is not None:
                    lifted.add(name)
                break
            nearer = nearer or name in annotations or name in vars(klass)
    cls.__class_vars__ = cls.__class_vars__ - lifted


def _relation_setattr(cls: type, relations: frozenset[str], inherited: Any):
    """Assign a forward relation through its key column; drop a stale one when the key changes.

    `relations` names the forward relations `cls` declares. A subclass
    inherits this hook and none of those relations, so the hook acts only
    where the instance's own class declares the relation, and reads that
    class's `__ferro_relation_key_columns__`, the foreign-key columns of its
    forward relations, published with their specs. Assigning one of those
    columns keeps a loaded relation only while the key still points at it,
    the refresh rule of ADR-0008.
    """

    def __setattr__(self: BaseModel, name: str, value: Any) -> None:
        if name in relations and isinstance(
            own_relation(type(self), name), ForwardRelation
        ):
            _assign_relation(self, name, value)
            return
        inherited(self, name, value)
        if name in type(self).__ferro_relation_key_columns__:
            prune_cached_relations(self)

    return __setattr__


# The constructor `ty` reads is the one `Model.__init__` runs: Pydantic's own
# specifiers plus Ferro's, since a decorator on `Model` loses to this one.
@dataclass_transform(
    kw_only_default=True,
    field_specifiers=(
        PydanticField,
        PrivateAttr,
        NoInitField,
        Field,
        Forward,
        Reverse,
        ManyToMany,
    ),
)
class ModelMetaclass(type(BaseModel)):
    """The metaclass of [`Model`][ferro.Model], which records each model's schema when the class is defined.

    Defining a model class checks its declaration and records its table in
    the model registry. The database learns about it on the next
    `connect()`, `create_tables()` or `migrate()`.
    """

    def __new__(mcs, name, bases, namespace, **kwargs):
        # Phase 1: Annotation Processing
        annotations = mcs._resolve_deferred_annotations(namespace)
        namespace["__annotations__"] = annotations

        # The scope that runs the class statement: a model defined inside a
        # function names its sibling targets there, not in the module.
        caller = sys._getframe(1)
        frame_ns = (
            dict(caller.f_locals)
            if caller.f_globals.get("__name__") == namespace.get("__module__")
            and caller.f_locals is not caller.f_globals
            else None
        )
        scope = _defined_names(caller)
        local_relations = read_relations(name, namespace, annotations, frame_ns, scope)
        # Before the class exists, so a refused one reaches no registry.
        refusal = inherited_relation_refusal(
            name, bases, namespace, local_relations, frame_ns, scope
        )
        if refusal is not None:
            raise refusal
        # A historical class carries the columns a snapshot recorded, and a
        # snapshot cannot rename one: its `pk` column is a field there.
        historical = namespace.get("__ferro_historical__") is True
        if name != "Model" and not historical:
            _refuse_reserved_field(name, bases, annotations)
        mcs._prepare_namespace_for_pydantic(namespace, annotations, local_relations)

        # Phase 2: Class Creation
        with warnings.catch_warnings():
            if historical:
                # Pydantic warns that a recorded column hides `Model.pk`, or
                # another name every model defines.
                for field in _RESERVED_FIELDS:
                    warnings.filterwarnings(
                        "ignore",
                        message=f'Field name "{field}" in ',
                        category=UserWarning,
                    )
            cls = super().__new__(mcs, name, bases, namespace, **kwargs)
        _lift_inherited_relation_marks(cls)

        # Verify weakref support for identity mapping (FF-D D1)
        _assert_weakref_support(cls)

        # Phase 3: Post-Creation Setup
        if name == "Model":
            return cls

        cls.__ferro_identity__ = f"{cls.__module__}.{cls.__qualname__}"
        cls.__ferro_table__ = mcs._resolve_table_name(name, namespace)
        # Private seam for IR-derived classes (``migrations.historical``): read
        # from the class's own namespace only, never inherited, always set so
        # ``build_column_specs`` can tell a user model from a historical one.
        setattr(
            cls, "__ferro_historical__", namespace.get("__ferro_historical__") is True
        )
        cls.__ferro_renamed_from__ = mcs._resolve_renamed_from(name, namespace)

        # Refusals raise from the schema compile, which itself writes the
        # registry (the envelope, join tables), so no order puts every refusal
        # before every write: a refused class is rolled back out of every
        # store instead, leaving the registry as it was before the class body.
        before = REGISTRY.snapshot()
        try:
            for field_name, metadata in local_relations.items():
                REGISTRY.defer_relation(cls.__ferro_identity__, field_name, metadata)

            mcs._register_model(cls, cls.__ferro_identity__, local_relations)
            declared_fields = mcs._parse_ferro_field_metadata(cls)
            cls.__ferro_fields__ = declared_fields
            _refuse_foreign_key_options(cls, declared_fields)
            mcs._validate_db_type_options(cls, declared_fields)
            mcs._validate_generated_options(cls, declared_fields)
            mcs._retire_fields(cls)
            mcs._inject_relation_descriptors(cls, local_relations)
            mcs._generate_and_register_schema(cls, cls.__ferro_identity__)
            check_declared_foreign_keys(cls)
            if not cls.__ferro_historical__:
                _check_stated_key(cls)

            # Spec-derived runtime attributes (read specs at use time everywhere
            # else; these two bake *names only*, which are stable across epochs).
            cls.__ferro_query_columns__ = frozenset(cls.__ferro_columns__)
            mcs._register_enum_fields(cls)
            mcs._register_hydration_converters(cls)
        except BaseException:
            REGISTRY.restore(before)
            raise
        if cls.__ferro_generated__:
            cls.__setattr__ = _generated_setattr(cls.__setattr__)
        forward = frozenset(
            field_name
            for field_name, meta in local_relations.items()
            if isinstance(meta, ForwardRelation)
        )
        if forward:
            cls.__setattr__ = _relation_setattr(cls, forward, cls.__setattr__)

        return cls

    @staticmethod
    def _retire_fields(cls) -> None:
        """Take the retired fields out of the model (ADR-0053).

        A retired field's column spec is derived here, once, while the field
        is still a Pydantic field (its annotation resolved, its ``db_type``
        and enum read the one way every column's are), and kept with its
        options, from which every compile reads its foreign key again; then
        the field leaves the Pydantic model, so the model has no attribute,
        keyword or dump key for it.

        Raises:
            TypeError: a retired primary key, a retired field that also
                declares ``renamed_from`` or ``nullable=False``, or one whose
                annotation does not allow ``None`` (each naming the fix).
        """
        model = cls.__name__
        retired = {
            field_name: meta
            for field_name, meta in cls.__ferro_fields__.items()
            if getattr(meta, "retired", False)
        }
        for field_name, meta in retired.items():
            if meta.primary_key:
                raise _retired_primary_key(model, field_name)
            if meta.renamed_from is not None:
                raise _retired_and_renamed(model, field_name)
            if meta.nullable is False:
                raise _retired_not_nullable(model, field_name)
            annotation = cls.model_fields[field_name].annotation
            if not annotation_allows_none(annotation):
                raise _retired_not_optional(model, field_name, annotation)

        retired_fields = {}
        if retired:
            specs = build_column_specs(cls)
            retired_fields = {
                field_name: RetiredField(
                    replace(specs[field_name], nullable=True, retired=True), meta
                )
                for field_name, meta in retired.items()
            }
            for field_name in retired:
                del cls.__pydantic_fields__[field_name]
                del cls.__ferro_fields__[field_name]
            annotations = dict(cls.__dict__.get("__annotations__", {}))
            for field_name in retired:
                annotations.pop(field_name, None)
            cls.__annotations__ = annotations
            cls.model_rebuild(force=True, raise_errors=False)

        cls.__ferro_retired_fields__ = retired_fields
        cls.__ferro_retired_names__ = frozenset(retired_fields)

    @staticmethod
    def _resolve_table_name(name: str, namespace: dict) -> str:
        """Resolve the physical table name for a model class (FF-E E2).

        ``__ferro_table__`` is honored only when declared in the class's own
        body (the metaclass namespace) — a subclass never silently inherits
        its parent's physical table. Default: ``classname.lower()``.
        """
        configured = namespace.get("__ferro_table__")
        if configured is None:
            return name.lower()
        if not isinstance(configured, str):
            raise TypeError(
                f"__ferro_table__ on model '{name}' must be a str, "
                f"got {type(configured).__name__}"
            )
        if not is_table_name(configured):
            raise ValueError(
                f"__ferro_table__ {configured!r} on model '{name}' is not a "
                "valid table name: expected a 1-63 character identifier "
                "matching [A-Za-z_][A-Za-z0-9_]*"
            )
        return configured

    @staticmethod
    def _resolve_renamed_from(name: str, namespace: dict) -> str | None:
        """Resolve a model's table rename hint (ADR-0032).

        ``__ferro_renamed_from__`` names the table this model's table was
        called before. Like ``__ferro_table__`` it is honored only in the
        class's own body: a subclass never inherits its parent's rename.
        """
        declared = namespace.get("__ferro_renamed_from__")
        if declared is None:
            return None
        if not isinstance(declared, str):
            raise TypeError(
                f"__ferro_renamed_from__ on model '{name}' must be a str, "
                f"got {type(declared).__name__}"
            )
        if not is_table_name(declared):
            raise ValueError(
                f"__ferro_renamed_from__ {declared!r} on model '{name}' is not a "
                "valid table name: expected a 1-63 character identifier "
                "matching [A-Za-z_][A-Za-z0-9_]*"
            )
        return declared

    @staticmethod
    def _resolve_deferred_annotations(namespace: dict) -> dict[str, Any]:
        """
        Resolve deferred annotations (PEP 649) if present.

        Returns:
            Dictionary of resolved annotations
        """
        # Handle Python 3.14+ deferred annotations
        # We need a complete __annotations__ dict so we can safely modify it.
        if "__annotate_func__" in namespace and "__annotations__" not in namespace:
            try:
                return namespace["__annotate_func__"](1)
            except Exception as value_error:
                # #155: was `pass` -> returned {} -> Pydantic then raised the
                # misleading "non-annotated attribute" on the first class-body
                # assignment. Surface the REAL cause (PEP 649 deferred-eval
                # failure) instead of silently dropping every annotation.
                model = (
                    namespace.get("__qualname__")
                    or namespace.get("__name__")
                    or "<model>"
                )
                value_error.add_note(
                    f"ferro: could not resolve deferred annotations for model "
                    f"'{model}' (PEP 649 / Python 3.14). An annotation on this "
                    f"model failed to evaluate; an attribute Pydantic may flag "
                    f"as 'non-annotated' is a symptom, not the cause."
                )
                raise

        return namespace.get("__annotations__", {})

    @staticmethod
    def _prepare_namespace_for_pydantic(
        namespace: dict, annotations: dict, fields_to_remove: Iterable[str]
    ) -> None:
        """
        Hide relationship fields from Pydantic by converting them to ClassVars.

        Mutates namespace and annotations in place.
        """
        # Hide relationship fields from Pydantic by converting them to ClassVars
        for field_name in fields_to_remove:
            annotations[field_name] = ClassVar[Any]

        # FOR PYTHON 3.14+: If we evaluated annotations, we MUST remove the func
        # so Pydantic doesn't use it and ignore our modified __annotations__.
        if "__annotate_func__" in namespace:
            del namespace["__annotate_func__"]

    @staticmethod
    def _register_model(cls, identity: str, local_relations: dict) -> None:
        """
        Register model in global registry and compute its queryable-column set.

        Raises:
            RuntimeError: When a *distinct* model already claims this model's
                resolved table name (FF-E E1). Re-registration under the same
                qualified identity is idempotent.
        """
        table_name = cls.__ferro_table__
        for key, other in REGISTRY.models().items():
            if key == identity:
                continue
            if getattr(other, "__ferro_table__", None) == table_name:
                raise RuntimeError(
                    f"Ferro model '{identity}' resolves to table '{table_name}', "
                    f"which is already registered by model '{key}'. Two distinct "
                    "models cannot share a table. Set __ferro_table__ on one of "
                    "them to give it a distinct table name."
                )
        REGISTRY.register(cls)
        cls.__ferro_relations__ = local_relations

    @staticmethod
    def _parse_ferro_field_metadata(cls) -> dict[str, FerroField]:
        """
        Collect each field's database options from its metadata.

        ``Field(...)`` and ``FerroField(...)`` each leave one ``FerroField``
        in the field's ``FieldInfo.metadata``, whether assigned or given inside
        ``Annotated[...]`` (Pydantic merges both into the same ``FieldInfo``).
        The options never live in ``json_schema_extra``; `build_column_specs`
        refuses a key there that names one.

        Returns:
            Dictionary mapping field names to FerroField metadata

        Raises:
            TypeError: A field declares its options twice.
        """
        declared_fields = {}
        for f_name, field_info in cls.model_fields.items():
            declared = [
                metadata
                for metadata in field_info.metadata
                if isinstance(metadata, FerroField)
            ]
            if len(declared) > 1:
                raise TypeError(
                    f"Field '{f_name}' cannot declare Ferro field metadata twice "
                    "(Annotated[..., FerroField(...)] + ferro.Field(...)); give "
                    "every option to one of them."
                )
            if declared:
                declared_fields[f_name] = declared[0]

        return declared_fields

    @staticmethod
    def _register_enum_fields(cls) -> None:
        """Populate ``cls._enum_fields`` from column-spec python types."""
        enum_fields: dict[str, type[Enum]] = {}
        retired_labels: dict[str, tuple[type[Enum], frozenset[str]]] = {}
        for field_name, spec in cls.__ferro_columns__.items():
            enum_cls = spec.enum_class
            if enum_cls is not None:
                enum_fields[field_name] = enum_cls
                retired = declared_retired_labels(enum_cls)
                if retired and field_name in cls.model_fields:
                    retired_labels[field_name] = (enum_cls, retired)
        cls._enum_fields = enum_fields
        if retired_labels:
            ModelMetaclass._refuse_retired_labels(cls, retired_labels)

    @staticmethod
    def _register_hydration_converters(cls) -> None:
        """Populate ``cls._hydration_converters`` from the column specs.

        Hydration writes each column straight into the instance dict, never
        through ``__init__``, so a field whose declared type is not what the
        database hands back is converted, value by value, by the one entry
        recorded here: an enum field by its enum class, a secret field by a
        `SecretHydrator`, a JSON field the decoder cannot produce by its type
        adapter. Each entry is ``(kind, convert)``; ``kind`` names the
        field in a rejection (``Failed to hydrate enum field ...``).
        """
        converters: dict[str, tuple[str, Callable[[Any], Any]]] = {}
        for field_name, spec in cls.__ferro_columns__.items():
            if spec.enum_class is not None:
                converters[field_name] = ("enum", spec.enum_class)
            elif spec.secret_class is not None:
                converters[field_name] = ("secret", SecretHydrator(spec.secret_class))
            elif spec.json_adapter is not None:
                converters[field_name] = ("json", spec.json_adapter.validate_python)
        cls._hydration_converters = converters

    @staticmethod
    def _refuse_retired_labels(
        cls, retired_labels: dict[str, tuple[type[Enum], frozenset[str]]]
    ) -> None:
        """Refuse writing a retired enum label, field by field (ADR-0053).

        Only the enum fields whose enum declares ``__ferro_retired_labels__``
        gain an ``AfterValidator``: it runs on construction and, under
        ``validate_assignment``, for the assigned field alone. Without
        ``validate_assignment`` the class gets a ``__setattr__`` for the same
        fields. Hydration runs neither, so a row holding the label loads and
        saves back unchanged. A model without retired labels gains nothing.
        """
        for field_name, (enum_cls, labels) in retired_labels.items():
            cls.model_fields[field_name].metadata.append(
                AfterValidator(
                    partial(_refuse_retired_label_validated, enum_cls, labels)
                )
            )
        cls.model_rebuild(force=True, raise_errors=False)
        if not cls.model_config.get("validate_assignment"):
            cls.__setattr__ = _guarded_setattr(
                frozenset(retired_labels), cls.__setattr__
            )

    @staticmethod
    def _validate_db_type_options(cls, declared_fields: dict) -> None:
        """Strict validation of ``Field(db_type=..., db_check=...)`` combinations.

        Runs at class-definition time (Phase 3) so incoherent combinations
        surface as ``TypeError`` on import, never as a silent miscoercion at
        query or migration time. See U2 of the configurable-column-storage
        plan.
        """
        try:
            resolved = get_type_hints(cls, include_extras=True)
        except Exception:
            resolved = {}

        model_fields = getattr(cls, "model_fields", {})

        for field_name, metadata in declared_fields.items():
            db_type = getattr(metadata, "db_type", None)
            db_check = getattr(metadata, "db_check", False)
            if db_type is None and not db_check:
                continue

            annotation = resolved.get(field_name)
            if annotation is None:
                field_info = model_fields.get(field_name)
                if field_info is not None:
                    annotation = field_info.annotation

            # Token validity + annotation compatibility validate path-blind at
            # spec compilation (ADR-0003; ``ferro.columns``). Only the
            # ferro-path-only db_check combinations live here.
            if db_check:
                if db_type is None:
                    raise TypeError(
                        f"Field '{field_name}' db_check=True requires db_type to be "
                        f"set. db_check on default (native enum) storage is redundant "
                        f"because the native enum type already enforces values."
                    )
                if annotation is not None and not is_closed_domain_annotation(
                    annotation
                ):
                    raise TypeError(
                        f"Field '{field_name}' db_check=True is only valid for "
                        f"closed-domain types (enum.Enum subclasses). "
                        f"Annotation {annotation!r} is not closed-domain."
                    )

    @staticmethod
    def _validate_generated_options(cls, declared_fields: dict) -> None:
        """Refuse `generated=` beside an option the database cannot honour.

        A generated column's value comes only from its expression, so it has
        no key, sequence, default or enum check of its own.
        """
        for field_name, metadata in declared_fields.items():
            if getattr(metadata, "generated", None) is None:
                continue
            field_info = cls.model_fields[field_name]
            conflicts = [
                option
                for option, declared in (
                    ("primary_key=True", metadata.primary_key),
                    ("autoincrement=True", metadata.autoincrement),
                    ("db_check=True", metadata.db_check),
                    (
                        "default=",
                        field_info.default is not None
                        and field_info.default is not PydanticUndefined
                        or field_info.default_factory is not None,
                    ),
                )
                if declared
            ]
            if conflicts:
                raise TypeError(
                    f"{cls.__name__}.{field_name} is a generated column, so it "
                    f"cannot also take {conflicts[0]}: the database computes "
                    f"its value from the expression; drop {conflicts[0]} or "
                    "generated="
                )

    @staticmethod
    def _inject_relation_descriptors(cls, local_relations: dict) -> None:
        """
        Inject a forward relation's descriptor; a reverse one or a many-to-many
        gets its descriptor when relations resolve.

        Mutates cls in place.
        """
        for field_name, metadata in local_relations.items():
            if isinstance(metadata, ForwardRelation):
                target = metadata.to
                setattr(
                    cls,
                    field_name,
                    ForwardDescriptor(
                        target_model_name=getattr(target, "__ferro_identity__", target)
                        or "",
                        field_name=field_name,
                    ),
                )
            else:
                setattr(cls, field_name, UnresolvedRelation(field_name))

    @staticmethod
    def _generate_and_register_schema(cls, name: str) -> None:
        """Build column specs and persist the SchemaIR envelope.

        Sets ``cls.__ferro_columns__`` (via the compile choke point). Rust
        registration is deferred to the bulk install seam at connect time (#246).

        Raises:
            RuntimeError: If spec build or registration fails
        """
        try:
            compile_model_schema_ir(name, cls)
        except TypeError:
            # Declaration errors (db_type validation, ADR-0003) are the
            # class-definition contract — surface unwrapped, never disguised
            # as a registration failure.
            raise
        except Exception as e:
            raise RuntimeError(f"Ferro failed to register model '{name}': {e}")
