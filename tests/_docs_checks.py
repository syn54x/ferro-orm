"""Checks over docs examples: query lambdas, error checks, relations and columns.

Six mistakes compile but teach the wrong thing:

- ``Post.where(lambda p: p.published)``: a query lambda with a one-letter
  parameter. The docs name it after the model, ``lambda post: post.published``.
- ``Post.order_by(lambda post: post.title)``: a query method called on the
  model class, which raises ``AttributeError``. A model starts a query with
  ``where`` or ``select``; the rest are methods of that query, so write
  ``Post.select().order_by(...)``.
- A ``try`` whose ``except`` asserts on the error but has no ``else`` that
  raises. When the error stops happening, the block still passes.
- A retired relation term: a code form of the old API such as ``BackRef(``,
  or a term the glossary lists under ``_Avoid_`` for *Foreign-key column*,
  *Forward relation*, *Reverse relation* or *Loaded relation*, such as
  "shadow column" or "back-reference".
- Awaiting a forward relation, ``await book.shelf``, or prose saying that
  awaiting one loads it. The relation is the instance; ``.load()`` fills it.
- A model whose relations sit among its columns. A relation is not a column
  on the table, so the columns come first, then one blank line, then the
  relations.

Dated records keep the old words and are exempt: the upgrading guide, the
changelog, ``docs/plans``, ``docs/brainstorms``, ``docs/research``,
``docs/rfc`` and the ADRs written before the relation vocabulary.

The checks read Python files (with the fences in their docstrings) and the
Python fences of Markdown pages; the retired-terms and awaited-relation
checks also read Markdown prose, docstring prose and, for terms, comments.
Run them from the command line:

    python -m tests._docs_checks docs/examples docs/pages src/ferro GLOSSARY.md docs/adr

Each violation prints as ``path:line: message``; any violation exits 1.
"""

from __future__ import annotations

import ast
import inspect
import io
import re
import sys
import tokenize
import typing
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from tests._docs_harness import fenced_blocks, fenced_examples

# Query methods the docs call with a lambda whose signature does not say so
# (aggregate projections, keyset paging). The signatures add the rest.
_NAMED_QUERY_METHODS = frozenset(
    {
        "where",
        "select",
        "order_by",
        "include",
        "exists",
        "count",
        "aggregate",
        "group_by",
        "after",
        "before",
    }
)
_CALLABLE_ANNOTATIONS = ("Callable", "Predicate", "RowSelector")


@dataclass(frozen=True)
class Violation:
    """One finding: where it is and what to change."""

    path: Path
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


@cache
def query_methods_taking_callables() -> frozenset[str]:
    """Name every public ``Query`` or ``Model`` method that takes a callable.

    Read from the signatures (overloads included), plus the names the docs
    use on aggregate projections and keyset paging.
    """
    from ferro.models import Model, ModelConnection
    from ferro.query import ProjectedQuery, Query, Relation

    names = set(_NAMED_QUERY_METHODS)
    for cls in (Query, ProjectedQuery, Relation, Model, ModelConnection):
        for name, member in vars(cls).items():
            if name.startswith("_"):
                continue
            function = getattr(member, "__func__", member)
            if not callable(function):
                continue
            for signature_of in (function, *typing.get_overloads(function)):
                try:
                    signature = inspect.signature(signature_of)
                except (TypeError, ValueError):
                    continue
                if any(
                    marker in str(parameter.annotation)
                    for parameter in signature.parameters.values()
                    for marker in _CALLABLE_ANNOTATIONS
                ):
                    names.add(name)
    return frozenset(names)


def _sources(path: Path) -> Iterator[tuple[str, int]]:
    """Yield each Python source in ``path`` with the file line it starts on."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".md":
        for example in fenced_examples(path, text):
            # Snippet directives are expanded by the docs build; the file
            # they include is checked on its own.
            if "--8<--" not in example.source:
                yield example.source, example.start_line + 1
        return
    yield text, 1
    lines = text.splitlines(keepends=True)
    for node in ast.walk(_parse(text, path, 1)):
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            docstring = "".join(lines[node.lineno - 1 : node.end_lineno])
            for example in fenced_examples(
                path, docstring, line_offset=node.lineno - 1
            ):
                yield example.source, example.start_line + 1


def _parse(source: str, path: Path, first_line: int) -> ast.AST:
    # Padding keeps every node's line number the file's own.
    return compile(
        "\n" * (first_line - 1) + source,
        str(path),
        "exec",
        flags=ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
    )


def _trees(path: Path) -> Iterator[ast.AST]:
    for source, first_line in _sources(path):
        yield _parse(source, path, first_line)


def _supplied_parameters(function: ast.Lambda) -> list[ast.arg]:
    """The parameters the query fills: positional ones without a default.

    ``lambda post, f=field: getattr(post, f)`` captures ``f`` by default; the
    query only ever passes ``post``.
    """
    positional = [*function.args.posonlyargs, *function.args.args]
    return positional[: len(positional) - len(function.args.defaults)]


def lambda_param_violations(path: Path) -> list[Violation]:
    """Report each query lambda in ``path`` with a one-letter parameter."""
    methods = query_methods_taking_callables()
    violations = []
    for tree in _trees(path):
        for call in ast.walk(tree):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr in methods
            ):
                continue
            arguments = [*call.args, *(keyword.value for keyword in call.keywords)]
            for argument in arguments:
                if not isinstance(argument, ast.Lambda):
                    continue
                for param in _supplied_parameters(argument):
                    if len(param.arg) < 2:
                        violations.append(
                            Violation(
                                path,
                                argument.lineno,
                                f"lambda passed to {call.func.attr}() takes "
                                f"one-letter parameter {param.arg!r}; name it "
                                "after the model in lowercase singular",
                            )
                        )
    return sorted(violations, key=lambda violation: violation.line)


@cache
def query_only_methods() -> frozenset[str]:
    """Name every public callable on ``Query`` that ``Model`` does not have.

    ``Model`` starts a query with ``where`` or ``select``; these are the
    methods of the query they return.
    """
    from ferro.models import Model
    from ferro.query import Query

    return frozenset(
        name
        for name in dir(Query)
        if not name.startswith("_")
        and callable(getattr(Query, name))
        and not hasattr(Model, name)
    )


def _model_name(name: str) -> bool:
    """Whether ``name`` is CapWords, as a model is, and not a CONSTANT."""
    return name[:1].isupper() and not name.isupper()


def query_methods_on_the_class(path: Path) -> list[Violation]:
    """Report each query method called on a model class, ``Post.order_by(...)``."""
    methods = query_only_methods()
    violations = []
    for tree in _trees(path):
        for call in ast.walk(tree):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr in methods
                and isinstance(call.func.value, ast.Name)
                and _model_name(call.func.value.id)
            ):
                continue
            model, method = call.func.value.id, call.func.attr
            violations.append(
                Violation(
                    path,
                    call.lineno,
                    f"{model}.{method}() is called on the model class, which has "
                    f"no {method}(); start the query first: "
                    f"{model}.select().{method}(...)",
                )
            )
    return sorted(violations, key=lambda violation: violation.line)


def _asserts(handler: ast.ExceptHandler) -> bool:
    return any(
        isinstance(node, ast.Assert) for stmt in handler.body for node in ast.walk(stmt)
    )


def _expected(handler: ast.ExceptHandler) -> str:
    if handler.type is None:
        return "an error"
    return ast.unparse(handler.type)


def unfailing_error_checks(path: Path) -> list[Violation]:
    """Report each ``try`` whose ``except`` asserts but whose ``else`` never raises."""
    violations = []
    for tree in _trees(path):
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try | ast.TryStar):
                continue
            checking = [handler for handler in node.handlers if _asserts(handler)]
            if not checking:
                continue
            if any(isinstance(stmt, ast.Raise) for stmt in node.orelse):
                continue
            violations.append(
                Violation(
                    path,
                    node.lineno,
                    "try/except asserts on the error but has no else that raises, "
                    "so it passes when the error stops happening; add "
                    f'else: raise AssertionError("expected {_expected(checking[0])}")',
                )
            )
    return sorted(violations, key=lambda violation: violation.line)


# The code forms of the retired relation API and what to write instead. They
# are matched in prose and found as calls in Python (`_retired_calls`).
_RETIRED_CODE_FORMS = {
    "ForeignKey(": 'Field(foreign_key=...) and Forward("<column>")',
    "BackRef(": 'Reverse("<column>")',
    "related_name=": "the column name in Forward, Reverse or ManyToMany(through=...)",
}
# The glossary entries whose `_Avoid_` terms the docs never use: each term is
# retired in favour of the entry's own name.
_GLOSSARY = Path(__file__).resolve().parents[1] / "GLOSSARY.md"
_RELATION_ENTRIES = (
    "Foreign-key column",
    "Forward relation",
    "Reverse relation",
    "Loaded relation",
)
_AVOID = "_Avoid_: "
# Avoided terms that are Python names: the retired API's, which a refusal
# documents by name (its call form is retired above), and another library's,
# which a comparison names. Each names an API, not the concept.
_PYTHON_NAMES = frozenset({"BackRef", "related_name", "select_related"})


@cache
def retired_terms() -> dict[str, str]:
    """Map each retired relation term, lowercased, to what to write instead.

    The code forms of the retired API, then every term the glossary lists
    under `_Avoid_` for the relation entries, except the Python names in
    `_PYTHON_NAMES`.
    """
    terms = {term.lower(): fix for term, fix in _RETIRED_CODE_FORMS.items()}
    lines = _GLOSSARY.read_text(encoding="utf-8").splitlines()
    for entry in _RELATION_ENTRIES:
        start = lines.index(f"**{entry}**:")
        avoid = next(line for line in lines[start:] if line.startswith(_AVOID))
        for term in avoid.removeprefix(_AVOID).split(", "):
            if term not in _PYTHON_NAMES:
                terms.setdefault(term.lower(), entry.lower())
    return terms


def _replacement(found: str) -> str:
    """What to write for the retired term ``found``, as the text spelled it."""
    terms = retired_terms()
    return terms.get(found.lower()) or terms[found.lower().replace("-", " ")]


@cache
def _retired_pattern() -> re.Pattern[str]:
    # Longest first, so `BackRef(` is one match and never also `BackRef`. A
    # space in a term also matches a hyphen ("foreign key relation" finds
    # "foreign-key relation"); a hyphen matches only itself, since "belongs
    # to" and "has many" are plain English where "Belongs-to" and "has-many"
    # are names.
    terms = sorted(retired_terms(), key=len, reverse=True)
    return re.compile(
        "|".join(re.escape(term).replace(r"\ ", "[- ]") for term in terms),
        re.IGNORECASE,
    )


# Dated records keep the old words: the upgrading guide, the changelog, the
# planning notes and every ADR merged before the relation vocabulary. ADRs
# from this number on were written with it.
_REPO_ROOT = Path(__file__).resolve().parents[1]
_DATED_RECORDS = frozenset({"upgrading.md", "changelog.md"})
_DATED_DIRECTORIES = frozenset({"plans", "brainstorms", "research", "rfc"})
_FIRST_CURRENT_ADR = 61


def _repo_parts(path: Path) -> tuple[str, ...]:
    """``path``'s parts from the repo root, such as ``("docs", "adr", ...)``.

    A path outside the repo is read as written, relative to where the lint
    runs.
    """
    try:
        return path.resolve().relative_to(_REPO_ROOT).parts
    except ValueError:
        return path.parts


def _dated_record(path: Path) -> bool:
    if path.name.lower() in _DATED_RECORDS:
        return True
    if _adr(path):
        return path.name[:4].isdigit() and int(path.name[:4]) < _FIRST_CURRENT_ADR
    parts = _repo_parts(path)
    return len(parts) > 2 and parts[0] == "docs" and parts[1] in _DATED_DIRECTORIES


def _adr(path: Path) -> bool:
    return _repo_parts(path)[:2] == ("docs", "adr")


def _docs_file(path: Path) -> bool:
    return _repo_parts(path)[:1] == ("docs",)


_INLINE_CODE = re.compile(r"`[^`]*`")


def _retired(path: Path, line: int, term: str) -> Violation:
    fix = _replacement(term)
    return Violation(path, line, f'"{term}" is retired; write "{fix}"')


def _retired_in_prose(path: Path, lines: dict[int, str]) -> list[Violation]:
    return [
        _retired(path, number, match.group())
        for number, text in lines.items()
        if not text.lstrip().startswith(_AVOID)
        for match in _retired_pattern().finditer(text)
    ]


def _imported_elsewhere(tree: ast.AST) -> set[str]:
    """The names a source imports from a module other than ``ferro``."""
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").split(".")[0] != "ferro"
        for alias in node.names
    }


def _called_name(call: ast.Call) -> str | None:
    """``ForeignKey`` for ``ForeignKey(...)`` or ``ferro.ForeignKey(...)``."""
    if isinstance(call.func, ast.Name):
        return call.func.id
    if (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "ferro"
    ):
        return call.func.attr
    return None


def _retired_calls(path: Path, tree: ast.AST) -> list[Violation]:
    foreign = _imported_elsewhere(tree)
    violations = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        name = _called_name(call)
        if name in ("ForeignKey", "BackRef") and name not in foreign:
            violations.append(_retired(path, call.lineno, f"{name}("))
        violations += [
            _retired(path, keyword.value.lineno, "related_name=")
            for keyword in call.keywords
            if keyword.arg == "related_name"
        ]
    return violations


def _comments(source: str, first_line: int) -> dict[int, str]:
    """Each comment in ``source``, keyed by the file line it is on."""
    return {
        first_line + token.start[0] - 1: token.string
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.COMMENT
    }


def _prose(path: Path, text: str) -> dict[int, str]:
    """The prose lines of ``path``, keyed by line number.

    Markdown outside its Python fences, and a Python docstring outside its
    Python fences. Comments are read separately (`_comments`).
    """
    lines = dict(enumerate(text.splitlines(), start=1))
    if path.suffix == ".md":
        prose = lines
        fences = fenced_examples(path, text)
    else:
        prose, fences = {}, []
        for node in ast.walk(_parse(text, path, 1)):
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
                prose |= {number: lines[number] for number in span}
                docstring = "\n".join(lines[number] for number in span)
                fences += fenced_examples(path, docstring, line_offset=node.lineno - 1)
    for fence in fences:
        for number in range(fence.start_line, fence.end_line + 1):
            prose.pop(number, None)
    return prose


def retired_vocabulary(path: Path) -> list[Violation]:
    """Report each use of a retired relation term in ``path``.

    Prose (Markdown outside Python fences, a docstring outside its Python
    fences, and every comment in Python code) is matched for every term in
    `retired_terms`, except on a glossary `_Avoid_` line. Python is otherwise
    read as code: a call to ``ForeignKey`` or ``BackRef`` that the source did
    not import from another library, and any call with a ``related_name=``
    keyword. A string literal in code, such as a refusal message, is never
    matched. Dated records (`_dated_record`) are exempt, and a current ADR's
    code (its fences and inline code) quotes the form its decision replaced,
    so only its prose is matched.
    """
    if _dated_record(path):
        return []
    prose = _prose(path, path.read_text("utf-8"))
    if _adr(path):
        prose = {number: _INLINE_CODE.sub("", text) for number, text in prose.items()}
        return _retired_in_prose(path, prose)
    violations = _retired_in_prose(path, prose)
    for source, first_line in _sources(path):
        violations += _retired_calls(path, _parse(source, path, first_line))
        violations += _retired_in_prose(path, _comments(source, first_line))
    return sorted(violations, key=lambda violation: violation.line)


# An await word, then a load or a return, in one clause with no call between:
# "awaiting it loads the target", "Await `post.author` to load it",
# "Awaiting `post.author` returns the Author". Not "await `.all()` to load
# them", and not "can't be awaited, loaded or not".
_AWAITING_LOADS = re.compile(
    r"\bawait(?:s|ing|ed)?\b(?:"
    r"(?:(?!\w\(|[,.;:](?:\s|$)).)*?(?<![.\w])load(?:s|ed|ing)?\b"
    r"|\s+(?:`\w+(?:\.\w+)+`|it|the relation|a relation)\s+returns\b)",
    re.IGNORECASE,
)
_AWAITED_RELATION = (
    "awaiting a relation raises TypeError; write "
    '"await <instance>.<relation>.load()" or include() it in the query'
)


def _paragraphs(prose: dict[int, str]) -> Iterator[tuple[str, list[int]]]:
    """Join consecutive prose lines into paragraphs, a blank line ending one.

    Yields each paragraph's text and, per character, the file line it is on.
    """
    text, lines = "", []
    for number in sorted(prose):
        line = prose[number].strip()
        if not line or (lines and number != lines[-1] + 1):
            if text:
                yield text, lines
            text, lines = "", []
        if line:
            text += line + " "
            lines += [number] * (len(line) + 1)
    if text:
        yield text, lines


def awaited_relations(path: Path) -> list[Violation]:
    """Report each place ``path`` awaits a relation or says awaiting one loads it.

    In prose, a clause of a paragraph saying awaiting loads or returns; in
    code, an ``await`` of an attribute (``await book.shelf``) rather than of
    a call, read in docs files and in docstring fences, never in a module's
    own code. Dated records are exempt.
    """
    if _dated_record(path):
        return []
    violations = [
        Violation(path, lines[match.start()], _AWAITED_RELATION)
        for text, lines in _paragraphs(_prose(path, path.read_text("utf-8")))
        for match in _AWAITING_LOADS.finditer(text)
    ]
    sources = list(_sources(path))
    if path.suffix == ".py" and not _docs_file(path):
        sources = sources[1:]  # the module's own code
    for source, first_line in sources:
        violations += [
            Violation(path, node.lineno, _AWAITED_RELATION)
            for node in ast.walk(_parse(source, path, first_line))
            if isinstance(node, ast.Await) and isinstance(node.value, ast.Attribute)
        ]
    return sorted(violations, key=lambda violation: violation.line)


_RELATION_CALLS = frozenset({"Forward", "Reverse", "ManyToMany"})
_COLUMNS_FIRST = "declare every column first, then one blank line, then the relations"


def _relation(statement: ast.AnnAssign) -> bool:
    """Whether ``statement`` assigns a call whose final name is a relation's.

    ``Forward(...)``, ``fields.Forward(...)`` and ``ferro.fields.Forward(...)``
    all count. An import alias (``from ferro import Forward as F``) does not:
    the lint resolves no imports.
    """
    if not isinstance(statement.value, ast.Call):
        return False
    called = statement.value.func
    if isinstance(called, ast.Attribute):
        return called.attr in _RELATION_CALLS
    return isinstance(called, ast.Name) and called.id in _RELATION_CALLS


def _class_variable(statement: ast.AnnAssign) -> bool:
    """Whether ``statement`` is annotated ``ClassVar``, so not a field at all."""
    annotation = statement.annotation
    if isinstance(annotation, ast.Subscript):
        annotation = annotation.value
    if isinstance(annotation, ast.Attribute):
        return annotation.attr == "ClassVar"
    return isinstance(annotation, ast.Name) and annotation.id == "ClassVar"


def columns_before_relations(path: Path) -> list[Violation]:
    """Report each model in ``path`` whose relations sit among its columns.

    A relation is an annotated assignment of ``Forward(...)``, ``Reverse(...)``
    or ``ManyToMany(...)``, whatever module path it is called through; every
    other annotated name in a class body is a column, bar a ``ClassVar``.
    Reported: a column declared after a relation, and a first
    relation with columns above it and no blank line between (comments
    directly above the relation belong to it).
    """
    violations = []
    for source, first_line in _sources(path):
        lines = source.splitlines()
        for node in ast.walk(_parse(source, path, first_line)):
            if not isinstance(node, ast.ClassDef):
                continue
            fields = [
                statement
                for statement in node.body
                if isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
                and not _class_variable(statement)
            ]
            first = next((field for field in fields if _relation(field)), None)
            if first is None:
                continue
            name = first.target.id
            above = first.lineno - first_line - 1
            while lines[above].lstrip().startswith("#"):
                above -= 1
            if fields[0] is not first and lines[above].strip():
                violations.append(
                    Violation(
                        path,
                        first.lineno,
                        f"relation {name!r} follows the columns with no blank "
                        f"line; {_COLUMNS_FIRST}",
                    )
                )
            violations += [
                Violation(
                    path,
                    field.lineno,
                    f"column {field.target.id!r} is declared after relation "
                    f"{name!r}; {_COLUMNS_FIRST}",
                )
                for field in fields[fields.index(first) :]
                if not _relation(field)
            ]
    return sorted(violations, key=lambda violation: violation.line)


_TAB = re.compile(r'^(?P<indent>[ \t]*)===(?P<mark>[!+]{0,2}) "(?P<label>[^"]*)"')
_EMBEDDED_SCRIPT = re.compile(r'--8<-- "docs/examples/(?P<script>[A-Za-z0-9_]+)\.py:')
_DIALECT_LABELS = {"sqlite": ("SQL", "SQLite"), "postgres": ("PostgreSQL",)}
_SQL_TAB_FIX = (
    'put the `sql` fence in a `=== "SQL"` tab (or `SQLite` / `PostgreSQL`) in '
    'the same tab group as the `=== "Python"` tab that embeds the example'
)


def _tab_group(
    lines: list[str], fence_line: int, fence_indent: str
) -> tuple[str, int, int] | None:
    """The tab ``fence_line`` sits in and the span of its tab group.

    Returns ``(label, first, last)``, 1-based lines of the group's first tab
    label and its last content line, or ``None`` when the fence is in no tab.
    A group is the run of ``=== "…"`` tabs at one indentation with only blank
    lines and their indented content between them; a ``===! "…"`` tab starts
    a new group, as it does on the rendered page.
    """
    indent = len(fence_indent) - 4
    if indent < 0:
        return None

    def depth(number: int) -> int:
        text = lines[number - 1]
        return len(text) - len(text.lstrip())

    def tab(number: int) -> re.Match[str] | None:
        match = _TAB.match(lines[number - 1])
        return match if match and len(match["indent"]) == indent else None

    above = fence_line - 1
    while above > 0 and (not lines[above - 1].strip() or depth(above) > indent):
        above -= 1
    label = tab(above) if above > 0 else None
    if label is None:
        return None
    def starts_group(number: int) -> bool:
        return "!" in tab(number)["mark"]

    first = above
    while not starts_group(first):
        previous = first - 1
        while previous > 0 and (
            not lines[previous - 1].strip() or depth(previous) > indent
        ):
            previous -= 1
        if previous > 0 and tab(previous):
            first = previous
        else:
            break
    last = fence_line
    while last < len(lines) and (
        not lines[last].strip()
        or depth(last + 1) > indent
        or (tab(last + 1) and not starts_group(last + 1))
    ):
        last += 1
    return label["label"], first, last


def sql_beside_its_example(path: Path) -> list[Violation]:
    """Report each generated-SQL fence on a page not tabbed beside its example.

    A generated-SQL fence is a ``sql`` fence whose first line is a marker,
    ``-- <example>.py:<region> (sqlite|postgres)``. It must sit in a tab
    labelled for its dialect (``SQL`` or ``SQLite`` for SQLite,
    ``PostgreSQL`` for PostgreSQL) in a tab group whose Python fences embed
    a region of the same example script or its ``_annotated`` twin.
    """
    from tests._docs_sql import MARKER

    if path.suffix != ".md":
        return []
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    fences = fenced_blocks(path, text)
    violations = []
    for fence in fences:
        if fence.language != "sql":
            continue
        marker = MARKER.match(fence.body.split("\n", 1)[0])
        if marker is None:
            continue
        example, dialect = marker["example"], marker["dialect"]
        named = f"the generated SQL of {example}:{marker['snippet']}"
        group = _tab_group(lines, fence.line, fence.indent)
        if group is None:
            problem = f"{named} sits outside any tab"
        else:
            label, first, last = group
            stem = example.removesuffix(".py")
            embeds = any(
                match["script"] in (stem, f"{stem}_annotated")
                for other in fences
                if other.language == "python" and first <= other.line <= last
                for match in _EMBEDDED_SCRIPT.finditer(other.body)
            )
            if not embeds:
                problem = (
                    f"{named} is in a tab group with no Python tab embedding "
                    f"docs/examples/{example}"
                )
            elif label not in _DIALECT_LABELS[dialect]:
                wanted = " or ".join(f'"{name}"' for name in _DIALECT_LABELS[dialect])
                problem = (
                    f'{named} ({dialect}) is in a tab labelled "{label}", '
                    f"which should be {wanted}"
                )
            else:
                continue
        violations.append(Violation(path, fence.line, f"{problem}; {_SQL_TAB_FIX}"))
    return violations


def _files(paths: list[str]) -> Iterator[Path]:
    for name in paths:
        path = Path(name)
        if path.is_dir():
            yield from sorted(
                file
                for file in path.rglob("*")
                if file.suffix in {".py", ".md"} and file.is_file()
            )
        elif path.is_file():
            yield path
        else:
            raise SystemExit(f"not a file or directory: {name}")


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: python -m tests._docs_checks PATH...", file=sys.stderr)
        return 2
    violations: list[Violation] = []
    for path in _files(argv):
        try:
            violations += lambda_param_violations(path)
            violations += query_methods_on_the_class(path)
            violations += unfailing_error_checks(path)
            violations += retired_vocabulary(path)
            violations += awaited_relations(path)
            violations += columns_before_relations(path)
            violations += sql_beside_its_example(path)
        except SyntaxError as error:
            violations.append(
                Violation(path, error.lineno or 0, f"does not parse: {error.msg}")
            )
    for violation in violations:
        print(violation)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
