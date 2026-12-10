"""Prototype for #1157: a read DTO's query over one owner's many-to-many members."""

from typing import Any


def members_query(reader: Any, owner: type, relation: str, owner_pk: Any) -> Any:
    """The reader's query, narrowed to the members of one owner row."""
    descriptor = getattr(owner, relation)
    assert descriptor.is_m2m
    return reader._query()._m2m(
        descriptor.join_table,
        descriptor.source_col,
        descriptor.target_col,
        owner_pk,
        label=f"{owner.__name__.lower()}.{relation}",
    )
