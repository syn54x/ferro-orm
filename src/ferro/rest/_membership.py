"""Add and remove a member of one row's many-to-many relation, with no web framework in it.

A membership change is a change to the owner row, so it runs as the update
route does: in `transaction(immediate=True)`, under row locks. Both rows of
the pair are locked, the row of the model that declares the `ManyToMany`
first, so two changes of one pair queue on one row whichever side each
route is under, and the second finds the link the first wrote. Locking each
route's own owner first would let a change through the other side's router
hold the other row, and on Postgres each link insert would wait on the
other's lock.
"""

from collections.abc import Mapping
from typing import Any

from ferro._core import unloaded_instance
from ferro.base import ManyToManyRelation
from ferro.exceptions import ModelDoesNotExist
from ferro.models import _field_eq, transaction
from ferro.query.builder import Query
from ferro.rest._problems import not_found
from ferro.rest.resource import Resource, members_descriptor


async def _locked_members(
    owner: Resource[Any],
    relation: str,
    child: Resource[Any],
    owner_context: Mapping[str, Any],
    owner_pk: Any,
    child_context: Mapping[str, Any],
    child_pk: Any,
) -> Query[Any]:
    """The owner's members, once the owner and the child are locked, each under its scope.

    Run it inside `transaction(immediate=True)`.

    Raises:
        Problem: The not-found problem (404) for the owner, or else for the
            child, when no row its resource reaches has that key.
    """
    owner_model, child_model = owner.model, child.model
    members_descriptor(
        f"{relation} of {owner_model.__name__}", child_model, owner_model, relation
    )
    owner_rows = owner._reachable_rows(owner_context).where(
        _field_eq(owner_model.__ferro_pk__, owner_pk)
    )
    child_rows = child._reachable_rows(child_context).where(
        _field_eq(child_model.__ferro_pk__, child_pk)
    )
    declared_here = isinstance(
        owner_model.__ferro_relations__.get(relation), ManyToManyRelation
    )
    first, second = (
        (owner_rows, child_rows) if declared_here else (child_rows, owner_rows)
    )
    locked = [await first.for_update().first(), await second.for_update().first()]
    row, member = locked if declared_here else locked[::-1]
    if row is None:
        raise not_found(ModelDoesNotExist(owner_model, owner_pk))
    if member is None:
        raise not_found(ModelDoesNotExist(child_model, child_pk))
    return getattr(row, relation)


def _by_key(owner: Resource[Any], relation: str, child: Resource[Any], pk: Any) -> Any:
    """The child as an unloaded instance, its key alone: a link needs no more."""
    return unloaded_instance(child.model, pk, (owner.model.__name__, relation))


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
    """Link a child row to an owner row through a many-to-many relation, unless it already is.

    Args:
        owner: The resource of the model that holds the relation.
        relation: The relation's name on the owner's model, whose target is
            the child's model.
        child: The resource of the related model.
        owner_context: The request's values the owner resource reads.
        owner_pk: The owner row's primary key.
        child_context: The request's values the child resource reads.
        child_pk: The child row's primary key.

    Raises:
        Problem: The not-found problem (404), for an owner or a child no row
            its resource reaches has, before any link is written.
        TypeError: `relation` is not a many-to-many relation of the owner's
            model whose target is the child's model.
        RuntimeError: On SQLite, the call runs inside a transaction that was
            not opened with `transaction(immediate=True)`, naming it.
    """
    async with transaction(immediate=True):
        members = await _locked_members(
            owner, relation, child, owner_context, owner_pk, child_context, child_pk
        )
        key = child.model.__ferro_pk__
        if not await members.where(_field_eq(key, child_pk)).exists():
            await members.add(_by_key(owner, relation, child, child_pk))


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
    """Unlink a child row from an owner row's many-to-many relation, linked or not.

    Args:
        owner: The resource of the model that holds the relation.
        relation: The relation's name on the owner's model, whose target is
            the child's model.
        child: The resource of the related model.
        owner_context: The request's values the owner resource reads.
        owner_pk: The owner row's primary key.
        child_context: The request's values the child resource reads.
        child_pk: The child row's primary key.

    Raises:
        Problem: The not-found problem (404), for an owner or a child no row
            its resource reaches has, before any link is removed.
        TypeError: `relation` is not a many-to-many relation of the owner's
            model whose target is the child's model.
        RuntimeError: On SQLite, the call runs inside a transaction that was
            not opened with `transaction(immediate=True)`, naming it.
    """
    async with transaction(immediate=True):
        members = await _locked_members(
            owner, relation, child, owner_context, owner_pk, child_context, child_pk
        )
        await members.remove(_by_key(owner, relation, child, child_pk))
