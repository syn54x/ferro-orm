"""The docs checks: one-letter query lambdas, query methods called on a model
class, error checks that cannot fail, retired relation terms and columns
declared before relations."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests._docs_checks import (
    _PYTHON_NAMES,
    Violation,
    awaited_relations,
    columns_before_relations,
    lambda_param_violations,
    query_methods_on_the_class,
    query_methods_taking_callables,
    retired_terms,
    retired_vocabulary,
    unfailing_error_checks,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


def test_two_letter_lambda_parameter_passes(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "ok.py",
        """
        authors = Author.where(lambda author: author.id == 1)
        """,
    )
    assert lambda_param_violations(path) == []


def test_one_letter_lambda_parameter_fails_with_its_line(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "bad.py",
        """
        import ferro

        authors = Author.where(lambda a: a.id == 1)
        """,
    )
    assert lambda_param_violations(path) == [
        Violation(
            path,
            3,
            "lambda passed to where() takes one-letter parameter 'a'; "
            "name it after the model in lowercase singular",
        )
    ]


def test_lambda_passed_to_sorted_is_ignored(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "sorted.py",
        """
        names = sorted(rows, key=lambda r: r.name)
        rows.sort(key=lambda r: r.name)
        """,
    )
    assert lambda_param_violations(path) == []


def test_parameters_captured_by_default_are_not_query_parameters(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path,
        "capture.py",
        """
        Post.where(lambda post, f=field, v=value: getattr(post, f) == v)
        Post.where(lambda p, f=field: getattr(p, f))
        """,
    )
    assert [(v.line, "'p'" in v.message) for v in lambda_param_violations(path)] == [
        (2, True)
    ]


def test_every_named_query_method_is_checked(tmp_path: Path) -> None:
    methods = query_methods_taking_callables()
    # Derived from the Query and Model signatures, plus the names the
    # docs use on aggregate projections.
    assert {
        "where",
        "select",
        "order_by",
        "include",
        "join",
        "left_join",
        "update",
        "exists",
        "count",
        "aggregate",
        "group_by",
        "after",
        "before",
    } <= methods
    lines = "\n".join(f"q.{name}(lambda x: x.id)" for name in sorted(methods))
    path = _write(tmp_path, "all.py", lines + "\n")
    assert [v.line for v in lambda_param_violations(path)] == list(
        range(1, len(methods) + 1)
    )


def test_markdown_fences_are_checked_at_their_page_line(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "page.md",
        """
        # Page

        === "Tab"

            ```python
            posts = await Post.where(lambda p: p.published).all()
            ```

        ```text
        Post.where(lambda p: p.published)
        ```
        """,
    )
    assert [(v.line, "'p'" in v.message) for v in lambda_param_violations(path)] == [
        (6, True)
    ]


def test_docstring_fences_are_checked_at_their_file_line(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "module.py",
        '''
        """A module.

        ```python
        posts = await Post.where(lambda post: post.published).all()
        ```
        """


        def helper():
            """Return the published posts.

            Examples:
                ```python
                posts = await Post.where(lambda p: p.published).all()
                ```
            """
        ''',
    )
    assert [v.line for v in lambda_param_violations(path)] == [14]


def test_except_that_asserts_without_else_is_reported(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "errors.py",
        """
        try:
            Post.where(lambda post: post.views.sum() > 100)
        except TypeError as exc:
            assert "having()" in str(exc)
        """,
    )
    assert unfailing_error_checks(path) == [
        Violation(
            path,
            1,
            "try/except asserts on the error but has no else that raises, "
            "so it passes when the error stops happening; add "
            'else: raise AssertionError("expected TypeError")',
        )
    ]


def test_except_that_asserts_with_raising_else_is_not_reported(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path,
        "errors.py",
        """
        try:
            Post.where(lambda post: post.views.sum() > 100)
        except TypeError as exc:
            assert "having()" in str(exc)
        else:
            raise AssertionError("expected TypeError")
        """,
    )
    assert unfailing_error_checks(path) == []


def test_except_without_assert_is_not_an_error_check(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "cleanup.py",
        """
        try:
            import tomllib
        except ImportError:
            tomllib = None
        """,
    )
    assert unfailing_error_checks(path) == []


def test_cli_lists_violations_and_exits_1(tmp_path: Path) -> None:
    _write(tmp_path, "good.py", "Post.where(lambda post: post.id)\n")
    bad = _write(tmp_path, "bad.py", "Post.where(lambda p: p.id)\n")
    result = subprocess.run(
        [sys.executable, "-m", "tests._docs_checks", str(tmp_path)],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    assert result.returncode == 1, result.stderr
    assert result.stdout.splitlines() == [
        f"{bad}:1: lambda passed to where() takes one-letter parameter 'p'; "
        "name it after the model in lowercase singular"
    ]


def test_cli_exits_0_when_clean(tmp_path: Path) -> None:
    good = _write(tmp_path, "good.py", "Post.where(lambda post: post.id)\n")
    result = subprocess.run(
        [sys.executable, "-m", "tests._docs_checks", str(good)],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    assert (result.returncode, result.stdout) == (0, ""), result.stderr


# -- retired vocabulary -------------------------------------------------------------


def _lint(*paths: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "tests._docs_checks", *map(str, paths)],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )


def test_shadow_column_in_prose_fails_naming_its_replacement(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        Ferro adds the shadow column for you.
        """,
    )
    result = _lint(page)
    assert result.returncode == 1, result.stderr
    assert result.stdout.splitlines() == [
        f'{page}:3: "shadow column" is retired; write "foreign-key column"'
    ]


def _retired_messages(path: Path) -> list[tuple[int, str]]:
    return [
        (violation.line, violation.message) for violation in retired_vocabulary(path)
    ]


FOREIGN_KEY_RETIRED = (
    '"ForeignKey(" is retired; write "Field(foreign_key=...) and Forward("<column>")"'
)
RELATED_NAME_RETIRED = (
    '"related_name=" is retired; write "the column name in Forward, Reverse or '
    'ManyToMany(through=...)"'
)
BACKREF_RETIRED = '"BackRef(" is retired; write "Reverse("<column>")"'


def test_a_fence_declaring_the_old_forward_relation_names_both_terms(
    tmp_path: Path,
) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        ```python
        class Post(Model):
            author: Annotated[Author, ForeignKey(related_name="posts")]
        ```
        """,
    )
    assert _retired_messages(page) == [
        (5, FOREIGN_KEY_RETIRED),
        (5, RELATED_NAME_RETIRED),
    ]


def test_a_docstring_naming_a_populated_relation_fails_at_its_line(
    tmp_path: Path,
) -> None:
    module = _write(
        tmp_path,
        "module.py",
        '''
        import ferro


        def team_of(player):
            """Return the team.

            The team is a populated relation after include().
            """
            populated = player.team  # code, never prose
            return populated
        ''',
    )
    assert _retired_messages(module) == [
        (7, '"populated relation" is retired; write "loaded relation"')
    ]


def test_inline_code_in_prose_is_matched(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        Write `ManyToMany(related_name="players")` on one side.
        """,
    )
    assert _retired_messages(page) == [(3, RELATED_NAME_RETIRED)]


ALL_FIVE_TERMS = """
# Page

`ForeignKey(related_name="posts")` and `BackRef()` made the shadow column
and the populated relation.

```python
author: Annotated[Author, ForeignKey(related_name="posts")]
posts: Relation[list["Post"]] = BackRef()
```
"""


def test_the_upgrading_guide_and_the_changelog_are_exempt(tmp_path: Path) -> None:
    for name in ("upgrading.md", "changelog.md"):
        record = _write(tmp_path, name, ALL_FIVE_TERMS)
        assert (_lint(record).returncode, _lint(record).stdout) == (0, "")
    assert len(retired_vocabulary(_write(tmp_path, "page.md", ALL_FIVE_TERMS))) == 8


def test_another_librarys_foreign_key_is_legal(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        ```python
        from sqlalchemy import ForeignKey

        author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
        ```
        """,
    )
    assert (_lint(page).returncode, _lint(page).stdout) == (0, "")


def test_a_string_literal_in_code_is_never_matched(tmp_path: Path) -> None:
    module = _write(
        tmp_path,
        "module.py",
        """
        def __getattr__(name):
            raise ImportError("ferro.ForeignKey is gone: write ForeignKey( no more")
        """,
    )
    assert (_lint(module).returncode, _lint(module).stdout) == (0, "")


def test_foreign_key_violation_error_is_not_a_retired_term(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        The delete raises `ForeignKeyViolationError` while children exist.
        """,
    )
    assert (_lint(page).returncode, _lint(page).stdout) == (0, "")


def test_a_docstring_fence_is_reported_once(tmp_path: Path) -> None:
    module = _write(
        tmp_path,
        "module.py",
        '''
        def helper():
            """Return the posts.

            Examples:
                ```python
                posts: Relation[list["Post"]] = BackRef()
                ```
            """
        ''',
    )
    assert _retired_messages(module) == [(6, BACKREF_RETIRED)]


def test_a_comment_in_code_is_prose(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        ```python
        team_id: int  # the shadow column
        ```
        """,
    )
    module = _write(
        tmp_path,
        "module.py",
        '''
        def helper():
            """Return the posts.

            ```python
            posts = author.posts  # a populated relation
            ```
            """
            return author.team  # read the BackRef( side
        ''',
    )
    assert _retired_messages(page) == [
        (4, '"shadow column" is retired; write "foreign-key column"')
    ]
    assert _retired_messages(module) == [
        (5, '"populated relation" is retired; write "loaded relation"'),
        (8, BACKREF_RETIRED),
    ]


# -- awaiting a relation ------------------------------------------------------------

AWAITED_RELATION = (
    "awaiting a relation raises TypeError; write "
    '"await <instance>.<relation>.load()" or include() it in the query'
)


def _awaited_messages(path: Path) -> list[tuple[int, str]]:
    return [
        (violation.line, violation.message) for violation in awaited_relations(path)
    ]


def test_a_docstring_saying_awaiting_a_relation_loads_it_fails(
    tmp_path: Path,
) -> None:
    module = _write(
        tmp_path,
        "module.py",
        '''
        def Forward(column):
            """Declare a forward relation.

            The relation reads the row the column points at: awaiting it loads
            the target, and a query's include() fills it in.
            """
        ''',
    )
    assert _awaited_messages(module) == [(4, AWAITED_RELATION)]


def test_a_page_saying_awaiting_a_relation_loads_it_fails(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        Awaiting the foreign key (`post.author`) loads the related `Author`.
        """,
    )
    assert _awaited_messages(page) == [(3, AWAITED_RELATION)]


def test_awaiting_a_relation_in_a_docstring_fence_fails(tmp_path: Path) -> None:
    module = _write(
        tmp_path,
        "module.py",
        '''
        def helper():
            """Return the shelf.

            ```python
            shelf = await book.shelf
            ```
            """
        ''',
    )
    assert _awaited_messages(module) == [(5, AWAITED_RELATION)]


def test_loading_a_relation_or_awaiting_a_query_passes(tmp_path: Path) -> None:
    module = _write(
        tmp_path,
        "module.py",
        '''
        def helper():
            """Return the shelf and its books.

            On an instance, the field is a query: await `.all()` to load them.
            `await book.shelf` raises TypeError; the fix is `await book.shelf.load()`.
            It can't be awaited, loaded or not. Awaiting `shelf.books.all()`
            returns the books.

            ```python
            shelf = await book.shelf.load()
            books = await shelf.books.all()
            ```
            """
        ''',
    )
    assert _awaited_messages(module) == []


def test_a_hard_wrapped_sentence_saying_awaiting_loads_fails(tmp_path: Path) -> None:
    module = _write(
        tmp_path,
        "module.py",
        '''
        def Forward(column):
            """Declare a forward relation.

            The relation reads the row the column points at: awaiting
            it loads the target.
            """
        ''',
    )
    assert _awaited_messages(module) == [(4, AWAITED_RELATION)]


def test_await_a_relation_to_load_it_fails(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        Await `post.author` to load the related `Author`, which is then
        loaded for the rest of the session.
        """,
    )
    assert _awaited_messages(page) == [(3, AWAITED_RELATION)]


def test_awaiting_a_relation_returns_fails(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        Awaiting `post.author` returns the related `Author`.
        """,
    )
    assert _awaited_messages(page) == [(3, AWAITED_RELATION)]


def test_engine_code_is_not_read_for_awaits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _write(
        tmp_path,
        "engine.py",
        """
        async def run(self):
            return await self._future
        """,
    )
    assert _awaited_messages(engine) == []
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs/examples").mkdir(parents=True)
    example = _write(
        tmp_path,
        "docs/examples/shelf.py",
        """
        async def main(book):
            return await book.shelf
        """,
    )
    assert _awaited_messages(Path("docs/examples/shelf.py")) == [(2, AWAITED_RELATION)]
    assert example.exists()


# -- terms the glossary avoids ------------------------------------------------------


def test_a_term_the_glossary_avoids_fails_naming_its_entry(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        The guide covers foreign keys, back-references and many-to-many.
        Ferro supports forward-FK loading with `include()`.
        """,
    )
    assert _retired_messages(page) == [
        (3, '"back-reference" is retired; write "reverse relation"'),
        (4, '"forward-FK" is retired; write "forward relation"'),
    ]


def test_every_avoid_term_of_the_relation_entries_is_retired() -> None:
    glossary = (REPO_ROOT / "GLOSSARY.md").read_text(encoding="utf-8")
    for entry in ("Foreign-key column", "Forward relation", "Reverse relation"):
        avoid = glossary.split(f"**{entry}**:", 1)[1].split("_Avoid_: ", 1)[1]
        for term in avoid.splitlines()[0].split(", "):
            assert term in _PYTHON_NAMES or term.lower() in retired_terms(), term
    assert retired_terms()["populated relation"] == "loaded relation"


def test_a_space_in_a_term_also_matches_a_hyphen(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        It follows the foreign-key relation, then the forward foreign-key.
        The column belongs to the table, which has many rows.
        """,
    )
    assert _retired_messages(page) == [
        (3, '"foreign-key relation" is retired; write "forward relation"'),
        (3, '"forward foreign-key" is retired; write "forward relation"'),
    ]


def test_a_python_name_the_glossary_avoids_is_not_vocabulary(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        Ferro has no `select_related`; `Field` refuses `related_name` and
        `import ferro.BackRef` raises ImportError.
        """,
    )
    assert _retired_messages(page) == []


def test_an_avoid_line_is_not_a_use_of_its_terms(tmp_path: Path) -> None:
    glossary = _write(
        tmp_path,
        "GLOSSARY.md",
        """
        **Reverse relation**:
        A query over the rows of another model.
        _Avoid_: BackRef, back-reference, has-many, related_name
        """,
    )
    assert _retired_messages(glossary) == []


def test_dated_records_are_exempt_and_the_epics_adrs_are_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "# Record\n\nAn unpopulated relation reads as an awaitable.\n"
    monkeypatch.chdir(tmp_path)
    for record in (
        "docs/adr/0008-populated-relations-include.md",
        "docs/plans/2026-plan.md",
        "docs/brainstorms/idea.md",
        "docs/research/note.md",
        "docs/rfc/0001-relations.md",
    ):
        (tmp_path / record).parent.mkdir(parents=True, exist_ok=True)
        _write(tmp_path, record, text)
        assert _retired_messages(Path(record)) == [], record
    _write(
        tmp_path,
        "docs/adr/0063-an-instance-is-complete.md",
        text + "\nUntil now `ForeignKey(related_name=...)` added the column.\n",
    )
    assert _retired_messages(Path("docs/adr/0063-an-instance-is-complete.md")) == [
        (3, '"populated relation" is retired; write "loaded relation"')
    ]


def test_a_dated_directory_counts_only_under_docs(tmp_path: Path) -> None:
    (tmp_path / "plans").mkdir()
    page = _write(tmp_path, "plans/page.md", "# Page\n\nAn unpopulated relation.\n")
    assert _retired_messages(page) == [
        (3, '"populated relation" is retired; write "loaded relation"')
    ]


_AFTER_RELATION = (
    "column 'reply_to_id' is declared after relation 'account'; declare every "
    "column first, then one blank line, then the relations"
)
_NO_BLANK_LINE = (
    "relation 'account' follows the columns with no blank line; declare every "
    "column first, then one blank line, then the relations"
)


def test_columns_then_a_blank_line_then_relations_passes(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "ok.py",
        """
        class Note(Model):
            id: int | None = Field(default=None, primary_key=True)
            account_id: int = Field(foreign_key=Account)

            # Each note belongs to one account.
            account: Relation[Account] = Forward("account_id")
            replies: Relation[list["Note"]] = ferro.Reverse("reply_to_id")


        class Tag(Model):
            notes: Relation[list[Note]] = ManyToMany(through="NoteTag")
        """,
    )
    assert columns_before_relations(path) == []


def test_a_column_after_a_relation_fails_with_its_line(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "bad.py",
        """
        class Note(Model):
            id: int | None = Field(default=None, primary_key=True)
            account_id: int = Field(foreign_key=Account)

            account: Relation[Account] = Forward("account_id")
            reply_to_id: int | None = Field(default=None, foreign_key="Note")
            reply_to: Relation["Note | None"] = Forward("reply_to_id")
        """,
    )
    assert columns_before_relations(path) == [Violation(path, 6, _AFTER_RELATION)]


def test_a_first_relation_with_no_blank_line_above_fails(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "bad.py",
        """
        class Note(Model):
            account_id: int = Field(foreign_key=Account)
            # Each note belongs to one account.
            account: Relation[Account] = Forward("account_id")
            replies: Relation[list["Note"]] = Reverse("reply_to_id")
        """,
    )
    assert columns_before_relations(path) == [Violation(path, 4, _NO_BLANK_LINE)]


def test_column_order_is_checked_in_markdown_and_docstring_fences(
    tmp_path: Path,
) -> None:
    fence = (
        "```python\n"
        "class Note(Model):\n"
        "    account_id: int = Field(foreign_key=Account)\n"
        '    account: Relation[Account] = Forward("account_id")\n'
        "```\n"
    )
    page = tmp_path / "page.md"
    page.write_text("# Page\n\n" + fence, encoding="utf-8")
    assert columns_before_relations(page) == [Violation(page, 6, _NO_BLANK_LINE)]
    module = tmp_path / "module.py"
    module.write_text(
        'def declare():\n    """Declare a note.\n\n'
        + textwrap.indent(fence, "    ")
        + '    """\n',
        encoding="utf-8",
    )
    assert columns_before_relations(module) == [Violation(module, 7, _NO_BLANK_LINE)]


def test_a_relation_is_recognised_by_its_final_name(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "bad.py",
        """
        class Note(Model):
            account_id: int = Field(foreign_key=Account)
            account: Relation[Account] = fields.Forward("account_id")
            reply_to_id: int | None = Field(default=None, foreign_key="Note")
            replies: Relation[list["Note"]] = ferro.fields.Reverse("reply_to_id")
        """,
    )
    assert columns_before_relations(path) == [
        Violation(path, 3, _NO_BLANK_LINE),
        Violation(path, 4, _AFTER_RELATION),
    ]


def test_a_classvar_is_not_a_column(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "ok.py",
        """
        class Note(Model):
            model_config: ClassVar[ConfigDict] = ConfigDict()
            account: Relation[Account] = Forward("account_id")
            registry: typing.ClassVar[dict[str, int]] = {}
            count: ClassVar = 0
        """,
    )
    assert columns_before_relations(path) == []


def test_a_multi_line_column_and_a_nested_class_keep_their_lines(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path,
        "bad.py",
        """
        def declare():
            class Note(Model):
                reply_to_id: int | None = Field(
                    default=None, foreign_key="Note", on_delete="SET NULL"
                )

                reply_to: Relation["Note | None"] = Forward("reply_to_id")

                class Inner(Model):
                    account_id: int = Field(
                        foreign_key=Account,
                    )
                    account: Relation[Account] = Forward("account_id")
                    reply_to_id: int | None = Field(
                        default=None,
                        foreign_key="Note",
                    )

            return Note
        """,
    )
    assert columns_before_relations(path) == [
        Violation(path, 13, _NO_BLANK_LINE),
        Violation(path, 14, _AFTER_RELATION),
    ]


# -- query methods called on the model class ----------------------------------------


def _on_the_class(method: str) -> str:
    return (
        f"Post.{method}() is called on the model class, which has no {method}(); "
        f"start the query first: Post.select().{method}(...)"
    )


def test_a_query_method_called_on_the_model_class_fails_at_its_page_line(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path,
        "page.md",
        """
        # Page

        The newest posts:

        ```python
        rows = await Post.order_by(lambda post: post.title).all()
        ```
        """,
    )
    assert query_methods_on_the_class(path) == [
        Violation(path, 6, _on_the_class("order_by"))
    ]


def test_a_started_query_a_relation_and_a_query_constant_pass(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "ok.py",
        """
        Post.select().order_by(lambda post: post.title)
        Post.where(lambda post: post.id > 1).order_by(lambda post: post.title)
        author.posts.order_by(lambda post: post.title)
        NEWEST_FIRST.limit(5)
        """,
    )
    assert query_methods_on_the_class(path) == []


def test_every_query_method_the_model_lacks_is_reported_on_the_class(
    tmp_path: Path,
) -> None:
    from ferro import Model
    from ferro.query import Query

    methods = sorted(
        name
        for name in dir(Query)
        if not name.startswith("_")
        and callable(getattr(Query, name))
        and not hasattr(Model, name)
    )
    assert "order_by" in methods
    lines = [f"Post.{name}()" for name in methods]
    path = _write(
        tmp_path, "all.py", "\n".join([*lines, "Post.where()", "Post.select()"]) + "\n"
    )
    assert query_methods_on_the_class(path) == [
        Violation(path, line, _on_the_class(name))
        for line, name in enumerate(methods, start=1)
    ]


def test_cli_reports_a_query_method_on_the_class_and_exits_1(tmp_path: Path) -> None:
    page = _write(
        tmp_path,
        "page.md",
        """
        # Page

        ```python
        rows = await Post.order_by(lambda post: post.title).all()
        ```
        """,
    )
    result = _lint(page)
    assert result.returncode == 1, result.stderr
    assert result.stdout.splitlines() == [f"{page}:4: {_on_the_class('order_by')}"]
