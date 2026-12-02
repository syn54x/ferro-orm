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
from the model at import, through `ferro.dto.column` and `ferro.dto.config`.
Its text depends only on the declarations, so a second sync writes the same
bytes.
"""

from __future__ import annotations

import builtins
import enum
import sys
import types
import typing
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .dto import Dto, resolve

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

_KINDS_WRITTEN = ("write",)
"""The DTO kinds this generator writes a class for."""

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
        TypeError: A declaration is refused, or two DTOs of one module would
            share a class name; the message names the fix.
    """
    if not settings.databases:
        settings.database()  # raises the refusal that says where it searched
    models: list[Any] = []
    for database in settings.databases.values():
        models.extend(m for m in database.import_models() if m not in models)
    by_module: dict[str, list[Dto]] = {}
    for model in models:
        declared = resolve(model)
        if declared:
            by_module.setdefault(model.__module__, []).extend(declared.values())
    return {
        _dtos_path(module): render_module(module, dtos)
        for module, dtos in by_module.items()
    }


def render_module(module_name: str, dtos: list[Dto]) -> str:
    """Return the text of the generated module for one models module's DTOs.

    Args:
        module_name: The models module's dotted name, such as `articles`.
        dtos: The module's resolved DTOs, in the order to write them.

    Returns:
        The text of `<module_name>_dtos.py`.

    Raises:
        TypeError: Two DTOs share a class name, a DTO is named as a model,
            a DTO is of a kind not written yet, or a field's type cannot be
            written as source; the message names the fix.
    """
    _refuse_clashing_names(module_name, dtos)
    imports = _Imports(reserved={dto.name for dto in dtos})
    imports.need("pydantic", "BaseModel")
    imports.need("ferro.dto", "column")
    imports.need("ferro.dto", "config")
    classes = [_render_class(dto, imports) for dto in dtos]
    return "\n\n".join(
        [_HEADER.format(module=module_name) + "\n" + imports.render(), *classes]
    )


def _render_class(dto: Dto, imports: _Imports) -> str:
    if dto.kind not in _KINDS_WRITTEN:
        raise TypeError(
            f"{dto.model.__name__}.__ferro_dtos__[{dto.name!r}] is a {dto.kind} "
            f"DTO, and ferro dto sync does not write {dto.kind} DTOs yet; remove "
            f"it from __ferro_dtos__ to write the module's write DTOs"
        )
    model = imports.name(dto.model)
    lines = [
        f"class {dto.name}(BaseModel):",
        f'    model_config = config({model}, extra="forbid")',
        f'    __ferro_dto__ = ({model}, "{dto.name}")',
        "",
    ]
    for column in dto.columns:
        where = f"{dto.model.__name__}.{column.name}"
        annotation = imports.type(column.annotation, where)
        reference = f'column({model}, "{column.name}")'
        if column.field.is_required():
            imports.need("typing", "Annotated")
            lines.append(f"    {column.name}: Annotated[{annotation}, {reference}]")
        else:
            lines.append(f"    {column.name}: {annotation} = {reference}")
    return "\n".join(lines) + "\n"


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
            raise TypeError(
                f"{declares} declares the DTO {dto.name!r}, the name of the model "
                f"{module_name}.{dto.name}, and both are imported into "
                f"{module_name}{DTOS_SUFFIX}; rename the DTO, as "
                f"'{dto.model.__name__}{dto.kind.capitalize()}'"
            )
        earlier = first.setdefault(dto.name, dto)
        if earlier is not dto:
            raise TypeError(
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
    """The names a generated module imports, each bound once, in a stable order."""

    def __init__(self, reserved: set[str]) -> None:
        self._reserved = reserved | {
            "Annotated",
            "Any",
            "BaseModel",
            "Literal",
            "column",
            "config",
        }
        self._bound: dict[str, object] = {}
        self._from: dict[str, set[str]] = {}
        self._whole: set[str] = set()

    def need(self, module: str, name: str) -> None:
        """Import `name` from `module`, a name the generated source spells bare."""
        self._from.setdefault(module, set()).add(name)
        self._bound[name] = getattr(sys.modules.get(module), name, name)

    def name(self, target: Any) -> str:
        """The source that names `target`, a class or a type alias, importing it."""
        module = target.__module__
        qualname = getattr(target, "__qualname__", target.__name__)
        if module == "builtins":
            return qualname
        head = qualname.split(".")[0]
        owner = getattr(sys.modules.get(module), head, None)
        if owner is None or "<locals>" in qualname:
            raise _Unwritable(
                f"{qualname} is not defined at the top level of {module}",
                f"define {qualname.split('.<locals>.')[-1]} at module level",
            )
        module = _public_module(module, head, owner)
        if (
            head not in self._reserved
            and not hasattr(builtins, head)
            and self._bound.setdefault(head, owner) is owner
        ):
            self._from.setdefault(module, set()).add(head)
            return qualname
        self._whole.add(module)
        return f"{module}.{qualname}"

    def type(self, annotation: Any, where: str) -> str:
        """The source of a field's type, or a refusal that names the field and the fix."""
        try:
            return self._type(annotation)
        except _Unwritable as unwritable:
            raise TypeError(
                f"{where}: ferro dto sync cannot write the field's type "
                f"{_shown(annotation)} as source, since {unwritable.reason}; "
                f"{unwritable.fix}"
            ) from None

    def _type(self, annotation: Any) -> str:
        if annotation is None or annotation is type(None):
            return "None"
        if annotation is Ellipsis:
            return "..."
        if annotation is Any:
            self.need("typing", "Any")
            return "Any"
        if isinstance(annotation, list):
            return "[" + ", ".join(self._type(arg) for arg in annotation) + "]"
        if isinstance(annotation, typing.TypeAliasType):
            return self.name(annotation)
        origin = typing.get_origin(annotation)
        args = typing.get_args(annotation)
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
            self.need("typing", "Literal")
            return "Literal[" + ", ".join(self._literal(arg) for arg in args) + "]"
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
        """The import lines, sorted by module, one block."""
        lines = [
            f"from {module} import {', '.join(sorted(names))}"
            for module, names in self._from.items()
        ]
        lines += [f"import {module}" for module in self._whole]
        tops = {module.split(".")[0] for module in self._whole}
        clashing = sorted(tops & set(self._bound))
        if clashing:
            raise TypeError(
                f"the generated module would bind {clashing[0]!r} both to the "
                f"package {clashing[0]} and to a class of that name; rename the "
                "class"
            )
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
