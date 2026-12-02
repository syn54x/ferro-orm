"""The ``ferro`` command.

```text
$ pip install "ferro-orm[cli]"
$ ferro migrate init
```

The `ferro` console script ships with the core wheel and calls `main`.
The command line itself is a cyclopts app that needs the `cli` extra;
without it `main` prints the install line and exits 2. Importing this module
never imports cyclopts: `app` is built on first access, so `import ferro`
costs nothing for the CLI.

Every verb lives on a sub-app, `migrate` (`ferro.cli.migrate`) or `dto`
(`ferro.cli.dto`), and receives the three global options as one `Global`, given before or after
the verb (`ferro --database app migrate up` or
`ferro migrate up --database app`). A [`FerroError`][ferro.FerroError]
raised by a verb is a refusal: `render_refusal` prints its message, which
names the fix, and the command exits `exit_codes.REFUSED`. A bad flag or a
missing `cli` extra exits `exit_codes.USAGE`.
"""

import logging
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from ..dto import DtoRefusal
from ..exceptions import FerroError
from . import exit_codes

if TYPE_CHECKING:
    from cyclopts import App

__all__ = ["Global", "app", "exit_codes", "main", "render_refusal"]

INSTALL_HINT = 'ferro\'s CLI needs the cli extra: pip install "ferro-orm[cli]"'


@dataclass(frozen=True)
class Global:
    """The global options every verb receives.

    These three flags, with the `FERRO_CONFIG` and `url_env` environment
    variables, are the whole surface outside the verbs' own flags.
    """

    config: Path | None = None
    """`--config`: the config file to read, in place of the lookup."""
    database: str | None = None
    """`--database`: which configured database the verb acts on."""
    url: str | None = None
    """`--url`: the database URL, in place of the `url_env` variable."""


def render_refusal(err: FerroError | DtoRefusal, verb: str | None = None) -> int:
    """Print a refusal's message to stderr and return the refused exit code.

    The message is printed as it is; on a terminal it sits under a red
    heading naming what refused (`new refused`, or `ferro refused` when no
    verb was running). Every verb prints its refusals through here.

    Args:
        err: The refusal to print; its message names the fix. A
            `DtoRefusal` is a refused DTO declaration, as `ferro dto sync`
            reads them.
        verb: The verb that refused, or `None` when no verb was running.

    Returns:
        `exit_codes.REFUSED` (1).
    """
    from .output import Output

    Output.for_streams(out=sys.stdout, err=sys.stderr).refusal(
        f"{verb or 'ferro'} refused", str(err)
    )
    return exit_codes.REFUSED


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `ferro` command line and return its exit code.

    Args:
        argv: The arguments after the program name. Defaults to
            `sys.argv[1:]`.

    Returns:
        The exit code, which the console script passes to `sys.exit`: 0 on
            success, 1 for a refusal, 2 for a bad flag or a missing `cli`
            extra, and the verb's own code otherwise.
    """
    try:
        import cyclopts
    except ImportError:
        print(INSTALL_HINT, file=sys.stderr)
        return exit_codes.USAGE

    tokens = list(sys.argv[1:] if argv is None else argv)
    try:
        with _ferro_log_to_stderr():
            result = _app()(tokens)
    except cyclopts.CycloptsError:
        # cyclopts has already printed the error, naming the bad token.
        return exit_codes.USAGE
    return exit_codes.OK if result is None else int(result)


@contextmanager
def _ferro_log_to_stderr() -> Iterator[None]:
    """Print the ``ferro`` logger's ``INFO`` lines to stderr while a verb runs.

    The library installs only a ``NullHandler``; the command is an
    application, so it shows what a data step's ``ctx.log.info(...)`` says.
    The handler and level are put back afterwards, so calling :func:`main`
    in-process leaves the caller's logging as it found it.
    """
    logger = logging.getLogger("ferro")
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("%(name)s: %(levelname)s: %(message)s"))
    level = logger.level
    logger.addHandler(handler)
    if logger.getEffectiveLevel() > logging.INFO:
        logger.setLevel(logging.INFO)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


_built: "App | None" = None


def _app() -> "App":
    """The ``ferro`` app, built once, on first use."""
    global _built
    if _built is None:
        _built = _build()
    return _built


def _build() -> "App":
    # cyclopts resolves a command's annotations against its module's globals,
    # where ``Parameter`` (imported here, lazily) is not. This module
    # therefore does not use ``from __future__ import annotations``: the
    # launcher's annotations are evaluated when it is defined, in this scope.
    from importlib.metadata import PackageNotFoundError, version

    from cyclopts import App, Parameter

    from .dto import dto
    from .migrate import migrate

    try:
        ferro_version = version("ferro-orm")
    except PackageNotFoundError:
        ferro_version = "unknown"

    root = App(
        help_format="plaintext",
        name="ferro",
        help=(
            "Ferro's command line: schema migrations and DTO classes for Ferro models."
        ),
        version=ferro_version,
        result_action="return_value",
        exit_on_error=False,
    )
    root.command(migrate)
    root.command(dto)

    @root.meta.default
    def ferro(
        *tokens: Annotated[str, Parameter(show=False, allow_leading_hyphen=True)],
        config: Annotated[
            Path | None,
            Parameter(help="The config file to read, in place of the lookup."),
        ] = None,
        database: Annotated[
            str | None,
            Parameter(help="Which configured database the command acts on."),
        ] = None,
        url: Annotated[
            str | None,
            Parameter(help="The database URL, in place of the url_env variable."),
        ] = None,
    ) -> Any:
        command, bound, ignored = root.parse_args(tokens)
        for name, annotation in ignored.items():
            if annotation is Global:
                bound.arguments[name] = Global(
                    config=config, database=database, url=url
                )
        try:
            return command(*bound.args, **bound.kwargs)
        except FerroError as err:
            return render_refusal(err, getattr(command, "__name__", None))

    meta = root.meta
    meta.result_action = "return_value"
    meta.exit_on_error = False
    return meta


def __getattr__(name: str) -> Any:
    if name == "app":
        return _app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
