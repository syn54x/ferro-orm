import pytest
from pydantic import ConfigDict, PrivateAttr

import ferro
from ferro import Field, Forward, Model, Relation

pytestmark = pytest.mark.backend_matrix


INIT_CALLED_COUNT = 0


def _assert_pydantic_slots(
    row: Model,
    *,
    expected_fields: set[str],
    expected_extra: dict | None,
) -> None:
    assert row.__pydantic_fields_set__ == expected_fields
    assert row.__pydantic_extra__ == expected_extra
    assert row.__pydantic_private__ is None


@pytest.mark.asyncio
async def test_direct_injection_bypasses_init(db_url):
    """
    Test that Ferro's Direct Injection bypasses the Python __init__ method.
    """

    # Use a unique class name for this test to avoid registry issues
    class HydrationTestUser(Model):
        id: int = Field(default=None, primary_key=True)
        name: str

        def __init__(self, **data):
            super().__init__(**data)
            global INIT_CALLED_COUNT
            INIT_CALLED_COUNT += 1

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        # 1. Create a record normally (this WILL call __init__)
        global INIT_CALLED_COUNT
        INIT_CALLED_COUNT = 0
        user = HydrationTestUser(id=1, name="Direct Injector")
        await user.save()
        assert INIT_CALLED_COUNT == 1

    # 2. Reset engine to clear Identity Map (so we force a DB fetch)
    ferro.reset_engine()
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        # 3. Fetch the record
        INIT_CALLED_COUNT = 0
        fetched_user = await HydrationTestUser.get(1)

        assert fetched_user is not None
        assert fetched_user.name == "Direct Injector"

        # CRITICAL ASSERTION: If Direct Injection is working, __init__ was never called
        # by the Rust core when instantiating this object.
        assert INIT_CALLED_COUNT == 0


@pytest.mark.asyncio
async def test_hydrated_row_initializes_pydantic_slots(db_url):
    """Rust-hydrated instances must match __init__ for Pydantic slot attributes."""

    class SlotCheckUser(Model):
        id: int = Field(default=None, primary_key=True)
        name: str

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        created = SlotCheckUser(id=1, name="slot-check")
        await created.save()

    ferro.reset_engine()
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        row = await SlotCheckUser.get(1)
        assert row is not None
        _assert_pydantic_slots(
            row,
            expected_fields={"id", "name"},
            expected_extra=None,
        )
        assert dict(row)["name"] == "slot-check"
        copied = row.model_copy()
        assert copied.name == row.name
        assert dict(copied)["name"] == "slot-check"


@pytest.mark.asyncio
async def test_hydrated_extra_allow_starts_with_empty_extra_dict(db_url):
    """When extra='allow', __pydantic_extra__ is {} even when no unknown keys exist."""

    class ExtraAllowUser(Model):
        model_config = ConfigDict(extra="allow")

        id: int = Field(default=None, primary_key=True)
        name: str

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        created = ExtraAllowUser(id=1, name="ea")
        await created.save()

    ferro.reset_engine()
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        row = await ExtraAllowUser.get(1)
        assert row is not None
        _assert_pydantic_slots(
            row,
            expected_fields={"id", "name"},
            expected_extra={},
        )
        assert dict(row)["name"] == "ea"


@pytest.mark.asyncio
async def test_hydration_slots_match_across_get_all_and_first(db_url):
    class SlotPathUser(Model):
        id: int = Field(default=None, primary_key=True)
        name: str

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await SlotPathUser(id=1, name="one").save()

    ferro.reset_engine()
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        by_get = await SlotPathUser.get(1)
        by_all = (await SlotPathUser.all())[0]
        by_first = await SlotPathUser.where(lambda u: u.id == 1).first()
        assert by_get is not None
        assert by_first is not None

        for row in (by_get, by_all, by_first):
            _assert_pydantic_slots(
                row,
                expected_fields={"id", "name"},
                expected_extra=None,
            )
            assert row.name == "one"


@pytest.mark.asyncio
async def test_hydrated_extra_forbid_initializes_slots(db_url):
    class ExtraForbidUser(Model):
        model_config = ConfigDict(extra="forbid")

        id: int = Field(default=None, primary_key=True)
        name: str

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await ExtraForbidUser(id=1, name="ef").save()

    ferro.reset_engine()
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        row = await ExtraForbidUser.get(1)
        assert row is not None
        _assert_pydantic_slots(
            row,
            expected_fields={"id", "name"},
            expected_extra=None,
        )


def test_hydration_abi_guard_names_unknown_slot():
    """FF-G G1: a BaseModel slot the hydrator does not initialize must be a
    loud, actionable error naming the slot and the pydantic version."""
    from pydantic import BaseModel

    from ferro._core import _verify_hydration_abi_for_test

    class FakeBaseModel:
        __slots__ = (*BaseModel.__slots__, "__pydantic_future_slot__")

    with pytest.raises(RuntimeError) as excinfo:
        _verify_hydration_abi_for_test(FakeBaseModel)
    message = str(excinfo.value)
    assert "__pydantic_future_slot__" in message
    assert "pydantic" in message


def test_hydration_abi_guard_passes_real_basemodel():
    """The guard that runs at ferro._core import accepts the installed
    pydantic's real BaseModel (otherwise ferro would refuse to start)."""
    from pydantic import BaseModel

    from ferro._core import _verify_hydration_abi_for_test

    _verify_hydration_abi_for_test(BaseModel)  # must not raise


@pytest.mark.asyncio
async def test_hydration_holds_the_mapped_columns_only(db_url):
    """The root fetch names the registration's mapped columns, never ``*``
    (ADR-0053, the complete-instance invariant): a retired column the table
    still holds, and a column added by hand, never reach the instance, which
    is the one ``__init__`` builds from the same row."""
    from ferro import Field as FerroFieldOption
    from ferro.raw import execute

    class RetiredHydrationUser(Model):
        id: int = Field(default=None, primary_key=True)
        name: str
        bio: str | None = FerroFieldOption(retired=True)

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await execute("ALTER TABLE retiredhydrationuser ADD COLUMN extra varchar")
        await execute(
            "INSERT INTO retiredhydrationuser (id, name, bio, extra) "
            "VALUES (1, 'kept', 'old', 'by hand')"
        )

    ferro.reset_engine()
    await ferro.connect(db_url)
    async with ferro.engines.session():
        rows = [
            await RetiredHydrationUser.get(1),
            *(await RetiredHydrationUser.all()),
            await RetiredHydrationUser.where(lambda user: user.id == 1).first(),
        ]

    built = RetiredHydrationUser(id=1, name="kept")
    for row in rows:
        assert row is not None
        row_fields = {k: v for k, v in row.__dict__.items() if not k.startswith("__")}
        assert row_fields == built.__dict__ == {"id": 1, "name": "kept"}
        _assert_pydantic_slots(row, expected_fields={"id", "name"}, expected_extra=None)


@pytest.mark.asyncio
async def test_hydrated_instances_list_fields_in_declaration_order(db_url):
    """A loaded instance lists fields like a built one on every fetch path (I-2)."""
    from ferro import Forward, Relation, Reverse

    class OrderAuthor(Model):
        id: int | None = Field(default=None, primary_key=True)
        username: str
        email: str
        age: int
        posts: Relation[list["OrderPost"]] = Reverse("author_id")

    class OrderPost(Model):
        id: int | None = Field(default=None, primary_key=True)
        title: str
        author_id: int = Field(foreign_key=OrderAuthor)
        author: Relation[OrderAuthor] = Forward("author_id")
        body: str

    declared = ["id", "username", "email", "age"]
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        built = OrderAuthor(id=1, username="ada", email="a@x", age=30)
        await built.save()
        built_keys = list(built.__dict__)
        await OrderPost(id=1, title="t", author_id=built.id, body="b").save()

    async with ferro.engines.session():
        got = await OrderAuthor.get(1)
        assert list(got.model_dump()) == declared
        assert list(got.__dict__) == built_keys
        assert list(got.__dict__)[-2:] == [
            "__ferro_connection_name",
            "__ferro_persisted",
        ]
        assert got.__pydantic_fields_set__ == set(declared)

        found = await OrderAuthor.where(lambda author: author.age == 30).all()
        first = await OrderAuthor.where(lambda author: author.age == 30).first()
        for author in (*found, first):
            assert list(author.model_dump()) == declared

        post = (
            await OrderPost.where(lambda post: post.id == 1)
            .include(lambda post: post.author)
            .all()
        )[0]
        assert list(post.author.model_dump()) == declared
        assert list(post.__dict__)[:4] == list(OrderPost.model_fields)[:4]

        for member in await got.posts.all():
            assert list(member.model_dump()) == list(OrderPost.model_fields)


@pytest.mark.asyncio
async def test_identity_refresh_keeps_field_order(db_url):
    class OrderRefresh(Model):
        id: int | None = Field(default=None, primary_key=True)
        username: str
        age: int

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await OrderRefresh(id=1, username="u", age=3).save()
    async with ferro.engines.session():
        held = await OrderRefresh.get(1)
        before = list(held.__dict__)
        again = await OrderRefresh.get(1)
        assert again is held
        assert list(held.__dict__) == before
        assert list(held.model_dump()) == ["id", "username", "age"]


@pytest.mark.asyncio
async def test_hydration_order_with_fk_column_and_retired_field(db_url):
    """Dump keys follow model_fields with a foreign-key column and a retired field."""
    from ferro import Field as FerroFieldOption

    class OrderOwner(Model):
        id: int | None = Field(default=None, primary_key=True)

    class OrderRetired(Model):
        id: int | None = Field(default=None, primary_key=True)
        zeta: str
        owner_id: int = FerroFieldOption(foreign_key=OrderOwner)
        gone: str | None = FerroFieldOption(retired=True)
        alpha: str

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        owner = OrderOwner(id=1)
        await owner.save()
        built = OrderRetired(id=1, zeta="z", owner_id=owner.id, alpha="a")
        await built.save()
        built_dump = list(built.model_dump())
        built_keys = list(built.__dict__)
        assert "gone" not in built_dump
        assert "gone" not in built_keys

    async with ferro.engines.session():
        got = await OrderRetired.get(1)
        assert list(got.model_dump()) == built_dump
        assert list(got.__dict__) == built_keys
        assert "gone" not in got.model_dump()
        assert "gone" not in got.__dict__


def _declare_private_notes():
    """A `PrivateNote` with two private attributes and a `NotePin` pointing at it."""

    class PrivateNote(Model):
        id: int | None = Field(default=None, primary_key=True)
        body: str

        _cache: dict = PrivateAttr(default_factory=dict)
        _hits: int = PrivateAttr(default=0)

    class NotePin(Model):
        id: int | None = Field(default=None, primary_key=True)
        note_id: int = Field(foreign_key=PrivateNote)

        note: Relation[PrivateNote] = Forward("note_id")

    return PrivateNote, NotePin


@pytest.mark.asyncio
async def test_a_fetched_instance_holds_its_private_attribute_defaults(db_url):
    """A fetch fills `__pydantic_private__` with each default, as the constructor does."""
    PrivateNote, NotePin = _declare_private_notes()
    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await PrivateNote(id=1, body="x").save()
        await NotePin(id=1, note_id=1).save()
    built = PrivateNote(id=2, body="y").__pydantic_private__

    async with ferro.engines.session():
        by_get = await PrivateNote.get(1)
    async with ferro.engines.session():
        by_where = (await PrivateNote.where(lambda note: note.id == 1).all())[0]
    async with ferro.engines.session():
        pin = await NotePin.select().include(lambda pin: pin.note).first()
        by_include = pin.note

    assert built == {"_cache": {}, "_hits": 0}
    for fetched in (by_get, by_where, by_include):
        assert fetched.__pydantic_private__ == built
    assert by_get._cache is not by_where._cache


@pytest.mark.asyncio
async def test_a_fetch_runs_model_post_init_once_per_new_instance(db_url):
    """Each instance a fetch builds runs the hook; a refresh of a held one does not."""
    ran: list[str] = []

    class HookedNote(Model):
        id: int | None = Field(default=None, primary_key=True)
        body: str

        def model_post_init(self, context):
            ran.append(self.body)

    class HookedPin(Model):
        id: int | None = Field(default=None, primary_key=True)
        note_id: int = Field(foreign_key=HookedNote)

        note: Relation[HookedNote] = Forward("note_id")

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await HookedNote(id=1, body="x").save()
        await HookedNote(id=2, body="y").save()
        await HookedPin(id=1, note_id=1).save()
    ran.clear()

    async with ferro.engines.session():
        # Held in names: the identity map holds an instance only while
        # something else does.
        pins = await HookedPin.select().include(lambda pin: pin.note).all()
        assert ran == ["x"]
        notes = await HookedNote.select().order_by(lambda note: note.id).all()
        again = await HookedNote.select().order_by(lambda note: note.id).all()
        by_get = await HookedNote.get(1)

    assert ran == ["x", "y"]
    assert pins[0].note is notes[0] is again[0] is by_get


@pytest.mark.asyncio
async def test_an_exception_from_model_post_init_fails_the_fetch(db_url):
    armed = False

    class FailingNote(Model):
        id: int | None = Field(default=None, primary_key=True)
        body: str

        def model_post_init(self, context):
            if armed:
                raise ValueError("hook")

    await ferro.connect(db_url, auto_migrate=True)
    async with ferro.engines.session():
        await FailingNote(id=1, body="x").save()
    armed = True

    async with ferro.engines.session():
        with pytest.raises(ValueError, match="hook"):
            await FailingNote.get(1)
