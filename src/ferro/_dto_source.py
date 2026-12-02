"""The source `ferro dto sync` writes: one `<module>_dtos.py` beside each models module.

```python {test=compile reason="a generated module, importing the models module beside it"}
# articles_dtos.py, beside articles.py
class ArticleWrite(BaseModel):
    model_config = config(Article, extra="forbid")
    __ferro_dto__ = (Article, "ArticleWrite")

    title: Annotated[str, column(Article, "title")]
    tags: list[str] = column(Article, "tags")
```

The file holds what a type checker reads: each class's name, its fields in
the lambda's order, their types, and which are required. Each field's type
checks and constraints are read from the model at import, through
`ferro.dto.column` (`ferro.dto.update_column` in an update class) and
`ferro.dto.config`; no validator function is carried, since the model runs
every validator once, on the whole row. A read class checks types only:
`config(Article, kind="read")` leaves out every setting that constrains or
changes a value, and each field is required, typed as `ferro.dto` decides
(no constraint at any depth, the key without `None`), with a serializer on
the column kept through `ferro.dto.serializers`.
Its text depends only on the declarations, so a second sync writes the same
bytes.
"""

from __future__ import annotations

import builtins
import contextlib
import enum
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import re
import sys
import types
import typing
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .dto import (
    DTOS_SUFFIX,
    Dto,
    DtoColumn,
    DtoNested,
    DtoRefusal,
    module_dtos,
)

if TYPE_CHECKING:
    from .settings import FerroSettings

_HEADER = """\
# Written by `ferro dto sync` from the DTOs declared in {module}. Do not edit
# this file: change __ferro_dtos__ there and run `ferro dto sync` again.
# fmt: off
# ruff: noqa
"""

_LITERALS = (str, int, bool, bytes, type(None))


def planned_files(settings: FerroSettings) -> dict[Path, str]:
    """Return every generated file's path and text for a project's models.

    Each configured database's models are imported; each module whose models
    declare a DTO gets one file.

    Args:
        settings: The project configuration that names the models modules.

    Returns:
        Each generated file's path, beside its models module, mapped to its
            text.

    Raises:
        SettingsError: No config file was found, or a database's models
            cannot be imported.
        DtoRefusal: A declaration is refused, or a file sync did not write
            stands where a module's DTOs go; the message names the fix.
    """
    planned = {
        dtos_path(module): render_module(module, dtos)
        for module, dtos in _declared(settings).items()
        if dtos
    }
    for path in planned:
        if path.exists() and not _is_generated(path):
            raise DtoRefusal(
                f"{path} was not written by `ferro dto sync`, and sync writes the "
                f"DTOs its models module declares there; move or rename it, so "
                f"sync can write that file without losing yours"
            )
    return planned


def leftover_files(settings: FerroSettings) -> list[Path]:
    """Return each generated file whose models module declares no DTO any more.

    A file is generated when its first line is the one `ferro dto sync`
    writes; a hand-written `<module>_dtos.py` beside the module is never
    one.

    Args:
        settings: The project configuration that names the models modules.

    Returns:
        The paths `ferro dto sync` removes, sorted.

    Raises:
        SettingsError: No config file was found, or a database's models
            cannot be imported.
        DtoRefusal: A declaration is refused; the message names the fix.
    """
    paths = (
        dtos_path(module)
        for module, dtos in _declared(settings).items()
        if not dtos and getattr(sys.modules.get(module), "__file__", None)
    )
    return sorted(path for path in paths if _is_generated(path))


def pending_files(settings: FerroSettings) -> dict[Path, str]:
    """Return each generated file that differs from what `ferro dto sync` writes, and why.

    Nothing is written, and no generated file on disk is run.

    Args:
        settings: The project configuration that names the models modules.

    Returns:
        Each such path, sorted, mapped to the reason: missing, stale (its
            models changed since it was written), edited, or a leftover of
            a module that declares no DTO.

    Raises:
        SettingsError: No config file was found, or a database's models
            cannot be imported.
        DtoRefusal: A declaration is refused, or a file sync did not write
            stands where a module's DTOs go; the message names the fix.
    """
    pending: dict[Path, str] = {}
    for path, text in planned_files(settings).items():
        if not path.is_file():
            pending[path] = "is missing"
            continue
        written = path.read_text(encoding="utf-8", errors="replace")
        if written == text:
            continue
        found = read_check_call(written)
        if found is not None and found != read_check_call(text):
            pending[path] = "is stale: its models' DTOs changed since it was written"
        else:
            # The same check line, or one sync never writes: a person edited it.
            pending[path] = "was edited by hand"
    for path in leftover_files(settings):
        pending[path] = "is left over: its models module declares no DTO any more"
    return dict(sorted(pending.items()))


def write_check_call(module_name: str, fingerprint: str, targets: Sequence[str]) -> str:
    """The `require_current(...)` line that refuses a stale generated file.

    `read_check_call` reads it back; the two are the only code that knows
    the line's text.
    """
    arguments = ", ".join(f'"{name}"' for name in (module_name, fingerprint, *targets))
    return f"require_current({arguments})"


_CHECK_CALL = re.compile(
    r'^require_current\(("[^"\n]*"(?:, "[^"\n]*")*)\)$', re.MULTILINE
)
"""The line `write_check_call` writes, its quoted arguments captured."""


def read_check_call(text: str) -> tuple[str, str, tuple[str, ...]] | None:
    """Return the models module, fingerprint and target modules a generated file's check line holds.

    Returns `None` when `text` holds no line `write_check_call` writes, such
    as one a hand edit left with fewer than its two arguments.
    """
    match = _CHECK_CALL.search(text)
    if match is None:
        return None
    arguments = re.findall(r'"([^"]*)"', match.group(1))
    if len(arguments) < 2:
        return None
    module_name, fingerprint, *targets = arguments
    return module_name, fingerprint, tuple(targets)


def _declared(settings: FerroSettings) -> dict[str, list[Dto]]:
    """Every module that holds a configured database's model, or is named as a models module, and its DTOs."""
    if not settings.databases:
        settings.database()  # raises the refusal that says where it searched
    modules: dict[str, None] = {}
    configured = [
        module for database in settings.databases.values() for module in database.models
    ]
    with _current_dtos(configured):
        for database in settings.databases.values():
            models = database.import_models()
            modules.update(dict.fromkeys(database.models))
            modules.update(dict.fromkeys(model.__module__ for model in models))
    return {module: module_dtos(module) for module in modules}


@contextlib.contextmanager
def _current_dtos(models_modules: list[str]) -> Iterator[None]:
    """While the models are imported, a generated module is what sync would write now.

    The application the models live in may import its generated files on
    the way to the models (a package `__init__` that imports its routes,
    which import `app.models_dtos`). The file on disk may be stale, which
    refuses its import, or not written yet, so sync and check could not
    run. Within this block an import of a generated file, or of a missing
    `<module>_dtos` beside a models module, runs the source sync would
    write from the current declarations instead, so code that reads the
    classes at import sees the classes sync is about to write. Before it
    resolves a module's DTOs, it imports every configured models module, so
    a nested field's target is defined whichever module the import reached
    first. The modules it ran are removed after the block, so a later import
    reads the disk.
    """
    finder = _CurrentDtosFinder(models_modules)
    sys.meta_path.insert(0, finder)
    try:
        yield
    finally:
        sys.meta_path.remove(finder)
        for name in finder.made:
            sys.modules.pop(name, None)


class _CurrentDtosFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Finds a generated module and runs the source sync would write for it."""

    def __init__(self, models_modules: list[str]) -> None:
        self.models_modules = models_modules
        """The configured models modules, imported before any DTO is resolved."""
        self.made: list[str] = []
        """Each module this finder ran, to remove when the import is done."""

    def find_spec(
        self, fullname: str, path: Any, target: Any = None
    ) -> importlib.machinery.ModuleSpec | None:
        if not fullname.endswith(DTOS_SUFFIX):
            return None
        on_disk = importlib.machinery.PathFinder.find_spec(fullname, path)
        origin = on_disk.origin if on_disk is not None else None
        if origin is not None and not _is_generated(Path(origin)):
            return None
        models = fullname.removesuffix(DTOS_SUFFIX)
        if origin is None and importlib.util.find_spec(models) is None:
            return None
        return importlib.util.spec_from_loader(fullname, self, origin=origin)

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
        return None

    def exec_module(self, module: types.ModuleType) -> None:
        name = module.__name__
        models = name.removesuffix(DTOS_SUFFIX)
        for configured in (*self.models_modules, models):
            importlib.import_module(configured)
        dtos = module_dtos(models)
        origin = module.__spec__.origin if module.__spec__ else None
        if not dtos and origin is not None:
            raise DtoRefusal(
                f"{name} is imported while the models are, but {models} declares "
                f"no DTO any more, so sync removes {origin}; stop importing "
                f"{name}, then run `ferro dto sync` again"
            )
        if not dtos:
            raise ModuleNotFoundError(
                f"No module named {name!r}: {models} declares no DTO", name=name
            )
        self.made.append(name)
        source = render_module(models, dtos)
        exec(compile(source, origin or f"<{name}>", "exec"), module.__dict__)


def _is_generated(path: Path) -> bool:
    """Whether `path` is a file whose first line is the one `ferro dto sync` writes."""
    if not path.is_file():
        return False
    with path.open(encoding="utf-8", errors="replace") as file:
        return file.readline().startswith(_HEADER.split("{module}")[0])


def render_module(module_name: str, dtos: list[Dto]) -> str:
    """Return the text of the generated module for one models module's DTOs.

    Args:
        module_name: The models module's dotted name, such as `articles`.
        dtos: The module's resolved DTOs, in the order to write them.

    Returns:
        The text of `<module_name>_dtos.py`.

    Raises:
        DtoRefusal: A field's type cannot be written as source; the message
            names the fix.
    """
    header, imports, rest = _source(module_name, dtos)
    digest = _digest(header + imports + rest)
    # The models modules nested fields point into, which the check imports
    # before it resolves, so a target named by string is defined.
    targets = sorted(
        {
            nested.model.__module__
            for dto in dtos
            for nested in dto.nested_fields
            if nested.model.__module__ != module_name
        }
    )
    check = _CURRENT_NOTE + write_check_call(module_name, digest, targets)
    return f"{header}\n{_CHECK_IMPORT}\n{check}\n\n{imports}\n\n{rest}"


def source_digest(dtos: list[Dto]) -> str:
    """The digest of the file `dtos` give, as its `require_current` call holds it."""
    module_name = dtos[0].model.__module__ if dtos else ""
    header, imports, rest = _source(module_name, dtos)
    return _digest(header + imports + rest)


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _source(module_name: str, dtos: list[Dto]) -> tuple[str, str, str]:
    """The file's header, its imports, and its classes.

    The `require_current` call stands after the header, ahead of the
    imports, so a stale file is refused before it imports a model the
    module no longer has or a class body reads a column that left it.
    """
    imports = _Imports(
        {dto.name for dto in dtos}
        | {
            column.name
            for dto in dtos
            for column in dto.columns
            # A read field is annotated only, so it binds no name.
            if dto.kind == "update"
            or (dto.kind == "write" and not column.field.is_required())
        }
    )
    classes = [_render_class(dto, imports) for dto in dtos]
    late = imports.render_late()
    rest = "\n\n".join([*classes, *([_LATE_NOTE + late] if late else [])])
    return _HEADER.format(module=module_name), imports.render(), rest


_CHECK_IMPORT = "from ferro.dto import require_current\n"
"""The import the staleness check runs on, ahead of every other import."""

_CURRENT_NOTE = """\
# Refuses this file, before it imports a model or builds a class, once sync
# would write any other line of it differently.
"""

_LATE_NOTE = """\
# Imported after the classes, so two generated files whose read DTOs nest
# each other can import one another.
"""


def _render_class(dto: Dto, imports: _Imports) -> str:
    model = imports.name(dto.model)
    base = imports.need("pydantic", "BaseModel")
    config = imports.need("ferro.dto", "config")
    settings = 'kind="read"' if dto.kind == "read" else 'extra="forbid"'
    lines = [
        f"class {dto.name}({base}):",
        f"    model_config = {config}({model}, {settings})",
        f'    __ferro_dto__ = ({model}, "{dto.name}")',
        *_serializers_note(dto),
        "",
    ]
    for column in dto.columns:
        where = f"{dto.model.__name__}.{column.name}"
        if dto.kind == "read":
            lines.append(f"    {column.name}: {_read_field(dto, column, imports)}")
            continue
        if column.input_type is not None:
            annotation = imports.type(
                column.field_type,
                where,
                shown=column.input_type,
                what="the field's declared input type",
            )
        else:
            annotation = imports.type(column.field_type, where, shown=column.annotation)
        column_ = imports.need(
            "ferro.dto", "update_column" if dto.kind == "update" else "column"
        )
        reference = f'{column_}({model}, "{column.name}")'
        if dto.kind == "update":
            lines.append(f"    {column.name}: {annotation} = {reference}")
        elif column.field.is_required():
            annotated = imports.need("typing", "Annotated")
            lines.append(f"    {column.name}: {annotated}[{annotation}, {reference}]")
        else:
            lines.append(f"    {column.name}: {annotation} = {reference}")
    for nested in dto.nested_fields:
        lines.append(f"    {nested.name}: {_nested_field(dto, nested, imports)}")
    return "\n".join(lines) + "\n"


def _serializers_note(dto: Dto) -> list[str]:
    """The comment naming the model's field serializers a read class sends values through."""
    sent = [
        f"{column.field_serializer} on {column.name}"
        for column in dto.columns
        if column.field_serializer is not None
    ]
    if not sent:
        return []
    return [
        f"    # Sends values through {dto.model.__name__}'s field serializers: "
        + ", ".join(sent)
    ]


def _nested_field(dto: Dto, nested: DtoNested, imports: _Imports) -> str:
    """A nested field's source: the target's read DTO, quoted, as it may be defined later.

    A target in this module is a class of this file; one in another module
    is imported from that module's generated file at the end of this one.
    """
    spelled = (
        nested.target
        if nested.model.__module__ == dto.model.__module__
        else imports.late(nested.model.__module__ + DTOS_SUFFIX, nested.target)
    )
    annotated = imports.need("typing", "Annotated")
    helper = imports.need("ferro.dto", "nested")
    optional = " | None" if nested.nullable else ""
    reference = f'{helper}({imports.name(dto.model)}, "{nested.name}")'
    return f'{annotated}["{spelled}{optional}", {reference}]'


def _read_field(dto: Dto, column: DtoColumn, imports: _Imports) -> str:
    """A read field's source, as `ferro.dto` decides its type and serializers."""
    annotation = column.field_type
    serializers = None
    if column.serializers:
        helper = imports.need("ferro.dto", "serializers")
        serializers = f'{helper}({imports.name(dto.model)}, "{column.name}")'
    where = f"{dto.model.__name__}.{column.name}"
    written = imports.type(annotation, where, serializers=serializers)
    if column.field_serializer is None:
        return written
    annotated = imports.need("typing", "Annotated")
    helper = imports.need("ferro.dto", "serializer_of")
    model = imports.name(dto.model)
    return f'{annotated}[{written}, {helper}({model}, "{column.name}")]'


def dtos_path(module_name: str) -> Path:
    """Where `<module_name>_dtos` imports from: beside the module, or beside its package."""
    source = Path(sys.modules[module_name].__file__ or "")
    if source.name == "__init__.py":
        return source.parent.parent / f"{source.parent.name}{DTOS_SUFFIX}.py"
    return source.with_name(f"{source.stem}{DTOS_SUFFIX}.py")


class _Imports:
    """How a generated module spells each name it reads, and the imports that bind them.

    The file binds names in two scopes: the module binds each DTO class, and
    a class body binds each field that has a default (an annotation alone
    binds nothing). A name read bare in either scope would read that binding
    instead of the import, so a name the file binds is never spelled bare:
    it is read through its module (`datetime.date`), and the module through
    an alias (`_datetime.date`) when the file binds the module's name too. A
    builtin the file binds is spelled `builtins.str` the same way.
    """

    def __init__(self, bound: set[str]) -> None:
        self._bound = bound | {"model_config", "__ferro_dto__"}
        """Every name the file binds over an import: classes and defaulted fields."""
        self._bare: dict[str, object] = {}
        """Each name spelled bare, and the object it names."""
        self._from: dict[str, set[str]] = {}
        self._modules: dict[str, str] = {}
        """Each module read through its name, and how the file spells it."""
        self._serializers: str | None = None
        """While a read type is written, the source of its serializers."""
        self._late: dict[tuple[str, str], object] = {}
        """Each class of another generated module, imported at the file's end."""

    def need(self, module: str, name: str) -> str:
        """Spell `name`, an attribute of the imported `module`."""
        return self._spell(module, name, getattr(sys.modules[module], name))

    def late(self, module: str, name: str) -> str:
        """Spell `name`, a class of the generated `module`, which this file imports last.

        The generated module may not be written yet, so the class stands as
        a marker of its own.
        """
        return self._spell(
            module, name, self._late.setdefault((module, name), object())
        )

    def name(self, target: Any) -> str:
        """Spell `target`, a class or a type alias, importing it."""
        module = target.__module__
        qualname = getattr(target, "__qualname__", target.__name__)
        head, dot, rest = qualname.partition(".")
        owner = getattr(sys.modules.get(module), head, None)
        if owner is None or "<locals>" in qualname:
            raise _Unwritable(
                f"{qualname} is not defined at the top level of {module}",
                f"define {qualname.split('.<locals>.')[-1]} at module level",
            )
        spelled = self._spell(_public_module(module, head, owner), head, owner)
        return spelled + dot + rest

    def _spell(self, module: str, name: str, owner: object) -> str:
        tops = {spelled.split(".")[0] for spelled in self._modules.values()}
        if (
            name not in self._bound
            and name not in tops
            and getattr(builtins, name, owner) is owner
            and self._bare.setdefault(name, owner) is owner
        ):
            if module != "builtins":
                self._from.setdefault(module, set()).add(name)
            return name
        return f"{self._module(module)}.{name}"

    def _module(self, module: str) -> str:
        """Spell `module` itself: its own name, or an alias the file binds nothing else to."""
        if module not in self._modules:
            taken = self._bound | set(self._bare)
            spelled = module
            if module.split(".")[0] in taken:
                spelled = "_" + module.replace(".", "_")
                while spelled in taken:
                    spelled = "_" + spelled
            self._modules[module] = spelled
        return self._modules[module]

    def type(
        self,
        annotation: Any,
        where: str,
        serializers: str | None = None,
        shown: Any = None,
        what: str = "the field's type",
    ) -> str:
        """The source of a field's type, or a refusal that names the field and the fix.

        With `serializers`, the source of a read type's serializers, each
        `Annotated` form in `annotation` is written with it as its metadata.
        A refusal quotes `shown`, the type as the model declares it, when
        given, and `annotation` otherwise, naming it as `what`.
        """
        self._serializers = serializers
        try:
            return self._type(annotation)
        except _Unwritable as unwritable:
            raise DtoRefusal(
                f"{where}: ferro dto sync cannot write {what} "
                f"{_shown(annotation if shown is None else shown)} as source, "
                f"since {unwritable.reason}; "
                f"{unwritable.fix}"
            ) from None
        finally:
            self._serializers = None

    def _type(self, annotation: Any) -> str:
        if annotation is None or annotation is type(None):
            return "None"
        if annotation is Ellipsis:
            return "..."
        if annotation is Any:
            return self.need("typing", "Any")
        if isinstance(annotation, list):
            return "[" + ", ".join(self._type(arg) for arg in annotation) + "]"
        if isinstance(annotation, typing.TypeAliasType):
            return self.name(annotation)
        origin = typing.get_origin(annotation)
        args = typing.get_args(annotation)
        if origin is typing.Annotated and self._serializers is not None:
            annotated = self.need("typing", "Annotated")
            inner = self._type(annotation.__origin__)
            return f"{annotated}[{inner}, {self._serializers}]"
        if origin is typing.Annotated:
            raise _Unwritable(
                "its Annotated metadata sits inside the type",
                "name that type with a `type` statement at module level, as "
                "`type PositiveInt = Annotated[int, Gt(0)]`, and annotate the "
                "field with the name",
            )
        if origin in (typing.Union, types.UnionType):
            return " | ".join(self._type(arg) for arg in args)
        if origin is typing.Literal:
            literal = self.need("typing", "Literal")
            return f"{literal}[{', '.join(self._literal(arg) for arg in args)}]"
        if origin is not None:
            listed = ", ".join(self._type(arg) for arg in args) if args else "()"
            return f"{self._type(origin)}[{listed}]"
        if isinstance(annotation, type):
            return self.name(annotation)
        raise _Unwritable(
            "it names no class",
            "annotate the field with a class, a union or a generic of classes",
        )

    def _literal(self, value: Any) -> str:
        if isinstance(value, enum.Enum):
            return f"{self.name(type(value))}.{value.name}"
        if type(value) in _LITERALS:
            return repr(value)
        raise _Unwritable(
            f"the Literal value {value!r} is no str, int, bool, bytes, None "
            "or enum member",
            "list only such values in the Literal",
        )

    def render(self) -> str:
        """The import lines of every module but the generated ones, sorted, one block."""
        return self._lines(late=False)

    def render_late(self) -> str:
        """The import lines of the generated modules, for the file's end; empty for none."""
        return self._lines(late=True) if self._late else ""

    def _lines(self, *, late: bool) -> str:
        modules = {module for module, _ in self._late}
        lines = [
            f"from {module} import {', '.join(sorted(names))}"
            for module, names in self._from.items()
            if (module in modules) == late
        ]
        lines += [
            f"import {module}" if spelled == module else f"import {module} as {spelled}"
            for module, spelled in self._modules.items()
            if (module in modules) == late
        ]
        return "\n".join(sorted(lines, key=_import_order)) + "\n"


def _public_module(module: str, name: str, owner: object) -> str:
    """The shortest parent of `module` that exports `owner` as `name`.

    `pydantic.types.SecretStr` is imported from `pydantic`, as a person
    would write it.
    """
    parts = module.split(".")
    for end in range(1, len(parts)):
        parent = ".".join(parts[:end])
        if getattr(sys.modules.get(parent), name, None) is owner:
            return parent
    return module


def _import_order(line: str) -> tuple[str, str]:
    module = line.split()[1]
    return (module, line)


def _shown(annotation: Any) -> str:
    """A type as a person wrote it: `list[...]` in full, a class by its name."""
    if typing.get_origin(annotation) is None and isinstance(annotation, type):
        return annotation.__name__
    return repr(annotation).replace("typing.", "")


class _Unwritable(Exception):
    """A type the generator cannot write as source: why, and what to do."""

    def __init__(self, reason: str, fix: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fix = fix
