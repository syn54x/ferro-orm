"""PROTOTYPE (throwaway, Epic #1074): app-level glue for a `ModelInput` body.

Imports no web framework. `raised_by_model_input` is the one test both pieces
use to tell a model input's refusal from any other `ValidationError`.
"""

from __future__ import annotations

_INPUT_METHODS = frozenset({"create_instance", "update_instance"})


def raised_by_model_input(error: BaseException) -> bool:
    """Whether `error` was raised out of a model input's create/update method."""
    from ferro.model_input import ModelInput

    tb = error.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        if frame.f_code.co_name in _INPUT_METHODS and isinstance(
            frame.f_locals.get("self"), ModelInput
        ):
            return True
        tb = tb.tb_next
    return False
