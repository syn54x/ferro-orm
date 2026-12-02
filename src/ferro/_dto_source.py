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
the lambda's order, their types, and which are required. Every rule is read
from the model at import, through `ferro.dto.column` (`ferro.dto.update_column`
in an update class) and `ferro.dto.config`. A read class checks types only:
`config(Article, kind="read")` leaves out every setting that constrains or
changes a value, and each field is required, typed as `ferro.dto` decides
(no constraint at any depth, the key without `None`), with a serializer on
the column kept through `ferro.dto.serializers`.
Its text depends only on the declarations, so a second sync writes the same
bytes.
"""

from __future__ import annotations

import builtins
import enum
import hashlib
import re
import sys
import types
import typing
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .dto import (
    FERRO_DTOS,
    Dto,
    DtoColumn,
    DtoRefusal,
    _carried_validators,
    _module_dtos,
    _nested_target,
    _read_type,
)

if TYPE_CHECKING:
    from .settings import FerroSettings

DTOS_SUFFIX = "_dtos"
"""What a models module's name gains to name its generated module."""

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
        DtoRefusal: A declaration is refused, or two DTOs of one module would
            share a class name; the message names the fix.
    """
    return {
        _dtos_path(module): render_module(module, dtos)
        for module, dtos in _declared(settings).items()
        if dtos
    }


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
        _dtos_path(module)
        for module, dtos in _declared(settings).items()
        if not dtos and getattr(sys.modules.get(module), "__file__", None)
    )
    return sorted(path for path in paths if _is_generated(path))


def pending_files(settings: FerroSettings) -> dict[Path, str]:
    """Return each generated file that differs from what `ferro dto sync` writes, and why.

    Nothing is written, and no generated file is imported.

    Args:
        settings: The project configuration that names the models modules.

    Returns:
        Each such path, sorted, mapped to the reason: missing, stale (its
            models changed since it was written), edited, or a leftover of
            a module that declares no DTO.

    Raises:
        SettingsError: No config file was found, or a database's models
            cannot be imported.
        DtoRefusal: A declaration is refused; the message names the fix.
    """
    pending: dict[Path, str] = {}
    for path, text in planned_files(settings).items():
        if not path.is_file():
            pending[path] = "is missing"
            continue
        written = path.read_text(encoding="utf-8", errors="replace")
        if written == text:
            continue
        if _FINGERPRINT.findall(written) != _FINGERPRINT.findall(text):
            pending[path] = "is stale: its models' DTOs changed since it was written"
        else:
            pending[path] = "was edited by hand"
    for path in leftover_files(settings):
        pending[path] = "is left over: its models module declares no DTO any more"
    return dict(sorted(pending.items()))


_FINGERPRINT = re.compile(r'require_current\("[^"]*", "([0-9a-f]+)"\)')
"""The call that ends a generated file, holding the fingerprint it was written from."""


def _declared(settings: FerroSettings) -> dict[str, list[Dto]]:
    """Every module that holds a configured database's model, or is named as a models module, and its DTOs."""
    if not settings.databases:
        settings.database()  # raises the refusal that says where it searched
    modules: dict[str, None] = {}
    for database in settings.databases.values():
        models = database.import_models()
        modules.update(dict.fromkeys(database.models))
        modules.update(dict.fromkeys(model.__module__ for model in models))
    return {module: _module_dtos(module) for module in modules}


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
        DtoRefusal: Two DTOs share a class name, a DTO is named as a model,
            or a field's type cannot be written as source; the message names
            the fix.
    """
    body, require = _source(module_name, dtos)
    digest = _digest(body)
    return f'{body}\n\n{_CURRENT_NOTE}{require}("{module_name}", "{digest}")\n'


def _source_digest(dtos: list[Dto]) -> str:
    """The digest of the file `dtos` give, as its last line holds it."""
    module_name = dtos[0].model.__module__ if dtos else ""
    return _digest(_source(module_name, dtos)[0])


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _source(module_name: str, dtos: list[Dto]) -> tuple[str, str]:
    """The file's text but its last line, and how it spells `require_current`."""
    _refuse_clashing_names(module_name, dtos)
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
    require = imports.need("ferro.dto", "require_current")
    late = imports.render_late()
    body = "\n\n".join(
        [
            _HEADER.format(module=module_name) + "\n" + imports.render(),
            *classes,
            *([_LATE_NOTE + late] if late else []),
        ]
    )
    return body, require


_CURRENT_NOTE = """\
# Refuses this file once sync would write any line above differently.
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
        *_validators_note(dto),
        "",
    ]
    for column in dto.columns:
        where = f"{dto.model.__name__}.{column.name}"
        if dto.kind == "read":
            lines.append(f"    {column.name}: {_read_field(dto, column, imports)}")
            continue
        annotation = imports.type(column.annotation, where)
        column_ = imports.need(
            "ferro.dto", "update_column" if dto.kind == "update" else "column"
        )
        reference = f'{column_}({model}, "{column.name}")'
        if dto.kind == "update":
            if not _admits_none(column.annotation):
                annotation += " | None"
            lines.append(f"    {column.name}: {annotation} = {reference}")
        elif column.field.is_required():
            annotated = imports.need("typing", "Annotated")
            lines.append(f"    {column.name}: {annotated}[{annotation}, {reference}]")
        else:
            lines.append(f"    {column.name}: {annotation} = {reference}")
    for relation, target in dto.nested.items():
        lines.append(f"    {relation}: {_nested_field(dto, relation, target, imports)}")
    return "\n".join(lines) + "\n"


def _validators_note(dto: Dto) -> list[str]:
    """The comment naming the model's field validators a write or update class runs."""
    if dto.kind == "read":
        return []
    carried = [
        f"{validator} on {column.name}"
        for column in dto.columns
        for validator in _carried_validators(dto.model, column.name)
    ]
    if not carried:
        return []
    return [f"    # Runs {dto.model.__name__}'s field validators: {', '.join(carried)}"]


def _nested_field(dto: Dto, relation: str, target: str, imports: _Imports) -> str:
    """A nested field's source: the target's read DTO, quoted, as it may be defined later.

    A target in this module is a class of this file; one in another module
    is imported from that module's generated file at the end of this one.
    """
    nests = f"{dto.model.__name__}.{FERRO_DTOS}[{dto.name!r}] nests {relation!r}"
    to, nullable = _nested_target(dto.model, relation, nests, target)
    spelled = (
        target
        if to.__module__ == dto.model.__module__
        else imports.late(to.__module__ + DTOS_SUFFIX, target)
    )
    annotated = imports.need("typing", "Annotated")
    helper = imports.need("ferro.dto", "nested")
    optional = " | None" if nullable else ""
    reference = f'{helper}({imports.name(dto.model)}, "{relation}")'
    return f'{annotated}["{spelled}{optional}", {reference}]'


def _read_field(dto: Dto, column: DtoColumn, imports: _Imports) -> str:
    """A read field's source, as `ferro.dto` decides its type and serializers."""
    annotation, kept = _read_type(dto.model, column.name)
    serializers = None
    if kept:
        helper = imports.need("ferro.dto", "serializers")
        serializers = f'{helper}({imports.name(dto.model)}, "{column.name}")'
    where = f"{dto.model.__name__}.{column.name}"
    return imports.type(annotation, where, serializers=serializers)


def _admits_none(annotation: Any) -> bool:
    """Whether a field's type already lists `None`, so an update field adds no second one."""
    return annotation is None or (
        typing.get_origin(annotation) in (typing.Union, types.UnionType)
        and type(None) in typing.get_args(annotation)
    )


def _refuse_clashing_names(module_name: str, dtos: list[Dto]) -> None:
    """Refuse a DTO name used twice in the module, or equal to one of its models' names."""
    from .models import Model

    models = {dto.model.__name__: dto.model for dto in dtos}
    module = sys.modules.get(module_name)
    for value in vars(module).values() if module is not None else ():
        if (
            isinstance(value, type)
            and issubclass(value, Model)
            and value.__module__ == module_name
        ):
            models.setdefault(value.__name__, value)
    first: dict[str, Dto] = {}
    for dto in dtos:
        declares = f"{dto.model.__name__}.__ferro_dtos__"
        if dto.name in models:
            raise DtoRefusal(
                f"{declares} declares the DTO {dto.name!r}, the name of the model "
                f"{module_name}.{dto.name}, and both are imported into "
                f"{module_name}{DTOS_SUFFIX}; rename the DTO, as "
                f"'{dto.model.__name__}{dto.kind.capitalize()}'"
            )
        earlier = first.setdefault(dto.name, dto)
        if earlier is not dto:
            raise DtoRefusal(
                f"{declares} and {earlier.model.__name__}.__ferro_dtos__ both "
                f"declare the DTO {dto.name!r}, and one module's DTOs are classes "
                f"of one file, {module_name}{DTOS_SUFFIX}; rename one of them, as "
                f"'{dto.model.__name__}{dto.kind.capitalize()}'"
            )


def _dtos_path(module_name: str) -> Path:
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

    def type(self, annotation: Any, where: str, serializers: str | None = None) -> str:
        """The source of a field's type, or a refusal that names the field and the fix.

        With `serializers`, the source of a read type's serializers, each
        `Annotated` form in `annotation` is written with it as its metadata.
        """
        self._serializers = serializers
        try:
            return self._type(annotation)
        except _Unwritable as unwritable:
            raise DtoRefusal(
                f"{where}: ferro dto sync cannot write the field's type "
                f"{_shown(annotation)} as source, since {unwritable.reason}; "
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
