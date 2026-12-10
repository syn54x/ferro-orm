"""Prototype (#1150): a framework-free resource serving page and get."""

from typing import Any

from ferro.rest._page import Page, decode_page_cursor, encode_page_cursor


class Resource:
    def __init__(self, model: Any, *, read: Any) -> None:
        self.model, self.read = model, read
        self.sort = (model.__ferro_pk__,)

    def _refuse_sqlite(self, using: str | None = None) -> None:
        from ferro._core import connection_backend

        if connection_backend(using) == "sqlite" and self.model.__ferro_rls__ is not None:
            name = self.model.__name__
            raise TypeError(
                f"{name} declares row security, which SQLite does not apply, and its "
                "resource has no scope. Declare scope= on the resource, or serve on Postgres."
            )

    async def page(self, context: Any, *, limit: int = 50, cursor: str | None = None) -> Page[Any]:
        query = self.read._query()
        for key in self.sort:
            query = query.order_by(key)
        if cursor is not None:
            query = query.after(decode_page_cursor(cursor, sort=self.sort, reader=self.read))
        rows = await query.limit(limit + 1).all()
        more = len(rows) > limit
        rows = rows[:limit]
        token = encode_page_cursor(self.sort, query.position_of(rows[-1])) if more else None
        return Page[self.read](items=rows, next_cursor=token)
