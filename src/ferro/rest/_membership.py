"""Prototype for #1157: a read DTO's query over one owner's many-to-many members."""

from typing import Any


def members_query(reader: Any, owner: type, relation: str, owner_pk: Any) -> Any:
    """The reader's query, to be narrowed to the members of one owner row."""
    return reader._query()
