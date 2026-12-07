"""PROTOTYPE (Epic #1074): constructions the editor must flag on a declared write DTO.

Checked by tests/test_model_input_class.py with `ty check`; never run.
"""

from ferro import Field, Model
from ferro.model_input import ModelInput


class TcArticle(Model):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    body: str = ""


class TcArticleCreate(ModelInput[TcArticle]):
    title: str
    body: str


TcArticleCreate(title=5, body="b")  # line 21: invalid-argument-type
TcArticleCreate(titel="x", body="b")  # line 22: unknown-argument, missing title
TcArticleCreate(title="x")  # line 23: missing body (every declared key is required to ty)
