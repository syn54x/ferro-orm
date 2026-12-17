"""Two artifacts that derive one name are refused before any DDL.

Ferro names an index, unique, foreign key or check after its table and
columns and cuts a long name to Postgres's 63-byte limit, so two artifacts can
end up with one name:

```python
class Entry(Model):
    __ferro_table__ = "subscription_invoice_line_item_adjustment_history"
    id: int | None = Field(default=None, primary_key=True)
    billing_account_primary_id: int = Field(foreign_key=Account)
    billing_account_secondary_id: int = Field(foreign_key=Account)
# both keys: fk_subscription_invoice_line_item_adjustment_history_billing_fk
```

Postgres refuses the second constraint and both databases skip the second
index, so the class definition (or, for a join table or two tables, the
assembly of the model set) refuses it, naming the rename that fixes it.
"""

import sqlite3
from enum import StrEnum
from typing import ClassVar

import pytest

import ferro
from ferro import Field, ManyToMany, Model, Relation
from ferro._core import (
    _ddl_check_constraint_name,
    _ddl_composite_index_name,
    _ddl_fk_name,
    _ddl_single_index_name,
    _ddl_single_unique_name,
)

LONG_TABLE = "subscription_invoice_line_item_adjustment_history"
PRIMARY = "billing_account_primary_id"
SECONDARY = "billing_account_secondary_id"


class Kind(StrEnum):
    A = "a"
    B = "b"


def _account():
    class Account(Model):
        id: int | None = Field(default=None, primary_key=True)

    return Account


def _two_keys():
    account = _account()

    class Entry(Model):
        __ferro_table__ = LONG_TABLE
        id: int | None = Field(default=None, primary_key=True)
        billing_account_primary_id: int = Field(foreign_key=account)
        billing_account_secondary_id: int = Field(foreign_key=account)


def _two_indexes():
    class Entry(Model):
        __ferro_table__ = LONG_TABLE
        id: int | None = Field(default=None, primary_key=True)
        billing_account_primary_id: int = Field(index=True)
        billing_account_secondary_id: int = Field(index=True)


def _two_uniques():
    class Entry(Model):
        __ferro_table__ = LONG_TABLE
        id: int | None = Field(default=None, primary_key=True)
        billing_account_primary_id: int = Field(unique=True)
        billing_account_secondary_id: int = Field(unique=True)


def _two_checks():
    class Entry(Model):
        __ferro_table__ = LONG_TABLE
        id: int | None = Field(default=None, primary_key=True)
        billing_account_primary_id: Kind = Field(db_type="text", db_check=True)
        billing_account_secondary_id: Kind = Field(db_type="text", db_check=True)


@pytest.mark.parametrize(
    ("declare", "shared"),
    [
        (_two_keys, _ddl_fk_name(LONG_TABLE, PRIMARY, "account")),
        (_two_indexes, _ddl_single_index_name(LONG_TABLE, PRIMARY)),
        (_two_uniques, _ddl_single_unique_name(LONG_TABLE, PRIMARY)),
        (_two_checks, _ddl_check_constraint_name(LONG_TABLE, PRIMARY)),
    ],
    ids=["fk", "idx", "uq", "ck"],
)
def test_two_names_alike_on_one_table_are_refused_at_class_definition(
    clean_registry, declare, shared
):
    with pytest.raises(TypeError) as refused:
        declare()
    message = str(refused.value)
    for part in ("Entry", PRIMARY, SECONDARY, shared, "__ferro_table__"):
        assert part in message
    assert "__ferro_renamed_from__" in message
    assert "Field(renamed_from=" in message


def test_two_column_groups_joined_to_one_name_are_refused(clean_registry):
    with pytest.raises(TypeError) as refused:

        class Shipment(Model):
            id: int | None = Field(default=None, primary_key=True)
            order_id: int
            kind: str
            order: int
            id_kind: str

            __ferro_composite_indexes__: ClassVar[tuple[tuple[str, ...], ...]] = (
                ("order_id", "kind"),
                ("order", "id_kind"),
            )

    message = str(refused.value)
    shared = _ddl_composite_index_name("shipment", ["order_id", "kind"])
    for part in ("Shipment", "('order_id', 'kind')", "('order', 'id_kind')", shared):
        assert part in message
    assert "renamed_from=" in message


def _tables(path) -> set[str]:
    with sqlite3.connect(path) as db:
        return {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }


THROUGH = "post_tag_links_for_the_editorial_calendar_and_archive_pages"


@pytest.mark.asyncio
async def test_a_through_whose_two_keys_derive_one_name_refuses_connect(
    clean_registry, tmp_path
):
    class Tag(Model):
        id: int | None = Field(default=None, primary_key=True)

    class Post(Model):
        id: int | None = Field(default=None, primary_key=True)

        tags: Relation[list["Tag"]] = ManyToMany(through=THROUGH)

    path = tmp_path / "app.db"
    with pytest.raises(TypeError) as refused:
        await ferro.connect(f"sqlite:{path}?mode=rwc", auto_migrate=True)
    message = str(refused.value)
    for part in (
        f"through={THROUGH!r}",
        "renamed_from=",
        "post_id",
        "tag_id",
        _ddl_fk_name(THROUGH, "post_id", "post"),
    ):
        assert part in message
    assert _tables(path) == set()


ARCHIVE = "customer_subscription_invoice_line_adjustment_history_archive"


@pytest.mark.asyncio
async def test_two_tables_deriving_one_index_name_refuse_connect(
    clean_registry, tmp_path
):
    class ArchiveA(Model):
        __ferro_table__ = f"{ARCHIVE}_a"
        id: int | None = Field(default=None, primary_key=True)
        reference_code: str = Field(unique=True)

    class ArchiveB(Model):
        __ferro_table__ = f"{ARCHIVE}_b"
        id: int | None = Field(default=None, primary_key=True)
        reference_code: str = Field(unique=True)

    path = tmp_path / "app.db"
    with pytest.raises(TypeError) as refused:
        await ferro.connect(f"sqlite:{path}?mode=rwc", auto_migrate=True)
    message = str(refused.value)
    for part in (
        "ArchiveA",
        "ArchiveB",
        f"{ARCHIVE}_a",
        f"{ARCHIVE}_b",
        _ddl_single_unique_name(f"{ARCHIVE}_a", "reference_code"),
        "__ferro_table__",
        "__ferro_renamed_from__",
    ):
        assert part in message
    assert _tables(path) == set()
