"""`ferro dto`: the sub-app that writes a model's DTO classes as source.

```text
$ ferro dto sync
Wrote articles_dtos.py
```

`sync` imports the models every configured database names and writes
`<module>_dtos.py` beside each module whose models declare `__ferro_dtos__`.
It takes no flags of its own; `--config` picks the config file.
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
    help="Write the DTO classes models declare as source beside their modules.",
)


@dto.command
def sync(*, glob: Annotated[Global, Parameter(parse=False)]) -> int:
    """Write each models module's DTO classes to <module>_dtos.py beside it.

    Imports the models every configured database names. A module whose
    models declare __ferro_dtos__ gets one file, which imports the models
    module; a package models/__init__.py gets models_dtos.py beside the
    models directory. A refused declaration writes no file.
    """
    from .._dto_source import planned_files
    from ..dto import DtoRefusal
    from .output import Output

    for flag, given in (("--database", glob.database), ("--url", glob.url)):
        if given is not None:
            raise SettingsError(
                f"sync writes the DTOs of every configured database and connects "
                f"to none; drop {flag}"
            )
    try:
        planned = planned_files(FerroSettings(config=glob.config))
    except DtoRefusal as refused:
        return render_refusal(refused, "sync")
    out = Output.for_streams(out=sys.stdout, err=sys.stderr)
    for path, text in sorted(planned.items()):
        path.write_text(text, encoding="utf-8", newline="\n")
        out.print(f"Wrote {_shown(path)}")
    return exit_codes.OK


def _shown(path: Path) -> str:
    """`path` relative to the working directory when it is under it."""
    try:
        return path.relative_to(Path.cwd()).as_posix()
    except ValueError:
        return os.fspath(path)
