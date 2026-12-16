"""Prototype for #1085: update() validates each keyword as its field would, and binds what save() writes."""

import pytest
from pydantic import Base64Str, ValidationError, field_validator

from ferro import Field, Model, connect, engines
from ferro.raw import fetch_all

pytestmark = [pytest.mark.backend_matrix, pytest.mark.asyncio]


class UvPost(Model):
    id: int | None = Field(default=None, primary_key=True)
    views: int = 0
    title: str = Field(default="abc", min_length=3)
    body: Base64Str = "aGk="
    name: str = "x"

    @field_validator("name")
    @classmethod
    def lower(cls, value: str) -> str:
        return value.lower()


@pytest.mark.parametrize(
    "kwargs", [{"title": "x"}, {"views": "many"}, {"body": "hi"}], ids=["short", "int", "b64"]
)
async def test_update_refuses_what_the_field_refuses(db_url, kwargs):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvPost(id=1).save()
        with pytest.raises(ValidationError) as refused:
            await UvPost.where(lambda uv_post: uv_post.id == 1).update(**kwargs)
        assert [error["loc"] for error in refused.value.errors()] == [(next(iter(kwargs)),)]
        assert (await UvPost.get(1)).model_dump() == UvPost(id=1).model_dump()


async def test_update_binds_what_save_writes_for_the_validated_value(db_url):
    await connect(db_url, auto_migrate=True)
    async with engines.session():
        await UvPost(id=1).save()
        await UvPost.where(lambda uv_post: uv_post.id == 1).update(views="5", body="aGk=", name="ABC")
        rows = await fetch_all('SELECT views, body, name FROM "uvpost"')
        assert [dict(row) for row in rows] == [{"views": 5, "body": "aGk=", "name": "abc"}]
