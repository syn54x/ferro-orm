"""Add and remove a member of one row's many-to-many relation, with no web framework in it."""

from collections.abc import Mapping
from typing import Any

from ferro.rest.resource import Resource


async def add_member(
    owner: Resource[Any],
    relation: str,
    child: Resource[Any],
    *,
    owner_context: Mapping[str, Any],
    owner_pk: Any,
    child_context: Mapping[str, Any],
    child_pk: Any,
) -> None:
    raise NotImplementedError


async def remove_member(
    owner: Resource[Any],
    relation: str,
    child: Resource[Any],
    *,
    owner_context: Mapping[str, Any],
    owner_pk: Any,
    child_context: Mapping[str, Any],
    child_pk: Any,
) -> None:
    raise NotImplementedError
