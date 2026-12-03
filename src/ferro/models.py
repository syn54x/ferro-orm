"""Define the core ORM model base and transaction helpers for Ferro."""

from collections.abc import Mapping
from contextlib import asynccontextmanager
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ClassVar,
    Literal,
    Self,
    overload,
)

if TYPE_CHECKING:
    from .checks import Check
    from .columns import ColumnSpec, RelationSpec, ReverseSpec
    from .dto import Dto
    from .query import Predicate, ProjectedQuery, RowSelector
    from .rowsecurity import RowSecurity
    from .session import Session

from pydantic import AliasChoices, AliasPath, BaseModel, ConfigDict

from ._bind_payload import (
    apply_save_exclude,
    apply_save_only,
    deferred_secret_values,
    field_values,
    normalize_save_columns,
    save_bind_payload,
)
from ._core import (
    begin_transaction,
    commit_transaction,
    prune_stale_relations,
    register_instance,
    rollback_transaction,
    save_bulk_records,
    save_record,
    transaction_connection_name,
    update_record,
)
from ._core import (
    evict_instance as _core_evict_instance,
)
from . import _unloaded
from ._key import CheckerGeneric, K, _Keyed, _Pk
from .dto import resolve as resolve_dtos
from .base import ManyToManyRelation, ReverseRelation
from .exceptions import ModelDoesNotExist
from ._patch import validate_patch
from .metaclass import (
    ModelMetaclass,
    clear_stale_generated,
    forward_spec,
    generated_refusal,
    prune_cached_relations,
)
from .query import Predicate, Query
from .state import (
    _CURRENT_TRANSACTION,
    _CURRENT_TRANSACTION_CONNECTION,
    RouteHandle,
    resolve_operation_scope,
    resolve_transaction_scope,
    route_for_transaction,
)


_FERRO_CONNECTION_ATTR = "__ferro_connection_name"
_FERRO_PERSISTED_ATTR = "__ferro_persisted"


def _is_persisted(instance: object) -> bool:
    """True when the instance is known to have a row in the database.

    Set by Rust hydration (`hydrate_model_instance`) and by a successful
    ``save()``; cleared by ``delete()``. Absent means transient (FF-A A4).
    """
    return bool(instance.__dict__.get(_FERRO_PERSISTED_ATTR, False))


def _set_persisted(instance: object, value: bool) -> None:
    object.__setattr__(instance, _FERRO_PERSISTED_ATTR, value)


def _refuse_relation_keywords(model_cls: type, names: Any) -> None:
    """Refuse a relation among constructor keywords `names`, naming its fix.

    The constructor takes the foreign-key column only: `team=` never fills
    or overrides `team_id`, and a reverse or many-to-many relation is
    written after the row exists.
    """
    relations = model_cls.__ferro_relations__
    if relations.keys().isdisjoint(names):
        return
    from .relations import _snake

    name = min(relations.keys() & set(names))
    declared = relations[name]
    model = model_cls.__name__
    instance = _snake(model)
    if isinstance(declared, ReverseRelation):
        to = declared.to
        # A name until relation resolution; `None` when the annotation names no model.
        child = (to if isinstance(to, str) else getattr(to, "__name__", "row")).rsplit(
            ".", 1
        )[-1]
        raise TypeError(
            f"{model}.{name} is a relation. Save the {instance}, then set "
            f"{_snake(child)}.{declared.attribute} = {instance}."
            f"{model_cls.__ferro_pk__} for each {_snake(child)} in {name}"
        )
    if isinstance(declared, ManyToManyRelation):
        raise TypeError(
            f"{model}.{name} is a relation. Save the {instance}, then "
            f"await {instance}.{name}.add(*{name})"
        )
    spec = forward_spec(model_cls, name)
    refusal = (
        f"{model}.{name} is a relation. Pass the foreign-key "
        f"column's value, {spec.fk_column}={name}.{spec.target.__ferro_pk__}"
    )
    # Assigning on the instance is a fix only when the constructor can leave
    # the key out.
    if not model_cls.model_fields[spec.fk_column].is_required():
        refusal += f", or set {instance}.{name} = {name} on the instance"
    raise TypeError(refusal)


def _patch_fix(names: list[str]) -> str:
    """How `patch` takes values its body cannot carry: a mapping."""
    mapping = "{" + ", ".join(f"{name!r}: ..." for name in names) + "}"
    return f"Pass the values as a mapping, as patch({mapping})."


def _sent_values(
    body: BaseModel,
    by: str = "patch()",
    fix: Callable[[list[str]], str] = _patch_fix,
) -> dict[str, Any]:
    """The fields set on `body`, by field name, each as its own type reads it back.

    `patch` and `from_dto` both read a body here. `by` names the caller in
    a refusal, and `fix` writes the sentence that says how that caller takes
    the named values instead.

    The body is dumped by alias, the spelling a nested model reads back, and
    each top-level key is mapped back to the body's field name, so the body's
    own alias settings never decide which column a value goes to. A set field
    the dump leaves out is refused, never dropped.

    Raises:
        TypeError: The body has a `@model_serializer`, leaves a set field out
            of its dump, or holds a model no dump of which reads back; the
            message names the fix.
    """
    named = type(body).__name__
    set_names = sorted(body.model_fields_set)
    if type(body).__pydantic_decorators__.model_serializers:
        raise TypeError(
            f"{by} cannot read {named}: a @model_serializer shapes its dump as "
            f"a whole, so {by.removesuffix('()')} cannot read its fields one by one. "
            f"{fix(set_names)}"
        )
    for name in set_names:
        unread = _unreadable_field(getattr(body, name), set())
        if unread is not None:
            holder, field_name, sent_as, read_as = unread
            raise TypeError(
                f"{by} cannot read {named}.{name}: it holds a {holder}, whose "
                f"{field_name} is sent as {sent_as!r} and read as {read_as}, so no "
                f"dump of it reads back. {fix([name])}"
            )
    dumped = body.model_dump(include=set(set_names), round_trip=True, by_alias=True)
    fields = type(body).model_fields
    values = {}
    for name in set_names:
        field = fields.get(name)
        key = (field.serialization_alias or name) if field is not None else name
        if key not in dumped:
            then = fix([name])
            raise TypeError(
                f"{by} cannot read {named}.{name}: it was set on the body, and "
                f"the body leaves it out of its dump. Stop excluding {name} on "
                f"{named}, or {then[0].lower()}{then[1:]}"
            )
        values[name] = dumped[key]
    return values


def _unreadable_field(value: Any, seen: set[int]) -> tuple[str, str, str, str] | None:
    """The first model inside `value` whose dump by alias does not read back, if any.

    Returns its class name, the field, the key it is sent as and the keys it
    is read as. A field reads back when the key a dump by alias writes is
    one its validation accepts: its validation alias (or one of its
    choices), its alias, or its name when the model validates by name.
    """
    if id(value) in seen:
        return None
    seen.add(id(value))
    if isinstance(value, BaseModel):
        cls = type(value)
        config = cls.model_config
        by_name = bool(config.get("validate_by_name") or config.get("populate_by_name"))
        by_alias = config.get("validate_by_alias", True)
        for name, field in cls.model_fields.items():
            sent_as = field.serialization_alias or name
            read_as = _read_keys(name, field.validation_alias, by_name, by_alias)
            if sent_as not in read_as:
                shown = " or ".join(repr(key) for key in sorted(read_as)) or "nothing"
                return cls.__name__, name, sent_as, shown
        inner = list(value.__dict__.values())
    elif isinstance(value, Mapping):
        inner = list(value.values())
    elif isinstance(value, (list, tuple, set, frozenset)):
        inner = list(value)
    else:
        return None
    for item in inner:
        found = _unreadable_field(item, seen)
        if found is not None:
            return found
    return None


def _read_keys(name: str, alias: Any, by_name: bool, by_alias: bool) -> set[str]:
    """The top-level keys a model's validation reads a field from."""
    if alias is None:
        return {name}
    keys = {name} if by_name else set()
    if not by_alias:
        return keys
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
    for choice in choices:
        if isinstance(choice, str):
            keys.add(choice)
        elif isinstance(choice, AliasPath) and len(choice.path) == 1:
            keys.add(str(choice.path[0]))
    return keys


def _refuse_foreign_body(model_cls: type, body: object) -> None:
    """Refuse a body that is not one of `model_cls`'s write DTOs, naming what to pass.

    A generated DTO class names its model and its declaration in
    `__ferro_dto__`, and the model's own `__ferro_dtos__` holds that
    declaration's `Write`, `Read` or `Update`, so a body is accepted without
    resolving any declaration and no second record is kept. The text of
    what to pass is built only when a body is refused.
    """
    from .dto import FERRO_DTOS, Read, Update, Write

    declared = model_cls.__dict__.get(FERRO_DTOS)
    declared = declared if isinstance(declared, dict) else {}
    marker = getattr(type(body), "__ferro_dto__", None)
    is_dto = (
        isinstance(body, BaseModel) and isinstance(marker, tuple) and len(marker) == 2
    )
    owner, name = marker if is_dto else (None, None)
    wrapper = declared.get(name) if owner is model_cls else None
    if isinstance(wrapper, Write):
        return
    named = model_cls.__name__
    writes = [key for key, value in declared.items() if isinstance(value, Write)]
    choices = (
        " or ".join(writes)
        if writes
        else f"a write DTO, after declaring one in {named}.{FERRO_DTOS} and "
        "running `ferro dto sync`"
    )
    takes = f"{named}.from_dto() takes one of {named}'s write DTOs"
    shown = type(body).__name__
    if not is_dto:
        raise TypeError(
            f"{takes}, a class `ferro dto sync` writes, and {shown} is not one. "
            f"Pass {choices}, or build the row with {named}(...)."
        )
    if owner is not model_cls:
        owner_name = getattr(owner, "__name__", repr(owner))
        raise TypeError(
            f"{takes}, and {shown} is a DTO of {owner_name}. Pass {choices}, or "
            f"build that row with {owner_name}.from_dto(body)."
        )
    if isinstance(wrapper, Read):
        raise TypeError(
            f"{takes}, and {shown} is a read DTO, which carries a saved row out. "
            f"Pass {choices}."
        )
    if isinstance(wrapper, Update):
        from .relations import _snake

        row = _snake(named)
        raise TypeError(
            f"{takes}, and {shown} is an update DTO, which changes a saved row. "
            f"Apply it with {row}.patch(body) and save the row with save(only=...)."
        )
    raise TypeError(
        f"{takes}, and {shown} was written for {named}'s DTO {name!r}, which "
        f"{named} no longer declares. Run `ferro dto sync` and pass {choices}."
    )


def _refuse_patch_name(model_cls: type, name: str) -> None:
    """Refuse a name `patch()` may not write, naming its fix."""
    where = f"patch() cannot write {model_cls.__name__}.{name}"
    forward = model_cls.__ferro_relation_specs__
    if name in forward:
        raise TypeError(
            f"{where}, a relation. Send its foreign-key column, "
            f"{forward[name].fk_column}, instead."
        )
    if name in model_cls.__ferro_relations__:
        raise TypeError(
            f"{where}, a relation: patch sends columns only. "
            f"Drop {name!r} from the sent fields."
        )
    if name == model_cls.__ferro_pk__:
        raise TypeError(
            f"{where}, the primary key: patch never changes a row's key. "
            f"Drop {name!r} from the sent fields."
        )
    inputs = model_cls.__ferro_generated__.get(name)
    if inputs is not None:
        raise TypeError(
            f"{where}: it is a generated column the database computes from "
            f"{', '.join(sorted(inputs))}. Send those columns instead."
        )
    if name not in model_cls.model_fields:
        reason = (
            "it is retired in this release"
            if name in model_cls.__ferro_retired_names__
            else "the model has no such column"
        )
        raise TypeError(f"{where}: {reason}. Drop {name!r} from the sent fields.")
    if model_cls.model_fields[name].frozen:
        raise TypeError(
            f"{where}: it is a frozen field, which keeps the value the instance "
            f"was built with. Drop {name!r} from the sent fields."
        )
    if model_cls.model_config.get("frozen"):
        model = model_cls.__name__
        raise TypeError(
            f"{where}: {model} is a frozen model, whose instances never change. "
            f"Drop frozen=True from {model}'s model_config to patch its rows."
        )


def _field_eq(field_name: str, value: Any) -> Predicate[Any]:
    """Build a lambda predicate for dynamic field equality without operator style."""
    return lambda t, f=field_name, v=value: getattr(t, f) == v


async def _transaction_or_using(
    using: str | None, session: "Session | None"
) -> RouteHandle:
    from . import _ensure_rust_registration_synced_for_operation

    await _ensure_rust_registration_synced_for_operation()
    return resolve_operation_scope(using=using, session=session)


async def _instance_transaction_route(
    instance: object, using: str | None, session: "Session | None"
) -> tuple[RouteHandle, str]:
    """Resolve the route for an instance method (`save`/`delete`/`refresh`).

    Returns `(route, effective_connection)`. `effective_connection` is
    `route.connection_name` — always the real connection the instance's
    identity-map entry lives on, whether or not an ambient transaction is
    active (FF-D D3/D4 folded the old `identity_using`/`operation_using`
    split into the single resolved route).
    """
    origin = _instance_origin(instance)
    if using is not None and origin is not None and using != origin:
        raise ValueError("Instance is already bound to a different connection")

    # Origin is the instance's implicit route (FF-D D4): it participates in
    # session-conflict checks instead of silently bypassing the session.
    route = await _transaction_or_using(using or origin, session)
    return route, route.connection_name


def _instance_origin(instance: object) -> str | None:
    origin = getattr(instance, _FERRO_CONNECTION_ATTR, None)
    return origin if isinstance(origin, str) else None


def _set_instance_origin(instance: object, using: str | None) -> None:
    if using is not None:
        object.__setattr__(instance, _FERRO_CONNECTION_ATTR, using)


def evict_instance(
    model: "type[Model] | str",
    pk: str,
    *,
    using: str | None = None,
    session: "Session | None" = None,
) -> None:
    """Remove one instance from the session's identity map.

    Within a session, fetching a row you already hold returns the same
    object. After an eviction, the next fetch of that row builds a new
    instance and leaves the one you hold detached. A re-fetch already
    refreshes a held instance in place, so evict only when you want a second,
    separate object. See
    [Eviction](../concepts/identity-map.md#eviction).

    Args:
        model: The model class, or its name when the name is unambiguous.
        pk: The instance's primary key, as a string.
        using: The named connection whose map to evict from. Defaults to
            `None`, the session's connection.
        session: The session whose map to evict from. Defaults to `None`, the
            session opened by the enclosing `async with engines.session():`.

    Raises:
        RuntimeError: No session, `using=` or transaction gives the call a
            database route.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import evict_instance

        ada = await Author.get(1)
        evict_instance(Author, "1")
        fresh = await Author.get(1)
        assert fresh is not ada
        ```
    """
    # The instance methods call the core's evict with the route they already
    # resolved; this wrapper resolves it once here.
    from .registry import REGISTRY

    model_cls = REGISTRY.resolve_reference(model) if isinstance(model, str) else model
    route = resolve_operation_scope(using=using, session=session)
    _core_evict_instance(model_cls.__ferro_identity__, pk, route)


@asynccontextmanager
async def transaction(
    using: str | None = None,
    *,
    session: "Session | None" = None,
    immediate: bool = False,
):
    """Run the operations in the block in one database transaction.

    The transaction commits when the block exits and rolls back when it
    raises. A `transaction()` inside another one opens a savepoint. The
    yielded [`Transaction`][ferro.Transaction] handle runs raw SQL on the
    transaction's connection, for statements no model covers, such as
    setting a Postgres setting or taking an advisory lock. See
    [Transactions](../guide/transactions.md).

    Args:
        using: The named connection to open the transaction on. Defaults to
            `None`, the session's connection.
        session: The session to open the transaction in. Defaults to `None`,
            the session opened by the enclosing `async with engines.session():`.
        immediate: On SQLite, open with `BEGIN IMMEDIATE`, which takes the
            write lock at once, so a transaction that reads and then writes
            never fails with `SQLITE_BUSY` while upgrading its lock. Postgres
            and nested transactions ignore it. Defaults to `False`.

    Yields:
        tx (ferro.Transaction): A handle with `execute`, `fetch_all` and
            `fetch_one` for raw SQL on the transaction's connection.

    Raises:
        RuntimeError: No session, `using=` or transaction gives the call a
            database route.

    Examples:
        A failure inside the block rolls back every write in it:

        ```python {test=run prelude=reference}
        from ferro import transaction

        try:
            async with transaction():
                await Author.create(name="Mary Somerville", email="mary@example.com")
                raise RuntimeError("abandon the import")
        except RuntimeError:
            pass

        assert await Author.where(lambda author: author.name == "Mary Somerville").count() == 0
        ```

        The handle runs raw SQL in the same transaction:

        ```python {test=run prelude=reference}
        from ferro import transaction

        async with transaction() as tx:
            await Author.create(name="Mary Somerville", email="mary@example.com")
            row = await tx.fetch_one("SELECT count(*) AS total FROM author")

        assert row == {"total": 3}
        ```
    """
    from .raw import Transaction

    route = resolve_transaction_scope(using=using, session=session)
    tx_id = await begin_transaction(route, immediate)
    connection_name = transaction_connection_name(tx_id, session_id=route.session_id)
    child_route = route_for_transaction(connection_name, tx_id, route.session_id)
    token = _CURRENT_TRANSACTION.set(tx_id)
    connection_token = _CURRENT_TRANSACTION_CONNECTION.set(connection_name)
    try:
        yield Transaction(child_route)
        await commit_transaction(tx_id, session_id=route.session_id)
    except Exception:
        await rollback_transaction(tx_id, session_id=route.session_id)
        raise
    except BaseException as interruption:
        # Cancellation and KeyboardInterrupt skip `except Exception`; without
        # this the registry would keep the pinned connection forever. The
        # interruption is what the caller must see, so a failing rollback is
        # attached to it as ``__context__`` rather than replacing it.
        try:
            await rollback_transaction(tx_id, session_id=route.session_id)
        except BaseException as rollback_failure:
            rollback_failure.__context__ = None
            interruption.__context__ = rollback_failure
        raise
    finally:
        _CURRENT_TRANSACTION.reset(token)
        _CURRENT_TRANSACTION_CONNECTION.reset(connection_token)


def _hydrated_returning(cls: type["Model"], returned: dict[str, Any]) -> dict[str, Any]:
    """The values a write read back, converted as a fetch converts them.

    A fetch writes each column straight into the instance and wraps a
    non-null value through the class's hydration converter (a secret field
    in its `SecretStr` / `SecretBytes`); the values `RETURNING` reads back
    take the same converters, so a saved instance reads as a fetched one.
    """
    converted = dict(returned)
    for name, value in returned.items():
        entry = cls._hydration_converters.get(name)
        if entry is None or value is None:
            continue
        kind, convert = entry
        try:
            converted[name] = convert(value)
        except Exception as err:
            raise ValueError(
                f"Failed to hydrate {kind} field {cls.__name__}.{name}: {err}"
            ) from err
    return converted


class Model(BaseModel, CheckerGeneric[K], metaclass=ModelMetaclass):
    """The base class of every Ferro model: a Pydantic model backed by a table.

    A subclass declares its columns as annotated fields, and its table is
    created on [`connect`][ferro.connect] with `auto_migrate=True`. Every
    database call runs inside a session, opened with
    `async with engines.session():`, and the examples on this page run in
    one. See [Models and fields](../guide/models-and-fields.md) to declare a
    model and [Connections](../guide/connections.md#sessions) for
    sessions.

    A model declares table-wide constraints in class attributes:
    `__ferro_composite_uniques__` and `__ferro_composite_indexes__` (see
    [Composite uniques](../guide/models-and-fields.md#composite-uniques) and
    [Composite indexes](../guide/models-and-fields.md#composite-indexes)),
    `__ferro_checks__` (see
    [Table checks](../guide/models-and-fields.md#table-checks)) and
    `__ferro_rls__` (see [Using with Postgres RLS](../guide/row-level-security.md)).

    Examples:
        ```python {test=run prelude=reference}
        mary = await Author.create(name="Mary Somerville", email="mary@example.com")
        fetched = await Author.get(mary.id)
        assert fetched is mary
        ```

        Within a session, fetching a row you already hold returns the same
        object.
    """

    __ferro_composite_uniques__: ClassVar[tuple[tuple[str, ...], ...]] = ()
    __ferro_composite_indexes__: ClassVar[tuple[tuple[str, ...], ...]] = ()
    #: Table-level CHECK constraints (ADR-0012); an empty tuple is a no-op.
    __ferro_checks__: ClassVar[tuple["Check", ...]] = ()
    #: Row security declaration (PRD #406); ``None`` leaves the table unpoliced.
    __ferro_rls__: ClassVar["RowSecurity | None"] = None
    __ferro_columns__: ClassVar[dict[str, "ColumnSpec"]] = {}
    #: The single PK field name, derived once at the compile choke point
    #: alongside ``__ferro_columns__``; ``None`` for a PK-less model.
    __ferro_pk__: ClassVar[str | None] = None
    __ferro_relation_specs__: ClassVar[dict[str, "RelationSpec"]] = {}
    #: The key columns of those forward relations, published beside them.
    __ferro_relation_key_columns__: ClassVar[frozenset[str]] = frozenset()
    #: Reverse and many-to-many relation facts for existence tests (#314, ADR-0007),
    #: refreshed at the same compile choke point as ``__ferro_relation_specs__``.
    __ferro_reverse_specs__: ClassVar[dict[str, "ReverseSpec"]] = {}
    #: Retired columns (ADR-0053), refreshed at the same compile choke point:
    #: in the schema snapshot, never in ``__ferro_columns__``.
    __ferro_retired_columns__: ClassVar[dict[str, "ColumnSpec"]] = {}
    #: Every name a retired declaration took out of the model: its retired
    #: fields, foreign-key columns included.
    __ferro_retired_names__: ClassVar[frozenset[str]] = frozenset()
    #: Each generated column (ADR-0058) and the columns its expression reads,
    #: refreshed at the same compile choke point.
    __ferro_generated__: ClassVar[dict[str, frozenset[str]]] = {}
    _enum_fields: ClassVar[dict[str, type[Enum]]] = {}
    #: Field → ``(kind, convert)``: the conversion hydration applies to each
    #: non-null decoded value (an enum class, or a secret type's wrapper).
    _hydration_converters: ClassVar[dict[str, tuple[str, Callable[[Any], Any]]]] = {}

    pk: ClassVar[_Pk] = _Pk()
    """The value of a saved instance's primary key, typed as the key's own type and never `None`.

    Pass it where another model wants the key, with no `assert` first. A
    type checker reads the type from a field named `id`, or from the key
    type stated on the class, `class Article(Model[str])`; a key under
    another name with nothing stated reads as `Any`. See
    [Natural keys](../guide/models-and-fields.md#natural-keys).

    Raises:
        RuntimeError: The key is still `None`, so call `await instance.save()`
            first; or the model declares no primary key.

    Examples:
        ```python {test=run prelude=reference}
        mary = await Author.create(name="Mary Somerville", email="mary@example.com")
        post = Post(title="On the Connexion of the Physical Sciences", author_id=mary.pk)
        await post.save()
        assert post.author_id == mary.id
        ```
    """

    if TYPE_CHECKING:

        def __ferro_key__(self) -> K:
            # The stated key type, for the checker: it keeps the `id`
            # overloads of `pk` off a model that states one.
            ...

    else:

        def __class_getitem__(cls, key: Any) -> _Keyed:
            return _Keyed(cls, key if isinstance(key, tuple) else (key,))

    @classmethod
    def _reregister_ferro(cls) -> None:
        """Re-persist this model's SchemaIR envelope (e.g. after envelope eviction)."""
        from .ir.compiler import compile_model_schema_ir

        compile_model_schema_ir(cls.__ferro_identity__, cls)

    model_config = ConfigDict(
        from_attributes=True,
        use_attribute_docstrings=True,
        arbitrary_types_allowed=True,
        extra="forbid",
    )
    """Pydantic settings shared by every model; a subclass may extend them."""

    def __init__(self, **data: Any):
        """Build an instance in memory, without saving it.

        Args:
            **data: The field values. A forward relation is set through its
                foreign-key column, `team_id=team.id`, never by its own name.

        Raises:
            TypeError: A keyword names a retired field, a generated one or a
                forward relation.
            ValidationError: A keyword names no field, or a value does not
                validate.
        """
        retired = self.__class__.__ferro_retired_names__
        if retired and not retired.isdisjoint(data):
            name = min(retired.intersection(data))
            raise TypeError(
                f"{self.__class__.__name__}.{name} is retired in this release: the "
                f"model no longer reads or writes it; drop {name}= from "
                "the call"
            )
        generated = self.__class__.__ferro_generated__
        if generated and not generated.keys().isdisjoint(data):
            name = min(generated.keys() & data.keys())
            raise TypeError(
                f"{generated_refusal(self.__class__, name)}; drop {name}= from the call"
            )
        _refuse_relation_keywords(self.__class__, data)
        super().__init__(**data)

    if not TYPE_CHECKING:

        def __getattr__(self, item: str) -> Any:
            # Only a miss reaches here: a column an unloaded instance does not
            # hold (ADR-0063), or a retired field (ADR-0053), which is no
            # attribute, and the error says it is gone on purpose.
            if item == "pk":
                # The accessor refuses with an AttributeError, which lands
                # here: read it again, so its own message is the one raised.
                return Model.__dict__["pk"].__get__(self, type(self))
            if item in type(self).model_fields:
                _unloaded.require_loaded(self)
            if item in type(self).__ferro_retired_names__:
                raise AttributeError(
                    f"{type(self).__name__}.{item} is retired in this release: the "
                    "model no longer reads or writes it",
                    name=item,
                    obj=self,
                )
            return super().__getattr__(item)

        def __setattr__(self, name: str, value: Any) -> None:
            if name in type(self).model_fields:
                _unloaded.require_loaded(self)
            super().__setattr__(name, value)

        def __iter__(self) -> Any:
            # `dict(instance)` reads the fields through here, as model_dump does.
            _unloaded.require_loaded(self)
            return super().__iter__()

        def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            """Dump the instance's fields to a dict, as Pydantic's `model_dump` does.

            Args:
                *args: Pydantic's positional `model_dump` options.
                **kwargs: Pydantic's keyword `model_dump` options, such as
                    `mode="json"` or `exclude`.

            Returns:
                The field values by name.

            Raises:
                InstanceNotLoaded: The instance is unloaded; load it with
                    `.load()` first.
            """
            _unloaded.require_loaded(self)
            return super().model_dump(*args, **kwargs)

        def model_dump_json(self, *args: Any, **kwargs: Any) -> str:
            """Dump the instance's fields to JSON, as Pydantic's `model_dump_json` does.

            Args:
                *args: Pydantic's positional `model_dump_json` options.
                **kwargs: Pydantic's keyword `model_dump_json` options, such
                    as `indent` or `exclude`.

            Returns:
                The JSON text.

            Raises:
                InstanceNotLoaded: The instance is unloaded; load it with
                    `.load()` first.
            """
            _unloaded.require_loaded(self)
            return super().model_dump_json(*args, **kwargs)

        def model_copy(
            self, *, update: Mapping[str, Any] | None = None, deep: bool = False
        ) -> Self:
            """Copy the instance, as Pydantic's `model_copy` does.

            A cached relation the copy's foreign-key column no longer points at
            is dropped, so the copy reads the relation its own key names.

            Args:
                update: Field values to change in the copy. Defaults to `None`.
                deep: Copy the field values too. Defaults to `False`.

            Returns:
                The copy.

            Raises:
                InstanceNotLoaded: `update` names a column of an unloaded
                    instance; load it with `.load()` first.
                TypeError: `update` names a relation; set its foreign-key
                    column instead, as the constructor says.
            """
            if update:
                _refuse_relation_keywords(type(self), update)
                if not type(self).model_fields.keys().isdisjoint(update):
                    _unloaded.require_loaded(self)
            copied = super().model_copy(update=update, deep=deep)
            if update:
                prune_cached_relations(copied)
            return copied

    def __repr_args__(self) -> Any:
        if _unloaded.is_unloaded(self):
            return _unloaded.repr_args(self)
        return super().__repr_args__()

    async def save(
        self,
        *,
        using: str | None = None,
        session: "Session | None" = None,
        on_conflict: Literal["update"] | None = None,
        only: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
        exclude: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    ) -> None:
        """Write the instance to its row: insert it when new, update it otherwise.

        An instance you built and never saved is inserted. One fetched from
        the database, or saved before, updates its row by primary key, and
        `only=` or `exclude=` limit that update to some columns. For an
        update across many rows, use [`Query.update`][ferro.query.builder.Query.update].
        See [Saving: INSERT or UPDATE](../guide/mutations.md#saving-insert-or-update).

        Args:
            using: The named connection to write on. Defaults to `None`, the
                session's connection, or the one the instance was loaded from.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.
            on_conflict: `"update"` inserts the row or, when its primary key
                already exists, updates it, whether or not the instance was
                saved before. Defaults to `None`, a plain insert or update.
            only: On an update, the columns to write, as a set, list or
                tuple of field names. Defaults to `None`, every column.
            exclude: On an update, the columns not to write. Defaults to
                `None`; `exclude=set()` writes every column.

        Raises:
            InstanceNotLoaded: The instance is unloaded; load it with
                `.load()` first.
            UniqueViolationError: An insert repeats a primary key or unique
                value.
            ModelDoesNotExist: The row behind a saved instance no longer
                exists, or its primary key was changed in memory.
            TypeError: `only` or `exclude` is a bare string.
            ValueError: `on_conflict` is neither `None` nor `"update"`; `only`
                or `exclude` is given on an insert or with `on_conflict`, both
                are given, or one names an unknown field or a relation; or a
                saved instance has no primary key value.

        Note:
            The instance is not reloaded after a partial update, so a field
            left out of `only` keeps its value in memory even if the row
            differs. A copy made with `model_copy()` updates the same row as
            the original. An instance inserted in a transaction that rolled
            back still counts as saved, so its next `save()` raises
            `ModelDoesNotExist`.

        Examples:
            Saving a new instance inserts it:

            ```python {test=run prelude=reference}
            mary = Author(name="Mary Somerville", email="mary@example.com")
            await mary.save()
            assert mary.id == 3
            ```

            Saving a fetched instance with `only=` updates just those columns:

            ```python {test=run prelude=reference}
            post = await Post.get(2)
            post.views = 1000
            post.title = "Not written to the row"
            await post.save(only={"views"})

            rows = await Post.select("title", "views").where(lambda post: post.id == 2).all()
            assert rows[0].title == "The Education of a Computer"
            assert rows[0].views == 1000
            ```
        """
        _unloaded.require_loaded(self)
        if on_conflict not in (None, "update"):
            raise ValueError(
                f'on_conflict must be None or "update", got {on_conflict!r}'
            )
        if only is not None:
            normalize_save_columns(only, param="only")
        if exclude is not None:
            normalize_save_columns(exclude, param="exclude")
        if only is not None and exclude is not None:
            raise ValueError(
                "save() accepts only one write-set: only= or exclude=, not both."
            )
        if only is not None or exclude is not None:
            which = "only" if only is not None else "exclude"
            if on_conflict is not None or not _is_persisted(self):
                raise ValueError(
                    f"save({which}=...) is only valid on a persisted UPDATE "
                    "(on_conflict must be None). "
                    "Use Query.update() for set-oriented or expression writes."
                )
        route, identity_using = await _instance_transaction_route(self, using, session)
        secrets = deferred_secret_values(field_values([self]))
        returned: dict[str, Any] = {}
        if on_conflict == "update":
            returned = await save_record(
                self.__class__.__ferro_identity__,
                save_bind_payload(self),
                route,
                mode="upsert",
                secret_values=secrets,
            )
        elif _is_persisted(self):
            pk_field_name = self.__class__.__ferro_pk__
            pk_val = getattr(self, pk_field_name) if pk_field_name is not None else None
            if pk_val is None:
                raise ValueError(
                    f"Cannot UPDATE a persisted {self.__class__.__name__} "
                    "without a primary key value"
                )
            payload = save_bind_payload(self)
            if only is not None:
                payload = apply_save_only(self, payload, only)
            elif exclude is not None:
                payload = apply_save_exclude(self, payload, exclude)
            rows_affected, returned = await update_record(
                self.__class__.__ferro_identity__,
                payload,
                route,
                secret_values=secrets,
            )
            if rows_affected == 0:
                raise ModelDoesNotExist(self.__class__, pk_val)
        else:
            returned = await save_record(
                self.__class__.__ferro_identity__,
                save_bind_payload(self),
                route,
                mode="insert",
                secret_values=secrets,
            )

        returned = _hydrated_returning(self.__class__, returned)
        pk_val = None
        pk_field_name = self.__class__.__ferro_pk__
        new_id = returned.pop(pk_field_name, None) if pk_field_name else None

        if pk_field_name is not None:
            spec = self.__class__.__ferro_columns__[pk_field_name]
            if (
                spec.autoincrement
                and getattr(self, pk_field_name) is None
                and new_id is not None
            ):
                setattr(self, pk_field_name, new_id)
            pk_val = getattr(self, pk_field_name)
        # The generated columns hold what the database computed, written
        # straight to the instance and never marked as set by the caller. They
        # go in after the key: assigning the key clears every generated column
        # that reads it.
        self.__dict__.update(returned)

        if pk_val is not None:
            register_instance(
                self.__class__.__ferro_identity__,
                str(pk_val),
                self,
                route,
            )
            _set_instance_origin(self, identity_using)
        _set_persisted(self, True)

    async def delete(
        self, *, using: str | None = None, session: "Session | None" = None
    ) -> None:
        """Delete the instance's row.

        The instance stays in memory and counts as new again: saving it
        inserts a new row. An instance without a primary key value has no
        row, and the call does nothing.

        Args:
            using: The named connection to delete on. Defaults to `None`, the
                session's connection, or the one the instance was loaded from.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Raises:
            ValueError: `using` names a different connection from the one the
                instance was loaded from.

        Examples:
            ```python {test=run prelude=reference}
            post = await Post.get(2)
            await post.delete()
            assert await Post.get_or_none(2) is None
            ```
        """
        pk_field_name = self.__class__.__ferro_pk__
        pk_val = getattr(self, pk_field_name) if pk_field_name is not None else None
        route, _identity_using = await _instance_transaction_route(self, using, session)

        if pk_val is not None:
            name = self.__class__.__ferro_identity__
            query = Query(self.__class__, using=route.connection_name).where(
                _field_eq(pk_field_name, pk_val)
            )
            await query.delete()
            _core_evict_instance(name, str(pk_val), route)
            # The instance is transient again: a later save() re-INSERTs.
            _set_persisted(self, False)

    def patch(self, sent: Mapping[str, Any] | BaseModel) -> frozenset[str]:
        """Apply a partial update to the instance, each sent field validated once.

        Each sent field is validated once, in the model's field order, as an
        assignment is: its type, its constraints, the validators written in
        its type and its `@field_validator`s, with `info.data` holding the
        rest of the row (a later sent field reads as stored). Then the
        model's `@model_validator`s run once on the row the sent fields make
        with the stored ones. An unsent column is never validated, so a row
        saved before a rule was tightened is patchable when the patch leaves
        that column alone, and a column holding a retired enum label keeps
        it. A `@field_validator` on an unsent column does not run, as with
        Pydantic's own validated assignment: write a rule over two columns
        as a `@model_validator`. A value a validator derived, such as one
        column computed from another, is not recomputed for a column the
        patch does not send. The [DTOs guide](../guide/dtos.md#patching-a-row)
        shows each rule, and what a `mode="wrap"` or `mode="before"` model
        validator gets in a patch.

        On success the sent fields are set and the instance stays saved; on
        any refusal it is left as it was. Write the change with
        `await instance.save(only=sent)`; an empty result needs no save. The
        row is validated without calling `__init__`, as a fetched row is
        built, so an `__init__` the model overrides does not run.

        Args:
            sent: Column names mapped to their new values, or a Pydantic
                object, such as an update DTO, whose fields that were set are
                read as [`from_dto`][ferro.Model.from_dto] reads a write DTO:
                each value spelled as its own type reads it back, each key
                mapped back to the body's field name.

        Returns:
            The names sent, fit to pass as `save(only=...)`.

        Raises:
            InstanceNotLoaded: The instance is unloaded; load it with
                `.load()` first.
            TypeError: A sent name is a relation, the primary key, a
                generated column, a frozen field, a column of a frozen model
                or no column of the model, or a Pydantic object leaves a set
                field out of its dump or has a `@model_serializer`; the
                message names the field and the fix.
            ValidationError: A sent field, or a model validator over the row
                it makes, refuses the patch; every sent field refused is named
                with its own error.
            TypeError: The model's Pydantic schema has a layout `patch` cannot
                read, such as one a custom `__get_pydantic_core_schema__`
                wraps; the message names what it found.

        Examples:
            ```python {test=run prelude=reference}
            post = await Post.get(2)
            sent = post.patch({"views": 1000})
            await post.save(only=sent)

            assert sent == {"views"}
            assert (await Post.get(2)).views == 1000
            ```
        """
        _unloaded.require_loaded(self)
        model_cls = type(self)
        values = _sent_values(sent) if isinstance(sent, BaseModel) else dict(sent)
        for name in sorted(values):
            _refuse_patch_name(model_cls, name)
        if not values:
            return frozenset()
        stored = {
            name: self.__dict__[name]
            for name in model_cls.model_fields
            if name in self.__dict__
        }
        # A model validator sees a generated column the patch makes stale as
        # the instance will hold it: None until the save reads it back.
        for name, inputs in model_cls.__ferro_generated__.items():
            if name in stored and not inputs.isdisjoint(values):
                stored[name] = None
        validated = validate_patch(
            model_cls, stored, values, extra=self.__pydantic_extra__
        )
        # Set straight into the instance, so no assignment hook validates or
        # refuses one field against a row the rest of the patch has not reached.
        for name, value in validated.items():
            self.__dict__[name] = value
        self.__pydantic_fields_set__.update(values)
        clear_stale_generated(self, values)
        prune_cached_relations(self)
        return frozenset(values)

    @classmethod
    def from_dto(cls, body: BaseModel) -> Self:
        """Build an unsaved row from one of the model's own write DTOs.

        The body's set fields are read as `patch` reads a body: its
        round-trip dump, each value spelled as its own type reads it back
        and each key mapped back to the body's field name, whatever the
        DTO's alias settings. The model validates them as it validates any
        constructor input, every validator included; a field the client
        left out takes the model's default. Save the row with
        `await row.save()`. The [DTOs guide](../guide/dtos.md#write-dtos)
        shows a write DTO end to end.

        Args:
            body: A write DTO of this model, a class `ferro dto sync`
                writes from a `Write` in the model's `__ferro_dtos__`.

        Returns:
            A new instance, not yet saved, holding the body's values.

        Raises:
            TypeError: `body` is not one of the model's write DTOs (another
                model's DTO, a read or update DTO, or no generated DTO at
                all), or it holds a value no dump of it reads back; the
                message names what to pass instead.
            ValidationError: The model refuses the values.

        Examples:
            ```python {test=run prelude=reference}
            from pydantic import BaseModel

            from ferro import Field, Model, Write
            from ferro.dto import column, config


            class Lamp(Model):
                __ferro_dtos__ = {"LampWrite": Write(lambda lamp: (lamp.title,))}

                id: int | None = Field(default=None, primary_key=True)
                title: str = Field(max_length=40)


            # The class `ferro dto sync` writes for LampWrite.
            class LampWrite(BaseModel):
                model_config = config(Lamp, extra="forbid")
                __ferro_dto__ = (Lamp, "LampWrite")

                title: str = column(Lamp, "title")


            lamp = Lamp.from_dto(LampWrite(title="Desk"))
            assert (lamp.id, lamp.title) == (None, "Desk")
            ```
        """
        _refuse_foreign_body(cls, body)

        def build_instead(names: list[str]) -> str:
            given = ", ".join(f"{name}=..." for name in names)
            return f"Build the row from the values instead, as {cls.__name__}({given})."

        return cls(**_sent_values(body, f"{cls.__name__}.from_dto()", build_instead))

    @classmethod
    def dtos(cls) -> "dict[str, Dto]":
        """Return the DTOs the model declares in its own `__ferro_dtos__`.

        A subclass declares its own: it reads none of its parent's. See
        [`Read`][ferro.Read], [`Write`][ferro.Write] and
        [`Update`][ferro.Update] for what each kind may list.

        Returns:
            Each DTO by name, in declaration order, with its kind, its model
                and its columns in the lambda's order, each with the model's
                annotation and `FieldInfo`. Empty when the model declares none.

        Raises:
            TypeError: The declaration is malformed, or a DTO lists a column
                its kind may not carry; the message names the DTO, the column
                and the fix.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import Field, Model, Read, Write


            class Article(Model):
                __ferro_dtos__ = {
                    "ArticleRead": Read(lambda article: (article.id, article.title)),
                    "ArticleWrite": Write(lambda article: (article.title,)),
                }

                id: int | None = Field(default=None, primary_key=True)
                title: str


            dtos = Article.dtos()
            assert list(dtos) == ["ArticleRead", "ArticleWrite"]
            assert [column.name for column in dtos["ArticleRead"].columns] == ["id", "title"]
            assert Author.dtos() == {}
            ```
        """
        return resolve_dtos(cls)

    @classmethod
    async def all(
        cls, *, using: str | None = None, session: "Session | None" = None
    ) -> list[Self]:
        """Fetch every row of the model's table.

        Args:
            using: The named connection to read from. Defaults to `None`, the
                session's connection.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            One instance per row, in the order the database returns them.

        Examples:
            ```python {test=run prelude=reference}
            authors = await Author.all()
            assert sorted(author.name for author in authors) == ["Ada Lovelace", "Grace Hopper"]
            ```
        """
        return await Query(cls, using=using, session=session).all()

    @classmethod
    async def get(cls, pk: Any, *, session: "Session | None" = None) -> Self:
        """Fetch one record by primary key.

        Args:
            pk: The primary key value to look up.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            The record whose primary key is `pk`.

        Raises:
            ModelDoesNotExist: No row has that key. Use
                [`get_or_none`][ferro.Model.get_or_none] to get `None` instead.
            RuntimeError: The model declares no primary key.

        Examples:
            ```python {test=run prelude=reference}
            author = await Author.get(1)
            assert author.name == "Ada Lovelace"
            ```
        """
        instance = await cls.get_or_none(pk, session=session)
        if instance is None:
            raise ModelDoesNotExist(cls, pk)
        return instance

    @classmethod
    async def get_or_none(
        cls, pk: Any, *, session: "Session | None" = None
    ) -> Self | None:
        """Fetch one record by primary key, or `None` when no row has it.

        Args:
            pk: The primary key value to look up.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            The record whose primary key is `pk`, or `None`.

        Raises:
            RuntimeError: The model declares no primary key.

        Examples:
            ```python {test=run prelude=reference}
            assert await Author.get_or_none(99) is None
            ```
        """
        pk_field_name = cls.__ferro_pk__
        if pk_field_name is None:
            raise RuntimeError(f"Model {cls.__name__} does not define a primary key")

        return await cls.where(_field_eq(pk_field_name, pk), session=session).first()

    async def refresh(
        self, *, using: str | None = None, session: "Session | None" = None
    ) -> None:
        """Reload the instance's fields from its row, in place.

        A change made in memory and not saved is lost. See
        [`refresh()`](../guide/mutations.md#refresh).

        Args:
            using: The named connection to read from. Defaults to `None`, the
                session's connection, or the one the instance was loaded from.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Raises:
            ModelDoesNotExist: The row no longer exists.
            RuntimeError: The instance has no primary key value.

        Examples:
            ```python {test=run prelude=reference}
            post = await Post.get(1)
            post.views = 0
            await post.refresh()
            assert post.views == 1843
            ```
        """
        pk_field_name = self.__class__.__ferro_pk__
        pk_val = getattr(self, pk_field_name) if pk_field_name is not None else None

        if pk_val is None:
            raise RuntimeError("Cannot refresh a model without a primary key")

        name = self.__class__.__ferro_identity__
        route, identity_using = await _instance_transaction_route(self, using, session)

        # The session's object for this key is this instance, so the fetch
        # refreshes it in place, applying the refresh rule a fetch applies.
        register_instance(name, str(pk_val), self, route)
        query = Query(self.__class__, using=route.connection_name).where(
            _field_eq(pk_field_name, pk_val)
        )
        fresh_instance = await query.first()

        if fresh_instance is None:
            # A gone row leaves no complete instance behind for a relation to
            # read; an unloaded one stays the session's object for its key.
            if not _unloaded.is_unloaded(self):
                _core_evict_instance(name, str(pk_val), route)
            raise ModelDoesNotExist(self.__class__, pk_val)

        if fresh_instance is not self:
            # No identity map: copy the row in, then apply the same rule.
            _unloaded.fill(self, fresh_instance)
            prune_stale_relations(self)
        _set_instance_origin(self, identity_using)
        _set_persisted(self, True)

    async def load(self) -> Self:
        """Fill an unloaded instance from its row, in place, and return it.

        A forward relation nothing loaded reads as an unloaded instance that
        holds only its primary key. `load()` reads the row through the
        connection the instance came from and fills the same object, so every
        reference to it sees the row. On a complete instance it sends no
        statement. See
        [Loaded relations](../guide/queries.md#loading-relations-with-include).

        Returns:
            The instance itself, now complete.

        Raises:
            ModelDoesNotExist: The row no longer exists.

        Examples:
            ```python {test=run prelude=reference}
            async with engines.session():  # a session that holds no author yet
                post = await Post.get(1)
                author = await post.author.load()
                assert author is post.author
                assert author.name == "Ada Lovelace"
            ```
        """
        if _unloaded.is_unloaded(self):
            await self.refresh()
        return self

    @classmethod
    def where(
        cls, predicate: "Predicate[Self]", *, session: "Session | None" = None
    ) -> Query[Self]:
        """Start a query filtered by a lambda predicate.

        The lambda receives a stand-in for one row; comparing its fields
        builds the SQL condition. Name the parameter after the model, in
        lowercase. A field name the model does not declare raises when the
        query is built. See [Queries](../guide/queries.md#filtering-with-where).

        Args:
            predicate: A lambda that takes the row stand-in and returns a
                condition, such as `lambda post: post.views > 1000`.
            session: The session the query runs in. Defaults to `None`, the
                session opened by the enclosing `async with engines.session():`.

        Returns:
            A query over the matching rows; nothing runs until you await one
                of its methods, such as [`all`][ferro.query.builder.Query.all].

        Examples:
            ```python {test=run prelude=reference}
            popular = await Post.where(lambda post: post.views > 1000).all()
            assert [post.title for post in popular] == ["Notes on the Analytical Engine"]
            ```
        """
        return Query(cls, session=session).where(predicate)

    @overload
    @classmethod
    def select(cls, *, session: "Session | None" = None) -> Query[Self]: ...

    @overload
    @classmethod
    def select(
        cls, selector: "RowSelector[Self]", *, session: "Session | None" = None
    ) -> "ProjectedQuery[Self]": ...

    @overload
    @classmethod
    def select(
        cls, *columns: str, session: "Session | None" = None
    ) -> "ProjectedQuery[Self]": ...

    @classmethod
    def select(
        cls,
        *selectors: "RowSelector[Self] | str",
        session: "Session | None" = None,
    ) -> "Query[Self] | ProjectedQuery[Self]":
        """Start a query, of whole records or of some columns.

        With no argument, the query returns model instances. With a lambda
        that picks fields, or with column names, it returns
        [`Row`][ferro.query.Row] records holding only those columns. See
        [Selecting a column subset](../guide/queries.md#selecting-a-column-subset).

        Args:
            *selectors: Nothing; one lambda returning a field, a tuple of
                fields or a dict naming them; or column names as strings.
            session: The session the query runs in. Defaults to `None`, the
                session opened by the enclosing `async with engines.session():`.

        Returns:
            A [`Query`][ferro.query.builder.Query] with no selector, otherwise a
                [`ProjectedQuery`][ferro.query.builder.ProjectedQuery].

        Raises:
            AttributeError: A selector names a column the model does not have.
            TypeError: The selectors mix a lambda with column names, or are
                not a lambda or strings.
            ValueError: The selection is empty, two fields share an output
                name, or a string names a related column.

        Examples:
            ```python {test=run prelude=reference}
            rows = await Post.select(lambda post: (post.title, post.views)).order_by(lambda post: post.id).all()
            assert rows[0].title == "Notes on the Analytical Engine"
            assert rows[0].views == 1843
            ```
        """
        return Query(cls, session=session).select(*selectors)

    @classmethod
    def using(cls, name: str) -> "ModelConnection[Self]":
        """Run this model's operations on a named connection.

        Args:
            name: The connection's name, as given to `connect(..., name=...)`.

        Returns:
            An object with this model's `create`, `get`, `where` and other
                class methods, each running on `name`.

        Examples:
            ```python {test=run prelude=reference}
            from ferro import connect, engines

            await connect("sqlite::memory:", name="archive", auto_migrate=True)
            async with engines.session("archive"):
                await Author.using("archive").create(name="Mary Somerville", email="mary@example.com")
                archived = await Author.using("archive").all()

            assert [author.name for author in archived] == ["Mary Somerville"]
            ```
        """
        return ModelConnection(cls, name)

    @classmethod
    async def create(cls, *, session: "Session | None" = None, **fields: Any) -> Self:
        """Insert a new record and return it.

        `create` always inserts; use [`upsert`][ferro.Model.upsert] to update
        a row whose primary key exists.

        Args:
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.
            **fields: The field values. A forward relation is set through its
                foreign-key column, `team_id=team.id`, never by its own name.

        Returns:
            The saved instance, with a generated primary key filled in.

        Raises:
            TypeError: A keyword names a forward relation, or a retired or
                generated field.
            ValidationError: A keyword names no field, or a value does not
                validate.
            UniqueViolationError: A row with the same primary key or unique
                value exists.

        Examples:
            ```python {test=run prelude=reference}
            mary = await Author.create(name="Mary Somerville", email="mary@example.com")
            assert mary.id == 3
            ```
        """
        instance = cls(**fields)
        await instance.save(session=session)
        return instance

    @classmethod
    async def upsert(cls, *, session: "Session | None" = None, **fields: Any) -> Self:
        """Insert a record, or update the row that has its primary key.

        Without a primary key value, an auto-increment key has nothing to
        conflict on and the record is inserted.

        Args:
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.
            **fields: The field values, including the primary key.

        Returns:
            The saved instance.

        Examples:
            ```python {test=run prelude=reference}
            await Author.upsert(id=1, name="Ada King", email="ada@example.com")
            assert (await Author.get(1)).name == "Ada King"
            ```
        """
        instance = cls(**fields)
        await instance.save(session=session, on_conflict="update")
        return instance

    @classmethod
    async def bulk_create(
        cls,
        instances: list[Self],
        *,
        using: str | None = None,
        session: "Session | None" = None,
    ) -> int:
        """Insert many new records in one call.

        Every record is inserted or none is. Ferro splits a batch too large
        for one statement into several, inside the same all-or-nothing
        boundary. See
        [Creating rows](../guide/mutations.md#creating-rows).

        Args:
            instances: The instances to insert.
            using: The named connection to write on. Defaults to `None`, the
                session's connection.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.

        Returns:
            The number of rows inserted.

        Examples:
            ```python {test=run prelude=reference}
            inserted = await Author.bulk_create(
                [
                    Author(name="Mary Somerville", email="mary@example.com"),
                    Author(name="Hedy Lamarr", email="hedy@example.com"),
                ]
            )
            assert inserted == 2
            ```
        """
        if not instances:
            return 0
        data = [save_bind_payload(i) for i in instances]
        route = await _transaction_or_using(using, session)
        return await save_bulk_records(
            cls.__ferro_identity__,
            data,
            route,
            secret_values=deferred_secret_values(field_values(instances)),
        )

    @classmethod
    async def get_or_create(
        cls,
        defaults: dict[str, Any] | None = None,
        *,
        session: "Session | None" = None,
        **fields: Any,
    ) -> tuple[Self, bool]:
        """Fetch the first record whose fields match, or create it.

        Args:
            defaults: Extra field values used only when creating. Defaults to
                `None`.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.
            **fields: The values to match exactly, also used when creating.

        Returns:
            The record, and `True` when it was created or `False` when it
                was found.

        Examples:
            ```python {test=run prelude=reference}
            author, created = await Author.get_or_create(
                email="mary@example.com", defaults={"name": "Mary Somerville"}
            )
            assert created is True

            again, created = await Author.get_or_create(email="mary@example.com")
            assert created is False
            assert again is author
            ```
        """
        _refuse_relation_keywords(cls, fields.keys() | (defaults or {}).keys())
        query = Query(cls, session=session)
        for key, val in fields.items():
            query = query.where(_field_eq(key, val))

        instance = await query.first()
        if instance:
            return instance, False

        params = {**fields, **(defaults or {})}
        return await cls.create(session=session, **params), True

    @classmethod
    async def update_or_create(
        cls,
        defaults: dict[str, Any] | None = None,
        *,
        session: "Session | None" = None,
        **fields: Any,
    ) -> tuple[Self, bool]:
        """Update the first record whose fields match, or create it.

        Args:
            defaults: The field values to write, on the found record or the
                new one. Defaults to `None`.
            session: The session to run in. Defaults to `None`, the session
                opened by the enclosing `async with engines.session():`.
            **fields: The values to match exactly, also used when creating.

        Returns:
            The record, and `True` when it was created or `False` when it
                was updated.

        Examples:
            ```python {test=run prelude=reference}
            author, created = await Author.update_or_create(
                email="ada@example.com", defaults={"name": "Ada King"}
            )
            assert created is False
            assert author.name == "Ada King"
            ```
        """
        _refuse_relation_keywords(cls, fields.keys() | (defaults or {}).keys())
        query = Query(cls, session=session)
        for key, val in fields.items():
            query = query.where(_field_eq(key, val))

        instance = await query.first()
        if instance:
            for key, val in (defaults or {}).items():
                setattr(instance, key, val)
            await instance.save(session=session)
            return instance, False

        params = {**fields, **(defaults or {})}
        return await cls.create(session=session, **params), True


class ModelConnection[M: Model]:
    """A model's class methods bound to one named connection.

    [`Model.using`][ferro.Model.using] returns one. Each method behaves like
    the model's class method of the same name and runs on the bound
    connection.
    """

    def __init__(self, model_cls: type[M], connection_name: str) -> None:
        """Bind a model class to a connection.

        Args:
            model_cls: The model class.
            connection_name: The name of the connection to run on.
        """
        self.model_cls: type[M] = model_cls
        """The bound model class."""
        self._connection_name: str = connection_name

    async def create(self, **fields: Any) -> M:
        """Insert a new record on the connection and return it.

        Args:
            **fields: The field values.

        Returns:
            The saved instance.

        Raises:
            UniqueViolationError: A row with the same primary key or unique
                value exists.
        """
        instance = self.model_cls(**fields)
        await instance.save(using=self._connection_name)
        return instance

    async def upsert(self, **fields: Any) -> M:
        """Insert a record on the connection, or update the row with its primary key.

        Args:
            **fields: The field values, including the primary key.

        Returns:
            The saved instance.
        """
        instance = self.model_cls(**fields)
        await instance.save(using=self._connection_name, on_conflict="update")
        return instance

    async def all(self) -> list[M]:
        """Fetch every row of the model's table on the connection.

        Returns:
            One instance per row.
        """
        return await self.model_cls.all(using=self._connection_name)

    def select(self) -> Query[M]:
        """Start a query of whole records on the connection.

        Returns:
            A query over every row.
        """
        return Query(self.model_cls, using=self._connection_name)

    def where(self, predicate: "Predicate[M]") -> Query[M]:
        """Start a query on the connection, filtered by a lambda predicate.

        Args:
            predicate: A lambda that takes the row stand-in and returns a
                condition.

        Returns:
            A query over the matching rows.
        """
        return self.select().where(predicate)

    async def get(self, pk: Any) -> M:
        """Fetch one record by primary key on the connection.

        Args:
            pk: The primary key value to look up.

        Returns:
            The record whose primary key is `pk`.

        Raises:
            ModelDoesNotExist: No row has that key.
        """
        instance = await self.get_or_none(pk)
        if instance is None:
            raise ModelDoesNotExist(self.model_cls, pk)
        return instance

    async def get_or_none(self, pk: Any) -> M | None:
        """Fetch one record by primary key on the connection, or `None`.

        Args:
            pk: The primary key value to look up.

        Returns:
            The record whose primary key is `pk`, or `None`.

        Raises:
            RuntimeError: The model declares no primary key.
        """
        pk_field_name = self.model_cls.__ferro_pk__
        if pk_field_name is None:
            raise RuntimeError(
                f"Model {self.model_cls.__name__} does not define a primary key"
            )

        return await self.where(_field_eq(pk_field_name, pk)).first()

    async def bulk_create(self, instances: list[M]) -> int:
        """Insert many new records on the connection in one call.

        Args:
            instances: The instances to insert.

        Returns:
            The number of rows inserted.
        """
        return await self.model_cls.bulk_create(instances, using=self._connection_name)

    async def get_or_create(
        self, defaults: dict[str, Any] | None = None, **fields: Any
    ) -> tuple[M, bool]:
        """Fetch the first matching record on the connection, or create it.

        Args:
            defaults: Extra field values used only when creating. Defaults to
                `None`.
            **fields: The values to match exactly, also used when creating.

        Returns:
            The record, and whether it was created.
        """
        _refuse_relation_keywords(
            self.model_cls, fields.keys() | (defaults or {}).keys()
        )
        query = Query(self.model_cls, using=self._connection_name)
        for key, val in fields.items():
            query = query.where(_field_eq(key, val))

        instance = await query.first()
        if instance:
            return instance, False

        params = {**fields, **(defaults or {})}
        return await self.create(**params), True

    async def update_or_create(
        self, defaults: dict[str, Any] | None = None, **fields: Any
    ) -> tuple[M, bool]:
        """Update the first matching record on the connection, or create it.

        Args:
            defaults: The field values to write, on the found record or the
                new one. Defaults to `None`.
            **fields: The values to match exactly, also used when creating.

        Returns:
            The record, and whether it was created.
        """
        _refuse_relation_keywords(
            self.model_cls, fields.keys() | (defaults or {}).keys()
        )
        query = Query(self.model_cls, using=self._connection_name)
        for key, val in fields.items():
            query = query.where(_field_eq(key, val))

        instance = await query.first()
        if instance:
            for key, val in (defaults or {}).items():
                setattr(instance, key, val)
            await instance.save(using=self._connection_name)
            return instance, False

        params = {**fields, **(defaults or {})}
        return await self.create(**params), True
