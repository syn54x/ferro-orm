"""`ferro dto`: the sub-app that writes a model's DTO classes as source.

```text
$ ferro dto sync
Wrote articles_dtos.py
$ ferro dto check
ok: every DTO file is what sync writes
```

`sync` imports the models every configured database names and writes
`<module>_dtos.py` beside each module whose models declare `__ferro_dtos__`,
and removes the generated file of a module that declares none any more.
`check` writes nothing and exits 3 when sync would change a file. Neither
takes flags of its own; `--config` picks the config file.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Annotated

from cyclopts import App, Parameter

from ..settings import FerroSettings, SettingsError
from . import Global, exit_codes, render_refusal

__all__ = ["dto"]

dto = App(
    help_format="plaintext",
    name="dto",
    help="Write, or check, the DTO classes models declare as source beside their modules.",
)


@dto.command
def sync(*, glob: Annotated[Global, Parameter(parse=False)]) -> int:
    """Write each models module's DTO classes to <module>_dtos.py beside it.

    Imports the models every configured database names. A module whose
    models declare __ferro_dtos__ gets one file, which imports the models
    module; a package models/__init__.py gets models_dtos.py beside the
    models directory. A file sync wrote for a module that declares no DTO
    any more is removed; a hand-written one is left alone. A hand-written
    file where sync would write is refused, naming the fix. A refused
    declaration writes no file.
    """
    from .._dto_source import leftover_files, planned_files
    from ..dto import DtoRefusal
    from .output import Output

    _refuse_database_flags(glob, "sync")
    settings = FerroSettings(config=glob.config)
    try:
        planned = planned_files(settings)
        leftover = leftover_files(settings)
    except DtoRefusal as refused:
        return render_refusal(refused, "sync")
    out = Output.for_streams(out=sys.stdout, err=sys.stderr)
    for path, text in sorted(planned.items()):
        path.write_text(text, encoding="utf-8", newline="\n")
        out.print(f"Wrote {_shown(path)}")
    for path in leftover:
        path.unlink()
        out.print(f"Removed {_shown(path)}, as its models module declares no DTO")
    return exit_codes.OK


@dto.command
def check(*, glob: Annotated[Global, Parameter(parse=False)]) -> int:
    """Check, writing nothing, that every DTO file is what sync would write.

    Exits 0 when it is, 3 naming each file sync would change otherwise: one
    missing, one whose models' DTOs changed since it was written, one edited
    by hand, or one left over for a module that declares no DTO. No
    generated file on disk is run. A refused declaration, or a hand-written
    file where sync would write, is printed as sync prints it (exit 1).
    """
    from .._dto_source import pending_files
    from ..dto import DtoRefusal
    from .output import Output

    _refuse_database_flags(glob, "check")
    try:
        pending = pending_files(FerroSettings(config=glob.config))
    except DtoRefusal as refused:
        return render_refusal(refused, "check")
    out = Output.for_streams(out=sys.stdout, err=sys.stderr)
    if not pending:
        out.print("ok: every DTO file is what sync writes")
        return exit_codes.OK
    out.problems(
        "DTO files out of date",
        [
            f"{_shown(path)} {why}; run `ferro dto sync`"
            for path, why in pending.items()
        ],
    )
    return exit_codes.PENDING


def _refuse_database_flags(glob: Global, verb: str) -> None:
    for flag, given in (("--database", glob.database), ("--url", glob.url)):
        if given is not None:
            raise SettingsError(
                f"{verb} reads the DTOs of every configured database and connects "
                f"to none; drop {flag}"
            )


def _shown(path: Path) -> str:
    """`path` relative to the working directory when it is under it."""
    try:
        return path.relative_to(Path.cwd()).as_posix()
    except ValueError:
        return os.fspath(path)
