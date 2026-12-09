"""The docs lint (``tests._docs_checks``) as a gate over the whole tree.

``python -m tests._docs_checks docs/pages docs/examples src/ferro GLOSSARY.md
docs/adr README.md AGENTS.md`` must find nothing: no query lambda with a
one-letter parameter, no query method called on a model class, no error
check that cannot fail, no retired relation term, no awaited relation and no
model that declares a column after a relation or runs its relations into its
columns, and no generated SQL outside a tab beside its example, on any docs
page, in any example script, in any docstring, in the
glossary, in a current ADR, in the README or in AGENTS.md.
``tests/test_docs_checks.py`` covers each check case by case.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LINTED = (
    "docs/pages",
    "docs/examples",
    "src/ferro",
    "GLOSSARY.md",
    "docs/adr",
    "README.md",
    "AGENTS.md",
)


def _lint(*paths: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "tests._docs_checks", *paths],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_docs_pages_examples_and_docstrings_pass_the_lint() -> None:
    result = _lint(*LINTED)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""


def test_one_letter_lambda_on_a_page_fails_the_lint(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(
        "# Page\n\nThe first post:\n\n```python\n"
        "post = await Post.where(lambda t: t.id == 1).first()\n```\n",
        encoding="utf-8",
    )
    result = _lint(str(page))
    assert result.returncode == 1
    assert f"{page}:6: lambda passed to where() takes one-letter parameter 't'" in (
        result.stdout
    )


def test_a_relation_among_the_columns_on_a_page_fails_the_lint(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(
        "# Page\n\n```python\nclass Note(Model):\n"
        "    account_id: int = Field(foreign_key=Account)\n"
        '    account: Relation[Account] = Forward("account_id")\n'
        "    body: str\n```\n",
        encoding="utf-8",
    )
    result = _lint(str(page))
    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        f"{page}:6: relation 'account' follows the columns with no blank line; "
        "declare every column first, then one blank line, then the relations",
        f"{page}:7: column 'body' is declared after relation 'account'; "
        "declare every column first, then one blank line, then the relations",
    ]


# A Python tab embedding one region of an example, and the SQL tabs beside it.
_PYTHON_TAB = '=== "Python"\n\n    ```python\n    --8<-- "docs/examples/{script}:{region}"\n    ```\n\n'
_SQL_FIX = 'put the `sql` fence in a `=== "SQL"` tab'


def _sql_tab(label: str, marker: str) -> str:
    return f'=== "{label}"\n\n    ```sql\n    -- {marker}\n    SELECT 1;\n    ```\n\n'


def _prints(region: str) -> str:
    return f"<!-- prints: x.py:{region} -->\n```text\n1\n```\n"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            '```python\n--8<-- "docs/examples/x.py:query"\n```\n\n'
            "The query sends this:\n\n"
            "```sql\n-- x.py:query (sqlite)\nSELECT 1;\n```\n",
            id="outside-any-tab",
        ),
        pytest.param(_sql_tab("SQL", "x.py:query (sqlite)"), id="no-python-tab"),
        pytest.param(
            _PYTHON_TAB.format(script="y.py", region="query")
            + _sql_tab("SQL", "x.py:query (sqlite)"),
            id="python-tab-embeds-another-script",
        ),
        pytest.param(
            _PYTHON_TAB.format(script="x.py", region="query")
            + _sql_tab("SQL", "x.py:query (postgres)"),
            id="postgres-fence-under-sql",
        ),
        pytest.param(
            _PYTHON_TAB.format(script="x.py", region="query")
            + _sql_tab("PostgreSQL", "x.py:query (sqlite)"),
            id="sqlite-fence-under-postgresql",
        ),
        pytest.param(
            _PYTHON_TAB.format(script="x.py", region="query")
            + _sql_tab("SQL", "x.py:query (sqlite)").replace("===", "===!", 1),
            id="sql-tab-starts-a-new-group",
        ),
        pytest.param(
            _sql_tab("SQL", "x.py:query (sqlite)")
            + _PYTHON_TAB.format(script="x.py", region="query").replace(
                "===", "===!", 1
            ),
            id="python-tab-below-starts-a-new-group",
        ),
    ],
)
def test_generated_sql_not_tabbed_beside_its_example_fails_the_lint(
    tmp_path: Path, body: str
) -> None:
    page = tmp_path / "page.md"
    page.write_text("# Page\n\n" + body, encoding="utf-8")
    fence_line = next(
        number
        for number, line in enumerate(body.splitlines(), start=3)
        if line.lstrip().startswith("```sql")
    )
    result = _lint(str(page))
    assert result.returncode == 1
    [violation] = result.stdout.splitlines()
    assert violation.startswith(f"{page}:{fence_line}: ")
    assert _SQL_FIX in violation


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            _PYTHON_TAB.format(script="x.py", region="query")
            + _sql_tab("SQL", "x.py:query (sqlite)")
            + _prints("query"),
            id="python-sql",
        ),
        pytest.param(
            _PYTHON_TAB.format(script="x.py", region="query")
            + _sql_tab("SQLite", "x.py:query (sqlite)")
            + _sql_tab("PostgreSQL", "x.py:query (postgres)")
            + _prints("query"),
            id="python-sqlite-postgresql",
        ),
        pytest.param(
            _PYTHON_TAB.format(script="x.py", region="query").replace(
                "===", "===!", 1
            )
            + _sql_tab("SQL", "x.py:query (sqlite)"),
            id="group-opened-with-a-new-group-marker",
        ),
        pytest.param(
            '=== "Assignment"\n\n    ```python\n'
            '    --8<-- "docs/examples/x.py:model"\n    ```\n\n'
            '=== "Annotated"\n\n    ```python\n'
            '    --8<-- "docs/examples/x_annotated.py:model"\n    ```\n\n'
            + _sql_tab("SQL", "x.py:model (sqlite)")
            + _prints("model"),
            id="assignment-annotated-sql",
        ),
        pytest.param(
            '=== "Assignment"\n\n    ```python\n'
            '    --8<-- "docs/examples/x.py:model"\n    ```\n\n'
            '=== "Annotated"\n\n    ```python\n'
            '    --8<-- "docs/examples/x_annotated.py:model"\n    ```\n\n'
            + _sql_tab("SQLite", "x.py:ddl (sqlite)")
            + _sql_tab("PostgreSQL", "x.py:ddl (postgres)")
            + _prints("model"),
            id="assignment-annotated-ddl-of-another-region",
        ),
        pytest.param(
            "```sql\nCREATE TABLE t (id integer);\n```\n", id="unmarked-sql-fence"
        ),
        pytest.param(
            '```sql\n--8<-- "docs/examples/x.py:ddl-sqlite"\n```\n',
            id="sql-fence-embedding-a-snippet",
        ),
        pytest.param(
            '```python {test=compile reason="shows a comment"}\n'
            'QUERY = """\n-- x.py:query (sqlite)\n"""\n```\n',
            id="marker-like-line-in-python",
        ),
    ],
)
def test_generated_sql_tabbed_beside_its_example_passes_the_lint(
    tmp_path: Path, body: str
) -> None:
    page = tmp_path / "page.md"
    page.write_text("# Page\n\n" + body, encoding="utf-8")
    result = _lint(str(page))
    assert result.returncode == 0, result.stdout + result.stderr
