import ast
import subprocess
import sys
from pathlib import Path

import pytest


def test_wire_module_is_the_only_query_payload_serializer():
    """The QueryIR payload has one compiler and one envelope serializer
    (ferro.query.wire); the builder carries zero wire vocabulary."""
    wire_source = Path("src/ferro/query/wire.py").read_text(encoding="utf-8")
    assert wire_source.count("def compile_query(") == 1
    assert wire_source.count("def to_wire_json(") == 1

    builder_source = Path("src/ferro/query/builder.py").read_text(encoding="utf-8")
    assert "json.dumps" not in builder_source
    assert '"ir_version"' not in builder_source
    assert '"materialization"' not in builder_source
    assert '"model_name"' not in builder_source
    assert '"join_type"' not in builder_source


def test_mutating_query_methods_cannot_carry_pagination():
    source = Path("src/ferro/query/builder.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    query_cls = _class_def(tree, "Query")
    for method_name in ("update", "delete"):
        method = _method_def(query_cls, method_name)
        attributes = {
            node.attr for node in ast.walk(method) if isinstance(node, ast.Attribute)
        }
        called = {
            node.func.id
            for node in ast.walk(method)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert "_limit" not in attributes, (
            f"Query.{method_name}() must not read _limit; pagination is rejected "
            "by compile_query's mutate guardrails (FF-A A1)"
        )
        assert "_offset" not in attributes, (
            f"Query.{method_name}() must not read _offset; pagination is rejected "
            "by compile_query's mutate guardrails (FF-A A1)"
        )
        assert "compile_query" in called, (
            f"Query.{method_name}() must build its payload via compile_query"
        )
        # `.sql()` runs this same body with the send swapped for its render
        # twin, so the contract above covers `update.sql` / `delete.sql` too.
        decorators = {
            dec.id for dec in method.decorator_list if isinstance(dec, ast.Name)
        }
        # `update` is `_update_terminal`: `terminal` at runtime, its two forms
        # overloaded for the type checker.
        assert decorators & {"terminal", "_update_terminal"}, (
            f"Query.{method_name} must be a @terminal so .sql() shares its body"
        )
        # The pair is built once at import (`_send_update = send(...)`), so the
        # method calls the module-level name and builds no pair of its own.
        pair = f"_send_{method_name}"
        sends = [
            node.func.id
            for node in ast.walk(method)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"send", pair}
        ]
        assert sends == [pair], f"Query.{method_name}() must send through {pair}"
        bound = [
            tuple(arg.id for arg in node.value.args if isinstance(arg, ast.Name))
            for node in tree.body
            if isinstance(node, ast.Assign)
            and [t.id for t in node.targets if isinstance(t, ast.Name)] == [pair]
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "send"
        ]
        assert bound == [(f"{method_name}_filtered", f"render_{method_name}")], (
            f"{pair} must be bound once to "
            f"send({method_name}_filtered, render_{method_name})"
        )


def _models_module_tree() -> ast.Module:
    source = Path("src/ferro/models.py").read_text(encoding="utf-8")
    return ast.parse(source)


def _class_def(tree: ast.Module, class_name: str) -> ast.ClassDef:
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == class_name
    )


def _is_overload(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id == "overload":
            return True
        if isinstance(dec, ast.Attribute) and dec.attr == "overload":
            return True
    return False


def _method_def(
    cls: ast.ClassDef, method_name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    return next(
        node
        for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == method_name
        and not _is_overload(node)
    )


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def test_create_paths_never_pass_on_conflict():
    """create() stays a plain INSERT: no create-family path may reach the
    upsert surface (FF-A A3)."""
    tree = _models_module_tree()
    model_cls = _class_def(tree, "Model")
    connection_cls = _class_def(tree, "ModelConnection")
    methods = [
        _method_def(model_cls, "create"),
        _method_def(model_cls, "get_or_create"),
        _method_def(model_cls, "update_or_create"),
        _method_def(connection_cls, "create"),
    ]
    for method in methods:
        for node in ast.walk(method):
            if not isinstance(node, ast.Call):
                continue
            if _called_name(node) not in ("save", "create"):
                continue
            keywords = {kw.arg for kw in node.keywords}
            assert "on_conflict" not in keywords, (
                f"{method.name}() must not pass on_conflict; create paths are "
                "plain INSERTs (FF-A A3)"
            )


def test_save_dispatches_by_persistence_state():
    """save() routes transient instances to INSERT, persisted ones to UPDATE,
    and only the explicit on_conflict surface to upsert (FF-A A4)."""
    tree = _models_module_tree()
    save = _method_def(_class_def(tree, "Model"), "save")
    called = {
        _called_name(node) for node in ast.walk(save) if isinstance(node, ast.Call)
    }
    assert "update_record" in called, "save() must UPDATE persisted instances"
    assert "save_record" in called
    assert "_is_persisted" in called, "save() must dispatch on persistence state"

    for node in ast.walk(save):
        if not (isinstance(node, ast.Call) and _called_name(node) == "save_record"):
            continue
        mode_kw = next((kw for kw in node.keywords if kw.arg == "mode"), None)
        assert mode_kw is not None, "save_record calls must pass an explicit mode"
        assert isinstance(mode_kw.value, ast.Constant)
        assert mode_kw.value.value in ("insert", "upsert")


def test_bulk_create_payload_has_no_conflict_handling():
    """bulk_create stays a plain multi-row INSERT."""
    tree = _models_module_tree()
    bulk_create = _method_def(_class_def(tree, "Model"), "bulk_create")
    for node in ast.walk(bulk_create):
        if not (
            isinstance(node, ast.Call) and _called_name(node) == "save_bulk_records"
        ):
            continue
        keywords = {kw.arg for kw in node.keywords}
        assert "mode" not in keywords and "on_conflict" not in keywords, (
            "bulk_create must not grow conflict handling implicitly"
        )


FIXTURES = Path(__file__).parent / "static_fixtures"


def _run_ty(target: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["uv", "run", "ty", "check", "--output-format", "concise", str(target)],
        capture_output=True,
        text=True,
        cwd=Path(__file__).parent.parent,
    )


def test_valid_lambda_predicates_pass_the_type_checker():
    result = _run_ty(FIXTURES / "good_predicates.py")
    assert result.returncode == 0, (
        f"good predicates must type-check cleanly:\n{result.stdout}\n{result.stderr}"
    )


def test_junk_lambda_predicates_fail_the_type_checker():
    """`lambda t: True` (bool, not QueryNode) must be rejected statically.

    Bare-lambda RHS typing (`u.age >= "x"`) is NOT checkable today: it
    requires TypeScript-style mapped types (PEP 827, draft, targeting
    Python 3.16). When checkers support it, QueryProxy's attribute typing
    upgrades from FieldProxy[Any] with zero runtime change.
    """
    result = _run_ty(FIXTURES / "bad_predicates.py")
    assert result.returncode != 0, "bad_predicates.py must fail ty"
    assert "invalid-assignment" in result.stdout


def test_include_chains_pass_the_type_checker():
    """An included query stays Query[T]-shaped: .all() is list[T], .first()
    is T | None, and loaded access types as the declared annotation
    (#286, ADR-0008 — no distinct loaded type)."""
    result = _run_ty(FIXTURES / "good_includes.py")
    assert result.returncode == 0, (
        f"include chains must type-check cleanly:\n{result.stdout}\n{result.stderr}"
    )


def test_explicit_foreign_key_reads_pass_the_type_checker():
    """A foreign-key column reads as its annotation, `Relation[Team]` as
    `Team`, `Relation[Player | None]` as `Player | None`, and a reverse
    relation's `.all()` as `list[Player]`, with no ignore comment (#876)."""
    fixture = FIXTURES / "good_explicit_fk.py"
    source = fixture.read_text(encoding="utf-8")
    for read in (
        "assert_type(player.team_id, int)",
        "assert_type(player.team, Team)",
        "assert_type(player.mentor, Player | None)",
        "assert_type(await team.players.all(), list[Player])",
    ):
        assert read in source
    assert "ignore" not in source

    result = _run_ty(fixture)
    assert result.returncode == 0, (
        f"explicit foreign-key reads must type-check cleanly:\n{result.stdout}\n"
        f"{result.stderr}"
    )


def test_relation_assignment_passes_the_type_checker():
    """A forward relation takes its target, an unloaded relation read from
    another instance, and `None` when its key column is nullable (#880)."""
    result = _run_ty(FIXTURES / "good_relation_assignment.py")
    assert result.returncode == 0, (
        f"relation assignment must type-check cleanly:\n{result.stdout}\n"
        f"{result.stderr}"
    )


def test_relation_assignment_misuse_fails_the_type_checker():
    """`player.team = 5`, `player.team = None` on a required relation and
    `team.players = [player]` on a reverse relation are each a static error
    (#880)."""
    result = _run_ty(FIXTURES / "bad_relation_assignment.py")
    assert result.returncode != 0, "bad_relation_assignment.py must fail ty"
    assert result.stdout.count("invalid-assignment") == 3, result.stdout
    for line in (24, 25, 26):
        assert f"bad_relation_assignment.py:{line}:" in result.stdout


def _diagnostics(stdout: str, rule: str, line: int) -> list[str]:
    return [
        diagnostic
        for diagnostic in stdout.splitlines()
        if f"error[{rule}]" in diagnostic
        and f"bad_constructor_keys.py:{line}:" in diagnostic
    ]


def test_constructor_keys_fail_the_type_checker_as_the_runtime_refuses_them():
    """A model's constructor parameters, to `ty`, are exactly the keywords
    `Model.__init__` accepts: a required foreign-key column is a
    `missing-argument` whatever a relation keyword carries, and a relation,
    a many-to-many, a generated column and a retired field are each an
    `unknown-argument` (#894)."""
    result = _run_ty(FIXTURES / "bad_constructor_keys.py")
    assert result.returncode != 0, "bad_constructor_keys.py must fail ty"
    expected = {
        # line: (rule, the name it reports)
        49: [("missing-argument", "`team_id`"), ("unknown-argument", "`team`")],
        53: [("missing-argument", "`team_id`")],
        57: [("unknown-argument", "`players`")],
        61: [("unknown-argument", "`tags`")],
        65: [("unknown-argument", "`total`")],
        69: [("unknown-argument", "`bio`")],
    }
    for line, diagnostics in expected.items():
        for rule, name in diagnostics:
            found = _diagnostics(result.stdout, rule, line)
            assert len(found) == 1 and name in found[0], (
                f"line {line}: expected one {rule} naming {name}:\n{result.stdout}"
            )
    total = sum(len(diagnostics) for diagnostics in expected.values())
    assert f"Found {total} diagnostics" in result.stdout, result.stdout


def test_constructions_the_runtime_accepts_pass_the_type_checker():
    """Leaving out a generated column, a retired field, a relation, a
    defaulted field and a `PrivateAttr` while passing every required
    `Field(...)` column type-checks cleanly (#894)."""
    result = _run_ty(FIXTURES / "good_constructor_keys.py")
    assert result.returncode == 0, (
        f"constructions must type-check cleanly:\n{result.stdout}\n{result.stderr}"
    )


def test_a_pydantic_mixins_column_is_a_constructor_keyword():
    """A column a model takes from a `pydantic.BaseModel` mixin is a keyword
    of the model's constructor to `ty`, which is why the Models and fields
    guide teaches that mixin and not a plain class (#1028)."""
    result = _run_ty(FIXTURES / "good_mixin_columns.py")
    assert result.returncode == 0, (
        f"a mixin's column must type-check as a constructor keyword:\n"
        f"{result.stdout}\n{result.stderr}"
    )


@pytest.mark.parametrize(
    "declare",
    [
        lambda ferro: ferro.Forward("team_id", init=False),
        lambda ferro: ferro.Reverse("team_id", init=False),
        lambda ferro: ferro.ManyToMany(through="post_tags", init=False),
    ],
    ids=["Forward", "Reverse", "ManyToMany"],
)
def test_a_relation_takes_no_init_keyword_at_runtime(declare):
    """`init: Literal[False]` is in the relation's signature for the type
    checker only; at runtime the keyword stays refused (#894)."""
    import ferro

    with pytest.raises(TypeError, match="init"):
        declare(ferro)


def test_model_metaclass_names_ferro_field_specifiers():
    """`ModelMetaclass` carries its own `dataclass_transform`, naming
    Pydantic's three field specifiers and Ferro's four (#894). Pydantic's
    private `NoInitField` is a name for the checker only, as Pydantic's own
    metaclass holds its specifiers."""
    from pydantic.fields import Field as PydanticField
    from pydantic.fields import PrivateAttr

    import ferro
    from ferro.metaclass import ModelMetaclass

    transform = vars(ModelMetaclass)["__dataclass_transform__"]
    assert transform["kw_only_default"] is True
    specifiers = transform["field_specifiers"]
    assert len(specifiers) == 7
    assert specifiers[:2] == (PydanticField, PrivateAttr)
    assert specifiers[3:] == (
        ferro.Field,
        ferro.Forward,
        ferro.Reverse,
        ferro.ManyToMany,
    )


def test_ferro_imports_without_pydantics_private_no_init_field():
    """Ferro does not import Pydantic's private `NoInitField` at runtime, so
    a Pydantic without it (before 2.9) still imports Ferro (#894)."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import pydantic\n"
            "pydantic.BaseModel\n"
            "import pydantic._internal._model_construction as construction\n"
            "del construction.NoInitField\n"
            "import ferro\n",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_projected_chains_pass_the_type_checker():
    """Every selector form — tuple, single-field, dict-aliased, traversed at
    depth (#293) — yields Rows[Row] / Row | None and composes with the join
    chainers, statically."""
    result = _run_ty(FIXTURES / "good_projections.py")
    assert result.returncode == 0, (
        f"projected chains must type-check cleanly:\n{result.stdout}\n{result.stderr}"
    )


def test_projected_shape_misuse_fails_the_type_checker():
    """A `Row` where a model instance is expected must be rejected statically
    (#279), and mutating a projected query is a static error at the call site
    (#280, the `self: Never` pin)."""
    result = _run_ty(FIXTURES / "bad_projections.py")
    assert result.returncode != 0, "bad_projections.py must fail ty"
    assert "invalid-assignment" in result.stdout
    assert result.stdout.count("invalid-argument-type") >= 2, (
        "update() and delete() on a projected query must each be a static error"
    )


def test_each_update_form_passes_the_type_checker():
    """The recipe form and the keyword form each type-check, on `update()`
    and on `update.sql()`."""
    result = _run_ty(FIXTURES / "good_updates.py")
    assert result.returncode == 0, (
        f"update() forms must type-check cleanly:\n{result.stdout}\n{result.stderr}"
    )


def test_mixing_update_forms_fails_the_type_checker():
    """A recipe and keyword literals together is a static error on
    `update()` and on `update.sql()`, not only the runtime `TypeError`."""
    result = _run_ty(FIXTURES / "bad_updates.py")
    assert result.returncode != 0, "bad_updates.py must fail ty"
    assert result.stdout.count("no-matching-overload") == 2, (
        "the mixed form on update() and on update.sql() must each be a "
        f"static error:\n{result.stdout}"
    )


def test_include_misuse_fails_the_type_checker():
    """include() on a projected query (the `self: Never` pin, #287) and a
    string include selector are static errors at the call site."""
    result = _run_ty(FIXTURES / "bad_includes.py")
    assert result.returncode != 0, "bad_includes.py must fail ty"
    assert result.stdout.count("invalid-argument-type") >= 2, (
        "projected include() and a string selector must each be a static error"
    )


def test_query_ir_is_the_only_query_shape_in_rust():
    """FF-F F-4 exit gate: no `struct QueryNode` outside the IR crate."""
    repo = Path(__file__).parent.parent
    rust_roots = [repo / "src", repo / "crates"]
    ir_crate = repo / "crates" / "ferro-schema-ir"
    offenders = []
    for root in rust_roots:
        for rust_file in root.rglob("*.rs"):
            if ir_crate in rust_file.parents:
                continue
            if "struct QueryNode" in rust_file.read_text(encoding="utf-8"):
                offenders.append(str(rust_file))
    assert offenders == [], (
        f"legacy QueryNode shape resurfaced outside crates/ferro-schema-ir: {offenders}"
    )


def test_operator_predicate_surface_is_gone():
    nodes_src = Path("src/ferro/query/nodes.py").read_text(encoding="utf-8")
    assert "def col(" not in nodes_src
    assert "predicate_style" not in nodes_src
    builder_src = Path("src/ferro/query/builder.py").read_text(encoding="utf-8")
    assert "_deprecated_operator_query_node" not in builder_src
    metaclass_src = Path("src/ferro/metaclass.py").read_text(encoding="utf-8")
    assert "FieldProxy(" not in metaclass_src


def test_the_migration_calls_pass_the_type_checker():
    """`ferro.migrations.up/require_applied/status/check` and their three
    exceptions are typed as published (#521)."""
    result = _run_ty(FIXTURES / "good_migrations_api.py")
    assert result.returncode == 0, (
        f"the migration calls must type-check cleanly:\n{result.stdout}\n{result.stderr}"
    )


def test_ferro_migrations_publishes_the_calls_and_their_exceptions():
    import ferro.migrations as migrations
    from ferro import _core

    assert {
        "up",
        "require_applied",
        "status",
        "check",
        "PendingMigrationsError",
        "DatabaseAheadError",
        "MigrationRefused",
        "drift",
        "DriftReport",
        "render_op",
        "baseline",
        "remove_baseline",
        "BaselineReport",
        "atomic",
        "chunked",
        "irreversible",
        "nothing_to_reverse",
        "todo",
    } <= set(migrations.__all__)
    for name in migrations.__all__:
        assert getattr(migrations, name) is not None
    stub = Path("src/ferro/_core.pyi").read_text(encoding="utf-8")
    assert "def _default_connection_name() -> str | None:" in stub
    assert stub.count("tracking_schemas: list[str] = ...") == 3
    assert callable(_core._default_connection_name)


def test_up_and_require_applied_take_no_target():
    """A migration is applied whole (ADR-0040): neither application call
    takes a target, so a contract cannot be held back by an address in code."""
    import inspect

    from ferro.migrations import require_applied, up

    assert list(inspect.signature(up).parameters) == [
        "settings",
        "database",
        "using",
        "url",
        "lock_timeout",
        "allow_ahead",
        "progress",
        "on_event",
    ]
    assert list(inspect.signature(require_applied).parameters) == [
        "settings",
        "database",
        "using",
        "url",
        "allow_ahead",
    ]
    for call in (up, require_applied):
        with pytest.raises(TypeError, match="target"):
            _ = call(target="0002")  # ty: ignore[unknown-argument]


def test_pk_reads_as_the_keys_own_type():
    """`instance.pk` is `int` or `UUID` from a field named `id`, the stated
    type on `Article(Model[str])`, its subclass, a mixin-first model and a
    stated model with a non-key `id`, and `Any` on an unstated key under
    another name; `Note(account_id=ada.pk)` needs no `assert` (#906)."""
    fixture = FIXTURES / "good_pk.py"
    source = fixture.read_text(encoding="utf-8")
    for read in (
        "assert_type(ada.pk, int)",
        "assert_type(Token().pk, uuid.UUID)",
        'assert_type(Article(title="t").pk, str)',
        'assert_type(Sub(title="t").pk, str)',
        "assert_type(Clash().pk, str)",
        "Note(account_id=ada.pk)",
        "class Entry(Stamped, Model[str]):",
        'describe(Article(title="t"))',
        "names([Account, Article])",
    ):
        assert read in source
    assert "ignore" not in source and "assert ada" not in source

    result = _run_ty(fixture)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    revealed = [line for line in result.stdout.splitlines() if "revealed-type" in line]
    assert len(revealed) == 1 and revealed[0].endswith("`Any`"), result.stdout
    assert "Found 1 diagnostic" in result.stdout, result.stdout


def test_a_str_pk_fails_the_type_checker_as_an_int_foreign_key():
    """`Note(account_id=article.pk)` with a `str` key is an
    `invalid-argument-type` (#906)."""
    result = _run_ty(FIXTURES / "bad_pk.py")
    assert result.returncode != 0, "bad_pk.py must fail ty"
    assert "error[invalid-argument-type]" in result.stdout, result.stdout
    assert "bad_pk.py:24:" in result.stdout
    assert "Found 1 diagnostic" in result.stdout, result.stdout


def test_a_bare_model_annotation_passes_pyright_strict():
    """A bare `Model` and `list[type[Model]]` are no
    `reportMissingTypeArgument` in pyright's strict mode, and take a model
    that states its key type (#906)."""
    fixture = FIXTURES / "good_pk_pyright_strict.py"
    source = fixture.read_text(encoding="utf-8")
    assert source.startswith("# pyright: strict\n")
    assert "instance: Model)" in source and "list[type[Model]]" in source
    assert "describe(Article())" in source and "names([Article])" in source

    root = Path(__file__).parent.parent
    result = subprocess.run(
        [
            "uvx",
            # Pinned, so a new pyright release cannot change what this asserts.
            "pyright@1.1.414",
            "--pythonpath",
            sys.executable,
            "--outputjson",
            str(fixture),
        ],
        capture_output=True,
        text=True,
        cwd=root,
    )
    assert '"generalDiagnostics"' in result.stdout, result.stderr
    assert "reportMissingTypeArgument" not in result.stdout, result.stdout
    assert "reportArgumentType" not in result.stdout, result.stdout


def test_a_declared_model_input_is_built_by_typed_keywords():
    """A declared write DTO's constructor takes its fields as typed keywords,
    `create_instance()` returns the model, a `**` of `dict[str, Any]` passes,
    and `body.title` types as the field (the known limit: only the run time
    refuses it)."""
    result = _run_ty(FIXTURES / "good_model_input.py")
    assert result.returncode == 0, (
        f"model input constructions must type-check cleanly:\n{result.stdout}\n"
        f"{result.stderr}"
    )


def test_a_declared_model_update_takes_any_keywords():
    """A declared update DTO's constructor is untyped, `(**values: Any)`, so a
    partial body passes, and `update_instance` returns `frozenset[str]`."""
    result = _run_ty(FIXTURES / "good_model_update.py")
    assert result.returncode == 0, (
        f"model update constructions must type-check cleanly:\n{result.stdout}\n"
        f"{result.stderr}"
    )


def test_a_model_input_misuse_fails_the_type_checker():
    """`title=5`, a misspelt key, a declared key left out and `body.nope`
    are each flagged, on their own lines."""
    result = _run_ty(FIXTURES / "bad_model_input.py")
    assert result.returncode != 0, "bad_model_input.py must fail ty"
    found = sorted(
        (int(line.split(":")[1]), line.split("error[")[1].split("]")[0])
        for line in result.stdout.splitlines()
        if "bad_model_input.py:" in line and "error[" in line
    )
    assert found == [
        (20, "invalid-argument-type"),
        (21, "missing-argument"),
        (21, "unknown-argument"),
        (22, "missing-argument"),
        (23, "unresolved-attribute"),
    ], result.stdout


def test_a_model_readers_class_facts_pass_the_type_checker():
    """A reader class's `dto_columns` is `tuple[str, ...]` and its `dto_name`
    is `str`, read from `type[ModelReader[Article]]` and from what
    `create_dto` returns for a `Read`."""
    result = _run_ty(FIXTURES / "good_model_readers.py")
    assert result.returncode == 0, (
        f"model reader class facts must type-check cleanly:\n{result.stdout}\n"
        f"{result.stderr}"
    )


def test_model_dtos_types_each_entry_as_what_it_resolves_to():
    """`Model.dtos()[name]` is a read DTO's model reader or a write or update
    DTO's model input class, and a caller narrows it with `issubclass` before
    reading `dto_columns` or building a body."""
    result = _run_ty(FIXTURES / "good_model_dtos.py")
    assert result.returncode == 0, (
        f"Model.dtos() entries must type-check once narrowed:\n{result.stdout}\n"
        f"{result.stderr}"
    )


def test_a_declared_reader_is_a_real_type_to_the_type_checker():
    """A fetch through `class ColumnCard(ModelReader[Column])` returns it, a
    list fetch a list of it, a row's field and nested reader read as declared,
    and a predicate may name a column the reader does not list."""
    result = _run_ty(FIXTURES / "good_declared_readers.py")
    assert result.returncode == 0, (
        f"declared readers must type-check cleanly:\n{result.stdout}\n{result.stderr}"
    )


def test_a_declared_reader_misuse_fails_the_type_checker():
    """An unlisted column read off a row, a row assigned to the model's type
    and a list of rows to `list[<Model>]` are each flagged, on their own lines."""
    result = _run_ty(FIXTURES / "bad_declared_readers.py")
    assert result.returncode != 0, "bad_declared_readers.py must fail ty"
    # Every diagnostic, a warning included, so no other one slips by.
    found = sorted(
        (int(line.split(":")[1]), line.split("[", 1)[1].split("]")[0])
        for line in result.stdout.splitlines()
        if "bad_declared_readers.py:" in line
    )
    assert found == [
        (22, "unresolved-attribute"),
        (23, "invalid-assignment"),
        (24, "invalid-assignment"),
    ], result.stdout
