"""The model-change casebook (cases A–G) as before/after modelsets.

Each case is the pair of ``models.py`` bodies a generator test
(``tests/test_generate_*.py``, tickets #524–#536) migrates between, built
from those tests' own module-level helpers so the parity pins in
``tests/test_cross_emitter_parity.py`` exercise exactly the changes the
generator tests round-trip — never a second copy of a model.
"""

from __future__ import annotations

from dataclasses import dataclass

from tests import test_generate_backfill as backfill
from tests import test_generate_check_functions as check_functions
from tests import test_generate_columns as columns
from tests import test_generate_enum_removal as enum_removal
from tests import test_generate_enums as enums
from tests import test_generate_generated_columns as generated
from tests import test_generate_indexes as indexes
from tests import test_generate_postgres_staging as staging
from tests import test_generate_renames as renames
from tests import test_generate_retired as retired
from tests import test_generate_row_security as row_security
from tests import test_generate_sqlite_rebuild as sqlite_rebuild
from tests.test_migrate_new import AUTHOR, LIBRARY


@dataclass(frozen=True)
class Case:
    """One casebook change: ``before`` is migration ``0001``'s models,
    ``after`` the edit ``0002`` generates."""

    id: str
    before: str
    after: str
    hand_edit: tuple[tuple[str, str], ...] = ()
    """``(dialect, statement)`` pairs a pin runs on a database it built at
    ``before``, in order: what someone did by hand that no model declares
    (a foreign default, ADR-0027 as amended). The generated migrations
    never see it; every emitter that reads the live database does."""

    def edit_by_hand(self, dialect: str) -> list[str]:
        """The hand edit's statements on ``dialect``."""
        return [sql for on, sql in self.hand_edit if on == dialect]


_SHIPMENT = """

class EnmShipKind(StrEnum):
    POST = "post"
    COURIER = "courier"


class EnmShipment(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    kind: EnmShipKind
"""

_POST_DROPPED = """
class Status(StrEnum):
    DRAFT = "draft"
    LIVE = "live"


class Author(Model):
    id: Annotated[int | None, FerroField(primary_key=True)] = None
    name: Annotated[str, FerroField(unique=True)]
    status: Status = Status.DRAFT
"""

_CHECKED_MOOD = (
    columns.MOOD
    + AUTHOR
    + '    mood: Annotated[Mood | None, FerroField(db_type="text", db_check=True)]'
    + " = None\n"
)

_TEAM_FK = (
    columns.TEAM
    + '    members: Relation[list["Author"]] = Reverse("team_id")\n'
    + AUTHOR
    + columns.OPTIONAL_TEAM_ID
    + '    team: Relation[Team | None] = Forward("team_id")\n'
)

_STAGING_HEAD = staging.HEAD


CASES: tuple[Case, ...] = (
    # -- A: one column ------------------------------------------------------------
    Case("A1-optional-column", AUTHOR, columns.BIO),
    Case(
        "A1-optional-enum-column",
        AUTHOR,
        columns.MOOD + AUTHOR + "    mood: Mood | None = None\n",
    ),
    Case("A1-optional-checked-column", AUTHOR, _CHECKED_MOOD),
    Case(
        "A2-required-column-with-a-literal-default",
        AUTHOR,
        AUTHOR + '    tier: str = "free"\n',
    ),
    Case(
        "A2-foreign-default-on-the-before-side",
        columns.BIO,
        columns.BIO + "    subtitle: str | None = None\n",
        hand_edit=(
            ("postgres", 'ALTER TABLE "author" ALTER COLUMN "bio" SET DEFAULT \'\''),
            # SQLite sets no default in place: the column comes back with one.
            ("sqlite", 'ALTER TABLE "author" DROP COLUMN "bio"'),
            ("sqlite", 'ALTER TABLE "author" ADD COLUMN "bio" varchar DEFAULT \'\''),
        ),
    ),
    Case(
        "A2b-required-column-with-a-factory",
        backfill.HEAD,
        backfill.HEAD + "    token: UUID = Field(default_factory=uuid.uuid4)\n",
    ),
    Case(
        "A3-required-column-without-a-default",
        backfill.HEAD,
        backfill.HEAD + backfill.SLUG + backfill.NONEMPTY,
    ),
    Case("A4-drop-an-optional-column", columns.BIO, AUTHOR),
    Case("A4-drop-a-required-column", columns.NICKNAME, AUTHOR),
    Case("A4-drop-a-checked-column", _CHECKED_MOOD, AUTHOR),
    Case("A5-rename-a-column", renames.A5_BEFORE, renames.A5_AFTER),
    Case(
        "A5-rename-an-indexed-column",
        renames.INDEXED_BEFORE,
        renames.INDEXED_AFTER,
    ),
    Case(
        "A6-change-a-type",
        sqlite_rebuild.AGE_INT,
        sqlite_rebuild.AGE_TEXT,
    ),
    Case(
        "A6-retire-a-required-enum-column",
        retired.REQUIRED_MOOD,
        retired.RETIRED_MOOD,
    ),
    Case(
        "A6-delete-a-retired-enum-column",
        retired.RETIRED_MOOD,
        retired.MOOD_GONE,
    ),
    Case(
        "A7a-make-a-column-required",
        backfill.HEAD + backfill.OPTIONAL_SLUG,
        backfill.HEAD + backfill.REQUIRED_SLUG,
    ),
    Case(
        "A7b-make-a-column-optional",
        columns.NICKNAME,
        sqlite_rebuild.OPTIONAL_NICKNAME,
    ),
    Case(
        "A9-add-a-unique",
        _STAGING_HEAD + staging.EMAIL,
        _STAGING_HEAD + staging.UNIQUE_EMAIL,
    ),
    Case(
        "A9-drop-a-unique",
        _STAGING_HEAD + staging.UNIQUE_EMAIL,
        _STAGING_HEAD + staging.EMAIL,
    ),
    Case(
        "A10-add-a-table-check",
        _STAGING_HEAD + staging.EMAIL,
        _STAGING_HEAD + staging.EMAIL + staging.NONEMPTY,
    ),
    Case(
        "A10-change-a-table-check",
        sqlite_rebuild.checked("author.age > 0"),
        sqlite_rebuild.checked("author.age > 1"),
    ),
    Case(
        "A10-drop-a-table-check",
        sqlite_rebuild.checked("author.age > 0"),
        sqlite_rebuild.CHECKS + "    age: int | None = None\n",
    ),
    Case(
        "A10-drop-a-column-a-table-check-reads",
        sqlite_rebuild.checked("author.age > 0"),
        sqlite_rebuild.CHECKS,
    ),
    Case(
        "A11-redefine-an-index-under-a-cut-name",
        indexes.NARROW,
        indexes.WIDE,
    ),
    Case(
        "A11-redefine-an-index-under-a-joined-name",
        indexes.JOINED,
        indexes.REJOINED,
    ),
    Case(
        "A11-add-an-index-under-a-multi-byte-name",
        indexes.measurements(indexed=False),
        indexes.measurements(indexed=True),
    ),
    # -- B: whole models ----------------------------------------------------------
    Case(
        "B1-new-model-with-a-new-type",
        enums.models(refund=False),
        enums.models(refund=False) + _SHIPMENT,
    ),
    Case(
        "B1-new-model-reusing-a-type",
        enums.models(refund=False),
        enums.models(),
    ),
    Case("B1-new-model-with-a-unique", AUTHOR, AUTHOR + columns.TAG),
    Case(
        "B1-new-models-that-reference-each-other",
        AUTHOR,
        AUTHOR + columns.EACH_OTHER,
    ),
    Case("B2-drop-a-model", LIBRARY, _POST_DROPPED),
    Case(
        "B2-drop-models-that-reference-each-other",
        AUTHOR + columns.EACH_OTHER,
        AUTHOR,
    ),
    Case(
        "B3-rename-a-model",
        renames.b3("writer", "postgres"),
        renames.b3("author", "postgres"),
    ),
    Case(
        "B3-rename-a-join-table",
        renames.JOIN_TABLE_BEFORE,
        renames.JOIN_TABLE_AFTER,
    ),
    # -- C: foreign keys ----------------------------------------------------------
    Case("C1-add-an-optional-foreign-key", columns.TEAM + AUTHOR, _TEAM_FK),
    Case(
        "C1-add-a-required-foreign-key",
        backfill.TEAM + backfill.HEAD,
        backfill.TEAM + backfill.MEMBERS + backfill.HEAD + backfill.REQUIRED_TEAM,
    ),
    Case(
        "C2-drop-a-foreign-key-column",
        sqlite_rebuild.members("Team"),
        sqlite_rebuild.TEAM + sqlite_rebuild.CLUB + AUTHOR,
    ),
    Case(
        "C3-retarget-a-foreign-key",
        sqlite_rebuild.members("Team"),
        sqlite_rebuild.members("Club"),
    ),
    Case(
        "C4-drop-a-foreign-key-keep-its-column",
        indexes.LINKED,
        indexes.UNLINKED,
    ),
    # -- D: enums -----------------------------------------------------------------
    Case(
        "D1-add-a-label",
        enums.models(),
        enums.models(("paid", "canceled", "refunded")),
    ),
    # SQLite created the column `varchar(8)` and does not enforce that
    # length: the longer label changes no schema there (ADR-0034, #614).
    Case(
        "D1-add-a-label-longer-than-every-other",
        enums.models(),
        enums.models(("paid", "canceled", "chargedback")),
    ),
    Case(
        "D1-add-a-label-and-a-column-of-its-type",
        enums.models(),
        enums.models(
            ("paid", "canceled", "refunded"),
            extra="    previous: EnmOrderStatus | None = None\n",
        ),
    ),
    Case(
        "D2-remove-a-label",
        enum_removal.models(enum_removal.ALL),
        enum_removal.models(enum_removal.KEPT),
    ),
    Case(
        "D2-remove-a-label-of-a-column-with-a-model-default",
        enum_removal.models(enum_removal.ALL, default=enum_removal.PAID_DEFAULT),
        enum_removal.models(enum_removal.KEPT, default=enum_removal.PAID_DEFAULT),
    ),
    Case("D3-rename-a-label", enums.models(), enums.RENAMED),
    Case("D4-rename-an-enum-class", enums.models(), enums.models(cls="EnmOrderState")),
    # -- E: row security ----------------------------------------------------------
    Case(
        "E1-add-row-security",
        row_security.models(declared=False),
        row_security.models(),
    ),
    Case(
        "E2-change-a-row-policy",
        row_security.models(),
        row_security.models(setting="app.tenant_id"),
    ),
    Case(
        "E3-remove-row-security",
        row_security.models(),
        row_security.models(declared=False),
    ),
    Case(
        "E-add-a-second-row-policy",
        row_security.models(),
        row_security.models(
            row_security.TENANT.format(setting="app.tenant"), row_security.OWNER
        ),
    ),
    Case(
        "E4-new-tables-whose-policy-reads-the-other",
        row_security.models(),
        row_security.models() + row_security.READS_ANOTHER_TABLE,
    ),
    *(
        Case(name, row_security.models() + before, row_security.models() + after)
        for name, (before, after) in row_security.READS_A_CHANGED_COLUMN.items()
    ),
    # -- G: generated columns -----------------------------------------------------
    Case("G1-add-an-indexed-generated-column", generated.HEAD, generated.INDEXED),
    Case("G2-change-a-generated-expression", generated.INDEXED, generated.ABS),
    Case("G3-change-an-input-column-type", generated.INDEXED, generated.WIDE),
    Case(
        "G4-change-the-type-of-an-input-a-checked-column-reads",
        generated.CHECKED,
        generated.CHECKED_WIDE,
    ),
    Case(
        "G5-add-a-check-that-calls-fn",
        check_functions.HEAD,
        check_functions.LEDGER,
    ),
    Case(
        "G6-add-a-generated-column-with-its-input",
        generated.HEAD,
        generated.FEE,
    ),
    Case(
        "G6b-drop-a-generated-column-with-its-input",
        generated.INDEXED,
        generated.NO_AMOUNT,
    ),
    Case(
        "G7-change-a-generated-columns-own-type",
        generated.INDEXED,
        generated.OWN_WIDE,
    ),
    Case(
        "G8-replace-a-generated-column-a-row-policy-reads",
        generated.POLICED,
        generated.POLICED_WIDE,
    ),
    Case(
        "G9-retype-a-checked-column-and-change-its-check",
        generated.CHECKED_CODE,
        generated.CHECKED_CODE_TEXT,
    ),
    # -- F: several changes at once -----------------------------------------------
    Case(
        "F1-several-models-at-once",
        LIBRARY,
        LIBRARY.replace(
            "    status: Status = Status.DRAFT\n",
            "    status: Status = Status.DRAFT\n    bio: str | None = None\n",
        )
        + "    subtitle: str | None = None\n",
    ),
    Case(
        "F2-a-rename-and-a-type-change",
        renames.A5_BEFORE,
        renames.A5_AFTER.replace(
            'full_name: str = Field(index=True, renamed_from="name")',
            'full_name: str = Field(index=True, renamed_from="name", '
            'db_type="varchar(80)")',
        ),
    ),
    Case(
        "F3-a-type-change-and-a-new-index",
        sqlite_rebuild.AGE_INT,
        AUTHOR + "    age: Annotated[str | None, FerroField(index=True)] = None\n",
    ),
)
