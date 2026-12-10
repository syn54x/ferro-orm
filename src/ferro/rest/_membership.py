"""Prototype for #1157: add one member, idempotently, under concurrency."""

from typing import Any

from ferro import transaction


async def add_member(owner: Any, relation: str, owner_pk: Any, child: Any, child_pk: Any, *, pause: Any) -> None:
    """Link child_pk to owner_pk unless already linked."""
    async with transaction(immediate=True):
        owner_row = await owner.where(lambda row: row.id == owner_pk).for_update().first()
        member = await child.get(child_pk)
        members = getattr(owner_row, relation)
        linked = await members.where(lambda row: row.id == child_pk).exists()
        await pause()
        if not linked:
            await members.add(member)
