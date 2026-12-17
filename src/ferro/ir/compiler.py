"""SchemaIR compilation and fingerprint helpers for Phase 1.

This module compiles column specs (:class:`ferro.columns.ColumnSpec`) into
RFC-shaped SchemaIR envelopes and persists deterministic fingerprints for
individual models and full model sets.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .._core import (
    _ddl_check_constraint_name,
    _ddl_composite_index_name,
    _ddl_composite_unique_name,
    _ddl_fk_name,
    _ddl_single_index_name,
    _ddl_single_unique_name,
    _ddl_table_check_constraint_name,
)
from ..checks import TableCheckSpec, compile_table_checks
from ..generated import GeneratedColumnSpec, compile_generated_columns
from ..columns import (
    ColumnSpec,
    build_column_specs,
    build_relation_specs,
    build_reverse_specs,
    primary_key_field_name,
    retired_column_specs,
)
from ..composite_indexes import drop_overlap_with_uniques, normalized_composite_indexes
from ..composite_uniques import normalized_composite_uniques
from ..registry import REGISTRY, JoinTableBundle, ir_fingerprint
from ..rowsecurity import RowSecurity, _declared_row_security, compile_row_security

# Schema IR v4 adds the optional column key `generated`, a generated column's
# value expression (ADR-0058); v3 adds the optional envelope key `replaces`, a
# squash's witness (ADR-0056), which the compiler never writes; v2 records
# rename hints (`renamed_from`, ADR-0032). Every earlier snapshot keeps
# loading (ADR-0023).
_IR_VERSION = 4


@dataclass(frozen=True)
class RenameHints:
    """A model's declared rename hints (ADR-0032).

    ``table`` is ``__ferro_renamed_from__``; ``columns`` maps each column,
    a foreign-key column included, to the name it had before.
    """

    table: str | None = None
    columns: Mapping[str, str] = field(default_factory=dict)


def declared_rename_hints(model_cls: type[Any]) -> RenameHints:
    """Collect ``model_cls``'s rename hints from its declarations."""
    columns: dict[str, str] = {}
    for field_name, meta in (getattr(model_cls, "__ferro_fields__", {}) or {}).items():
        previous = getattr(meta, "renamed_from", None)
        if previous is not None:
            columns[field_name] = previous
    return RenameHints(
        table=getattr(model_cls, "__ferro_renamed_from__", None),
        columns=columns,
    )


def declared_default_factories(model_cls: type[Any]) -> dict[str, str]:
    """Each field's ``default_factory`` as ``module.qualname``.

    ``id: UUID = Field(default_factory=uuid.uuid4)`` gives
    ``{"id": "uuid.uuid4"}``. A factory never reaches DDL; a generated
    backfill pre-fills a standard-library one and names any other in its
    ``todo`` (#534).
    """
    factories: dict[str, str] = {}
    for name, info in (getattr(model_cls, "model_fields", None) or {}).items():
        factory = getattr(info, "default_factory", None)
        if factory is None or not callable(factory):
            continue
        factories[name] = _dotted_name(factory)
    return factories


def _dotted_name(factory: Any) -> str:
    """``uuid.uuid4``; ``datetime.datetime.now`` for a method bound to its
    class (a builtin one carries no ``__module__`` of its own)."""
    owner = getattr(factory, "__self__", None)
    if isinstance(owner, type):
        return f"{owner.__module__}.{owner.__qualname__}.{factory.__name__}"
    module = getattr(factory, "__module__", None) or "builtins"
    qualname = getattr(factory, "__qualname__", None) or type(factory).__qualname__
    return f"{module}.{qualname}"


# Test-only counter bumped at the single SchemaIR compile choke point (#245).
_SCHEMA_IR_COMPILE_COUNT_FOR_TEST = 0


def schema_ir_compile_count_for_test() -> int:
    """Return how many per-model SchemaIR compiles have run (test instrument)."""
    return _SCHEMA_IR_COMPILE_COUNT_FOR_TEST


def reset_schema_ir_compile_count_for_test() -> None:
    """Reset the compile counter (``clean_registry`` fixture)."""
    global _SCHEMA_IR_COMPILE_COUNT_FOR_TEST
    _SCHEMA_IR_COMPILE_COUNT_FOR_TEST = 0


def _column_ir_from_spec(spec: ColumnSpec) -> dict[str, Any]:
    """Render one ColumnSpec into the locked SchemaIR ``columns[]`` shape."""
    column_ir: dict[str, Any] = {
        "name": spec.name,
        "logical_type": spec.logical_type,
        "nullable": spec.nullable,
        "primary_key": spec.primary_key,
        "autoincrement": spec.autoincrement,
        "unique": spec.unique,
        "index": spec.index,
        "default": spec.default,
        "format": spec.format,
    }
    if spec.enum_values is not None:
        column_ir["enum_values"] = list(spec.enum_values)
    if spec.db_type_explicit:
        column_ir["db_type"] = spec.db_type
        column_ir["db_type_explicit"] = True
    if spec.enum_type_name:
        column_ir["enum_type_name"] = spec.enum_type_name
    renamed_labels = declared_renamed_labels(spec.enum_class)
    # Absent, not empty, when undeclared: every existing envelope stays
    # byte-identical (ADR-0032). The class rides along so a refusal names it.
    if renamed_labels and spec.enum_class is not None:
        column_ir["enum_renamed_labels"] = {
            "enum_class": spec.enum_class.__name__,
            "labels": renamed_labels,
        }
    retired_labels = declared_retired_labels(spec.enum_class)
    # Absent, not empty, when undeclared (byte-identical envelopes, ADR-0053).
    if retired_labels:
        column_ir["enum_retired_labels"] = sorted(retired_labels)
    return column_ir


def declared_retired_labels(enum_cls: type[Any] | None) -> frozenset[str]:
    """``enum_cls``'s retired labels (ADR-0053), as a frozenset of label strings.

    ``__ferro_retired_labels__ = frozenset({"canceled"})`` on a ``StrEnum``
    says this release stops writing ``canceled`` while the member, the
    database type and any check keep it. Each label must name a member's
    value; anything else fails here, at class definition.
    """
    declared = getattr(enum_cls, "__ferro_retired_labels__", None)
    if declared is None:
        return frozenset()
    name = getattr(enum_cls, "__name__", repr(enum_cls))
    if not isinstance(declared, (set, frozenset)) or not all(
        isinstance(label, str) for label in declared
    ):
        raise TypeError(
            f"{name}.__ferro_retired_labels__ must be a frozenset of label strings "
            f'(e.g. frozenset({{"canceled"}})); got {declared!r}'
        )
    members = [member.value for member in enum_cls]  # type: ignore[union-attr]
    unknown = sorted(label for label in declared if label not in members)
    if unknown:
        raise TypeError(
            f"{name}.__ferro_retired_labels__ names {unknown!r}, which is not a "
            f"member of {name} (members: {members!r}); retire a label the enum "
            "still declares, or delete the member and this declaration together "
            "to remove the label"
        )
    return frozenset(declared)


def declared_renamed_labels(enum_cls: type[Any] | None) -> dict[str, str]:
    """``enum_cls``'s label rename hints (ADR-0032), new label → old label.

    ``__ferro_renamed_labels__ = {"cancelled": "canceled"}`` on a ``StrEnum``
    says the label ``cancelled`` was called ``canceled`` before. Sorted by new
    label so the compiled envelope is deterministic. A declaration that is not
    a mapping of label strings fails here, at class definition.
    """
    declared = getattr(enum_cls, "__ferro_renamed_labels__", None)
    if declared is None:
        return {}
    if not isinstance(declared, Mapping) or not all(
        isinstance(new, str) and isinstance(old, str) for new, old in declared.items()
    ):
        name = getattr(enum_cls, "__name__", repr(enum_cls))
        raise TypeError(
            f"{name}.__ferro_renamed_labels__ must map each new label to the label it "
            f'was before, as strings (e.g. {{"cancelled": "canceled"}}); got {declared!r}'
        )
    return {new: declared[new] for new in sorted(declared)}


# Artifact names come from the single-source builders in ferro-ddl-lowering
# (via _core FFI) — including the 63-char truncation guards the old hand-rolled
# single-column helpers lacked. Do not re-implement name formats here
# (AGENTS.md § I-1; FF-B B3).


def _fk_name(table_name: str, col_name: str, to_table: str) -> str:
    """Canonical foreign-key constraint name (shared Rust builder)."""
    return _ddl_fk_name(table_name, col_name, to_table)


def _single_index_name(table_name: str, col_name: str) -> str:
    """Canonical single-column index name (shared Rust builder)."""
    return _ddl_single_index_name(table_name, col_name)


def _single_unique_name(table_name: str, col_name: str) -> str:
    """Canonical single-column unique name (shared Rust builder)."""
    return _ddl_single_unique_name(table_name, col_name)


def _composite_index_name(table_name: str, columns: list[str]) -> str:
    """Canonical composite index name (shared Rust builder)."""
    return _ddl_composite_index_name(table_name, columns)


def _composite_unique_name(table_name: str, columns: list[str]) -> str:
    """Canonical composite unique name (shared Rust builder)."""
    return _ddl_composite_unique_name(table_name, columns)


def _table_check_name(table_name: str, suffix: str) -> str:
    """Canonical table-check constraint name (shared Rust builder)."""
    return _ddl_table_check_constraint_name(table_name, suffix)


def _table_check_entries(
    model_name: str,
    table_name: str,
    table_checks: Sequence[TableCheckSpec],
    column_check_names: set[str],
) -> list[dict[str, Any]]:
    """Name each compiled table check and reject collisions.

    A ``db_check`` column already owns ``ck_<table>_<col>``; a table check that
    resolved to the same live name would silently shadow (or be shadowed by) it
    on one emitter, so it fails at class definition instead. Declaration order
    is preserved — the CREATE TABLE emitter renders the checks in IR order.
    """
    entries: list[dict[str, Any]] = []
    for spec in table_checks:
        name = _table_check_name(table_name, spec.suffix)
        if name in column_check_names:
            raise TypeError(
                f"{model_name}.__ferro_checks__ check {spec.suffix!r} resolves to the "
                f"constraint name {name!r}, which a Field(db_check=True) column "
                f"check on '{table_name}' already owns. Rename the table check's "
                "suffix."
            )
        entries.append({"name": name, "predicate": spec.predicate})
    return entries


def _group(columns: Sequence[str]) -> str:
    """A column, or a column group as the tuple it is declared as."""
    return columns[0] if len(columns) == 1 else repr(tuple(columns))


_Family = Sequence[tuple[str, tuple[str, ...], str]]
"""One family of a table's derived names: ``(name, what it covers, description)``."""


def _shared_name(families: Sequence[_Family]) -> tuple[str, str, str] | None:
    """The first name two artifacts of one family share, with both descriptions.

    Two entries share a name harmlessly only by covering the same thing, a
    column group declared both as a single index and a composite one.
    """
    for family in families:
        seen: dict[str, tuple[tuple[str, ...], str]] = {}
        for name, covers, description in family:
            first = seen.setdefault(name, (covers, description))
            if first[0] != covers:
                return name, first[1], description
    return None


def _foreign_key_family(foreign_keys: Sequence[Mapping[str, Any]]) -> _Family:
    """A table's foreign-key names as a family for `_shared_name`."""
    return [
        (fk["name"], (fk["column"],), f"the foreign key of {fk['column']}")
        for fk in foreign_keys
    ]


def shared_foreign_key_name(
    table_name: str, keys: Sequence[tuple[str, str]]
) -> str | None:
    """The name two of a table's foreign keys would share, or ``None``.

    The check the schema compile runs on the table's foreign keys, for a
    table not declared yet: a fix that writes a join table asks it before
    suggesting a name.

    Args:
        table_name: The table the keys would be on.
        keys: Each key's column and the table it points at.

    Returns:
        The derived ``fk_`` name two keys share, or ``None`` when they are apart.
    """
    family = _foreign_key_family(
        [
            {"column": column, "name": _fk_name(table_name, column, to_table)}
            for column, to_table in keys
        ]
    )
    shared = _shared_name([family])
    return None if shared is None else shared[0]


def _refuse_shared_names(
    model_name: str,
    table_name: str,
    families: Sequence[_Family],
    *,
    join_table: bool,
) -> None:
    """Refuse two artifacts of one table that derive one name.

    Raises:
        TypeError: Two entries of one family share a name (`_shared_name`),
            naming both, the name and the rename that fixes it.
    """
    shared = _shared_name(families)
    if shared is not None:
        name, first, second = shared
        clash = (
            f"{first} and {second} both derive the name {name!r}, "
            "and two indexes or constraints on one table cannot share a name"
        )
        if join_table:
            raise TypeError(
                f"The join table {table_name!r} of the ManyToMany declared with "
                f"through={table_name!r}: {clash}. Pass that ManyToMany a "
                f"shorter through=, with renamed_from={table_name!r} if the "
                "table already exists."
            )
        model = model_name.rsplit(".", 1)[-1]
        raise TypeError(
            f"{model} on table {table_name!r}: {clash}. Rename one of the "
            "fields (or table checks) involved, with Field(renamed_from=...) "
            "naming a field's old name; or, where the name was cut to "
            f"Postgres's 63-byte limit, give {model} a shorter __ferro_table__, "
            f"with __ferro_renamed_from__ = {table_name!r} naming the old table."
        )


def _refuse_index_names_shared_across_tables(models: Sequence[dict[str, Any]]) -> None:
    """Refuse two tables whose ``idx_`` or ``uq_`` names agree.

    An index name, a ``uq_`` unique's included, is one name across the whole
    schema on both databases, so the second table's index would never be built.

    Raises:
        TypeError: Two tables derive one index name, naming both, the name and
            the rename that fixes it.
    """
    owners: dict[str, dict[str, Any]] = {}
    join_tables = REGISTRY.join_tables()
    for model in models:
        for item in (*model["indexes"], *model["uniques"]):
            first = owners.setdefault(item["name"], model)
            if first["table_name"] == model["table_name"]:
                continue
            sides = []
            for owner in (first, model):
                if owner["model_name"] in join_tables:
                    sides.append(f"the join table {owner['table_name']!r}")
                else:
                    sides.append(
                        f"{owner['model_name'].rsplit('.', 1)[-1]} "
                        f"(table {owner['table_name']!r})"
                    )
            raise TypeError(
                f"{sides[0]} and {sides[1]} both derive the index name "
                f"{item['name']!r}, and an index name is shared by every table in "
                "the database. Give one of them another __ferro_table__ (a shorter "
                "one where the name was cut to Postgres's 63-byte limit), with "
                "__ferro_renamed_from__ naming the old table (for a join table, "
                "another through= on its ManyToMany, with renamed_from= naming the "
                "old table)."
            )


def _fk_target_column(
    model_name: str,
    spec: ColumnSpec,
    to_table: str,
    columns: Mapping[str, ColumnSpec],
) -> str:
    """The primary-key column a foreign key into ``to_table`` references.

    Read from the registered model that owns the table, the key a foreign-key
    column points at. A target not yet defined, or not yet compiled
    (its columns not yet published), gets ``id`` until the resolved second pass
    recompiles the envelope.

    Raises:
        DeclarationRefusal: The target is compiled and declares no primary
            key; the refusal is the one relation resolution raises for it,
            computed from ``columns``, every spec of the model compiling.
    """
    for model in REGISTRY.models().values():
        if getattr(model, "__ferro_table__", None) == to_table:
            pk = getattr(model, "__ferro_pk__", None)
            # A model's specs and key are published after its first compile
            # (a self-reference compiles before them); only a published,
            # keyless target is an error.
            if pk is None and getattr(model, "__ferro_columns__", None):
                # Imported here: the relations package imports this module.
                from ..relations import keyless_target_refusal

                owner = REGISTRY.models().get(model_name)
                raise keyless_target_refusal(
                    model_name.rsplit(".", 1)[-1], spec.name, model, columns, owner
                )
            return pk or "id"
    return "id"


def compile_schema_ir_payload(
    model_name: str,
    columns: Sequence[ColumnSpec],
    *,
    table_name: str | None = None,
    composite_uniques: Sequence[Sequence[str]] = (),
    composite_indexes: Sequence[Sequence[str]] = (),
    table_checks: Sequence[TableCheckSpec] = (),
    row_security: RowSecurity | None = None,
    rename_hints: RenameHints | None = None,
    default_factories: Mapping[str, str] | None = None,
    generated: Mapping[str, GeneratedColumnSpec] | None = None,
    join_table: bool = False,
) -> dict[str, Any]:
    """Compile column specs into a SchemaIR payload object (locked shape).

    Args:
        model_name: Registered model class name.
        columns: One ColumnSpec per column.
        table_name: Physical table name (defaults to ``model_name.lower()``).
        composite_uniques: Validated composite-unique column groups.
        composite_indexes: Validated composite-index column groups.
        table_checks: Compiled ``__ferro_checks__`` table checks, in declaration
            order (see :func:`ferro.checks.compile_table_checks`).
        row_security: The model's declared ``__ferro_rls__``, validated and
            lowered here against this pass's column IR (see
            :func:`ferro.rowsecurity.compile_row_security`).
        rename_hints: The model's declared rename hints, recorded as
            ``renamed_from`` on the model, its columns and its foreign keys.
        default_factories: Column name to its field's ``default_factory``
            (``uuid.uuid4``), recorded as ``default_factory`` on a column no
            server default stands in for (:func:`declared_default_factories`).
        generated: Column name to its compiled generated expression,
            recorded as ``generated`` on the column
            (:func:`ferro.generated.compile_generated_columns`).
        join_table: Whether this is a many-to-many's join table, whose name
            is its ``through=``; a refusal names that as the fix.

    Returns:
        A SchemaIR payload object ready to be wrapped in an IR envelope.

    Raises:
        TypeError: Two indexes, uniques, foreign keys or checks of the table
            derive one name.
    """
    resolved_table_name = table_name or model_name.lower()
    # Collapse same-named specs, last one wins — mirrors the historical
    # ``properties`` dict-literal merge (a self-referential M2M join table
    # derives an identical ``{table}_id`` name for both its source and target
    # foreign-key columns; the dict pipeline silently collapsed that duplicate
    # key, so specs must too, or the compiled table gains a duplicate column).
    deduped: dict[str, ColumnSpec] = {}
    for spec in columns:
        deduped[spec.name] = spec
    ordered = sorted(deduped.values(), key=lambda spec: spec.name)

    hints = rename_hints or RenameHints()
    column_entries = [_column_ir_from_spec(spec) for spec in ordered]
    # Rename hints ride as absent-not-null keys, so a model that declares none
    # keeps a byte-identical payload (ADR-0032).
    for entry in column_entries:
        previous = hints.columns.get(entry["name"])
        if previous is not None:
            entry["renamed_from"] = previous
        # Absent when undeclared, or when a server default already gives the
        # existing rows their value: every other envelope stays byte-identical.
        # A generated backfill reads it (#534).
        factory = (default_factories or {}).get(entry["name"])
        if factory is not None and entry["default"] is None:
            entry["default_factory"] = factory
        # Absent, not false, for a mapped column (ADR-0053): the flag rides
        # only on a retired one, so every other envelope stays byte-identical.
        if deduped[entry["name"]].retired:
            entry["retired"] = True
        # Absent for a plain column, so every other envelope stays
        # byte-identical (ADR-0058).
        spec_generated = (generated or {}).get(entry["name"])
        if spec_generated is not None:
            entry["generated"] = spec_generated.expression

    foreign_keys: list[dict[str, Any]] = []
    indexes: list[dict[str, Any]] = []
    uniques: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []

    for spec in ordered:
        if spec.foreign_key is not None and spec.foreign_key.to_table:
            fk_entry: dict[str, Any] = {
                "column": spec.name,
                "to_table": spec.foreign_key.to_table,
                "to_column": _fk_target_column(
                    model_name, spec, spec.foreign_key.to_table, deduped
                ),
                "on_delete": spec.foreign_key.on_delete,
                "name": _fk_name(
                    resolved_table_name, spec.name, spec.foreign_key.to_table
                ),
            }
            foreign_keys.append(fk_entry)
        if spec.index:
            indexes.append(
                {
                    "name": _single_index_name(resolved_table_name, spec.name),
                    "columns": [spec.name],
                    "unique": False,
                }
            )
        if spec.unique:
            uniques.append(
                {
                    "name": _single_unique_name(resolved_table_name, spec.name),
                    "columns": [spec.name],
                }
            )
        if spec.db_check and spec.enum_values:
            rendered: list[str] = []
            for value in spec.enum_values:
                if isinstance(value, bool):
                    rendered.append(str(value).lower())
                elif isinstance(value, (int, float)):
                    rendered.append(str(value))
                else:
                    escaped = str(value).replace("'", "''")
                    rendered.append(f"'{escaped}'")
            checks.append(
                {
                    "name": _ddl_check_constraint_name(resolved_table_name, spec.name),
                    "column": spec.name,
                    "values": rendered,
                }
            )

    for cols in composite_indexes:
        indexes.append(
            {
                "name": _composite_index_name(resolved_table_name, list(cols)),
                "columns": list(cols),
                "unique": False,
            }
        )
    for cols in composite_uniques:
        uniques.append(
            {
                "name": _composite_unique_name(resolved_table_name, list(cols)),
                "columns": list(cols),
            }
        )

    model_payload = {
        "model_name": model_name,
        "table_name": resolved_table_name,
        "columns": column_entries,
        "foreign_keys": sorted(
            foreign_keys,
            key=lambda item: (item["column"], item["to_table"], item["to_column"]),
        ),
        "indexes": sorted(indexes, key=lambda item: item["name"]),
        "uniques": sorted(uniques, key=lambda item: item["name"]),
        "checks": sorted(checks, key=lambda item: item["name"]),
    }
    # Absent, not empty, when no table checks are declared: the Rust IR skips
    # the field when empty, and every existing model's envelope (and therefore
    # its fingerprint) stays byte-identical.
    table_check_entries = _table_check_entries(
        model_name,
        resolved_table_name,
        table_checks,
        {item["name"] for item in checks},
    )
    _refuse_shared_names(
        model_name,
        resolved_table_name,
        [
            _foreign_key_family(foreign_keys),
            [
                (
                    index["name"],
                    tuple(index["columns"]),
                    f"the index on {_group(index['columns'])}",
                )
                for index in indexes
            ],
            [
                (
                    unique["name"],
                    tuple(unique["columns"]),
                    f"the unique on {_group(unique['columns'])}",
                )
                for unique in uniques
            ],
            [
                (check["name"], (check["column"],), f"the check on {check['column']}")
                for check in checks
            ]
            + [
                (entry["name"], ("", spec.suffix), f"the table check {spec.suffix!r}")
                for entry, spec in zip(table_check_entries, table_checks)
            ],
        ],
        join_table=join_table,
    )
    if table_check_entries:
        model_payload["table_checks"] = table_check_entries
    # Same absent-not-empty rule for the row-security declaration: a model
    # without ``__ferro_rls__`` keeps a byte-identical envelope and fingerprint.
    row_security_entry = compile_row_security(
        model_name,
        resolved_table_name,
        row_security,
        {entry["name"]: entry for entry in column_entries},
    )
    if row_security_entry is not None:
        model_payload["row_security"] = row_security_entry
    if hints.table is not None:
        model_payload["renamed_from"] = hints.table
    return {"dialect_agnostic": True, "models": [model_payload]}


def _persist_schema_ir_envelope(model_name: str, envelope: dict[str, Any]) -> None:
    """Store one model's compiled SchemaIR envelope and fingerprint.

    Routes through the Registry's envelope-write entrypoint so every per-model
    store mutation lives at the store-owning layer (#243); the fingerprint is
    derived from the envelope inside that entrypoint.
    """
    REGISTRY.persist_envelope(model_name, envelope)


def _compile_and_persist_model_envelope(
    model_name: str,
    columns: Sequence[ColumnSpec],
    *,
    table_name: str | None = None,
    composite_uniques: Sequence[Sequence[str]] = (),
    composite_indexes: Sequence[Sequence[str]] = (),
    table_checks: Sequence[TableCheckSpec] = (),
    row_security: RowSecurity | None = None,
    rename_hints: RenameHints | None = None,
    default_factories: Mapping[str, str] | None = None,
    generated: Mapping[str, GeneratedColumnSpec] | None = None,
    join_table: bool = False,
) -> dict[str, Any]:
    """Compile one model or join table to SchemaIR and persist its envelope.

    Single compile choke point for the test instrument and for every producer
    of per-model envelopes (#245).
    """
    global _SCHEMA_IR_COMPILE_COUNT_FOR_TEST
    _SCHEMA_IR_COMPILE_COUNT_FOR_TEST += 1
    payload = compile_schema_ir_payload(
        model_name,
        columns,
        table_name=table_name,
        composite_uniques=composite_uniques,
        composite_indexes=composite_indexes,
        table_checks=table_checks,
        row_security=row_security,
        rename_hints=rename_hints,
        default_factories=default_factories,
        generated=generated,
        join_table=join_table,
    )
    envelope = wrap_schema_ir(payload)
    _persist_schema_ir_envelope(model_name, envelope)
    return envelope


def register_model_with_ir(
    model_name: str,
    columns: Sequence[ColumnSpec],
    table_name: str,
    *,
    composite_uniques: Sequence[Sequence[str]] = (),
    composite_indexes: Sequence[Sequence[str]] = (),
    rename_hints: RenameHints | None = None,
) -> dict[str, Any]:
    """Compile SchemaIR once from column specs and persist the envelope.

    Single registration bundle for join tables and any other producer that
    already has fully-formed column specs in hand (#236). ``rename_hints`` is
    what a join table was called before its source or target table's rename
    (ADR-0032), derived by the code that names it.
    """
    return _compile_and_persist_model_envelope(
        model_name,
        columns,
        table_name=table_name,
        composite_uniques=composite_uniques,
        composite_indexes=composite_indexes,
        rename_hints=rename_hints,
        join_table=True,
    )


def wrap_schema_ir(payload: dict[str, Any]) -> dict[str, Any]:
    """Wrap a SchemaIR payload with the standard IR envelope fields."""
    return {
        "ir_kind": "schema",
        "ir_version": _IR_VERSION,
        "payload": payload,
    }


def compile_model_schema_ir(
    model_name: str, model_cls: type[Any], specs: dict[str, ColumnSpec] | None = None
) -> dict[str, Any]:
    """Build (or accept) specs for one model, refresh the class attr, register.

    The single recompile source: metaclass registration, relationship
    resolution's second pass, envelope re-registration, and the dirty
    recompile paths all come through here, so ``__ferro_columns__`` can never
    go stale relative to the persisted envelope.

    Args:
        model_name: Registry key / model class name.
        model_cls: Python model class to compile.
        specs: Optional prebuilt column specs — avoids a redundant
            ``build_column_specs`` pass when the caller just built it.

    Returns:
        The compiled SchemaIR envelope for ``model_cls``.
    """
    if specs is None:
        specs = build_column_specs(model_cls)
    # Retired columns (ADR-0053) stay in the schema: every table-level
    # declaration (composite index or unique, table check, row policy) that
    # names one compiles as declared, and the envelope carries it, flagged.
    # The class publishes the mapped columns only.
    retired = retired_column_specs(model_cls)
    schema_specs = {**specs, **retired}
    # Derive the PK fact (and run the at-most-one guard) before compile +
    # persist: a multi-PK model raises here, at class definition time, and
    # never persists an envelope or publishes specs.
    pk_field = primary_key_field_name(model_name, specs)
    column_names = frozenset(schema_specs)
    uniques = normalized_composite_uniques(model_cls, column_names)
    indexes = drop_overlap_with_uniques(
        normalized_composite_indexes(model_cls, column_names), uniques, model_name
    )
    # The forward relations this pass publishes, built before checks and
    # generated columns, which compile before anything is published.
    relation_specs = build_relation_specs(model_cls, specs)
    # Table checks compile against THIS pass's specs (never the class's
    # published ones), so a predicate can reference a foreign-key column at class
    # definition and the resolved second pass re-lowers against fresh specs.
    table_checks = compile_table_checks(
        model_cls, model_name, schema_specs, relation_specs
    )
    # Generated expressions lower beside them, against the same fresh specs.
    generated = compile_generated_columns(
        model_cls, model_name, schema_specs, relation_specs
    )
    # Row security lowers against the same fresh column IR for the same reason:
    # a shorthand policy's column type is validated on every compile pass, so a
    # declaration can never outlive the column it scopes on.
    row_security = _declared_row_security(model_cls)
    envelope = _compile_and_persist_model_envelope(
        model_name,
        tuple(schema_specs.values()),
        table_name=getattr(model_cls, "__ferro_table__", None),
        composite_uniques=uniques,
        composite_indexes=indexes,
        table_checks=table_checks,
        row_security=row_security,
        rename_hints=declared_rename_hints(model_cls),
        default_factories=declared_default_factories(model_cls),
        generated=generated,
    )
    # Publish specs onto the class only after compile + persist succeed, so a
    # composite-validation or persist failure leaves the prior specs in place
    # (never fresh specs with no matching persisted envelope). This is the
    # "``__ferro_columns__`` can never go stale relative to the envelope"
    # invariant, made atomic.
    model_cls.__ferro_columns__ = specs
    model_cls.__ferro_retired_columns__ = retired
    # Each generated column and the columns it reads: the write path drops
    # it, and assigning one of its inputs clears it (ADR-0058).
    model_cls.__ferro_generated__ = {
        name: spec.inputs for name, spec in generated.items()
    }
    # Same choke point caches the PK fact: every ``__ferro_columns__`` refresh
    # re-derives ``__ferro_pk__``, so it can never go stale relative to specs.
    model_cls.__ferro_pk__ = pk_field
    # Same choke point publishes relation-traversal facts (#268): every
    # ``__ferro_columns__`` refresh refreshes ``__ferro_relation_specs__`` too,
    # with the dict the checks above compiled against.
    model_cls.__ferro_relation_specs__ = relation_specs
    # Their key columns, so assigning one prunes a stale cached relation with
    # one set lookup; rebuilt with every spec dict, never left stale.
    model_cls.__ferro_relation_key_columns__ = frozenset(
        spec.fk_column for spec in relation_specs.values()
    )
    # And the reverse-relation facts (#314, ADR-0007): the same refresh keeps
    # ``__ferro_reverse_specs__`` in step, so existence tests resolve against
    # descriptors the moment relationship resolution recompiles this model.
    model_cls.__ferro_reverse_specs__ = build_reverse_specs(model_cls)
    return envelope


def _model_payload_from_envelope(name: str) -> dict[str, Any]:
    """Return one model's SchemaIR payload object from the envelope cache.

    The returned dict is a live reference into the Registry's envelope cache —
    the assembled modelset shares these payload objects. Treat them as
    read-only; in-place mutation corrupts the per-model cache and survives
    clean-path re-assembles indefinitely (#245).
    """
    envelope = REGISTRY.envelope(name)
    if envelope is None:
        raise RuntimeError(
            f"Missing SchemaIR envelope for '{name}'. "
            "Compile the model (or run relationship resolution) before assembling "
            "the modelset."
        )
    return envelope["payload"]["models"][0]


def _assemble_modelset_envelope() -> dict[str, Any]:
    """Stitch per-model envelopes into one sorted modelset envelope."""
    models: list[dict[str, Any]] = []
    for model_name in sorted(REGISTRY.models()):
        models.append(_model_payload_from_envelope(model_name))

    for table_name in sorted(REGISTRY.join_tables()):
        models.append(_model_payload_from_envelope(table_name))

    envelope = {
        "ir_kind": "schema",
        "ir_version": _IR_VERSION,
        "payload": {
            "dialect_agnostic": True,
            "models": models,
        },
    }

    _refuse_index_names_shared_across_tables(models)
    REGISTRY.set_modelset(envelope)
    return envelope


def _register_join_table_bundle(table_name: str, bundle: JoinTableBundle) -> None:
    register_model_with_ir(
        table_name,
        bundle.columns,
        table_name,
        composite_uniques=bundle.composite_uniques,
        composite_indexes=bundle.composite_indexes,
        rename_hints=bundle.rename_hints,
    )


def _recompile_missing_registry_envelopes() -> None:
    for model_name in REGISTRY.missing_envelope_names():
        model_cls = REGISTRY.models().get(model_name)
        if model_cls is not None:
            compile_model_schema_ir(model_name, model_cls)
            continue
        bundle = REGISTRY.join_tables().get(model_name)
        if bundle is not None:
            _register_join_table_bundle(model_name, bundle)


def _recompile_all_registered_envelopes() -> None:
    """Recompile every registered model and join-table envelope.

    Used when ``compile_registry_schema_ir()`` is invoked on a dirty registry
    without going through ``resolve_relationships()`` — direct callers (tests,
    Alembic-adjacent tooling) historically relied on compile-not-assemble here.
    The connect/reconnect clean path never hits this (#245).
    """
    for model_name, model_cls in sorted(REGISTRY.models().items()):
        compile_model_schema_ir(model_name, model_cls)
    for table_name, bundle in sorted(REGISTRY.join_tables().items()):
        _register_join_table_bundle(table_name, bundle)


def compile_registry_schema_ir() -> dict[str, Any]:
    """Assemble and persist a deterministic SchemaIR envelope for all models.

    Stitches already-compiled per-model envelopes from the Registry's envelope
    cache for every registered model and join table.
    On a dirty registry, recompiles envelopes first so direct callers that
    bypass ``resolve_relationships()`` still observe current registry state.
    After ``ensure_resolved_modelset()`` on the clean path, this is
    assemble-only (#245).

    Returns:
        The assembled model-set SchemaIR envelope, sorted by model name.
    """
    if REGISTRY.is_dirty():
        _recompile_all_registered_envelopes()
    else:
        _recompile_missing_registry_envelopes()
    return _assemble_modelset_envelope()


def schema_ir_fingerprint(ir_envelope: dict[str, Any]) -> str:
    """Return a deterministic SHA-256 fingerprint for a SchemaIR envelope."""
    return ir_fingerprint(ir_envelope)
