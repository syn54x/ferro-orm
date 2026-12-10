"""Serve a model over HTTP, and let a hand-written route take a model input as its body.

A [`Resource`][ferro.rest.Resource] describes how one model is served, with no
web framework in it. Each framework has its own module behind its extra:
`ferro.rest.fastapi` behind `ferro-orm[fastapi]` and `ferro.rest.litestar`
behind `ferro-orm[litestar]`. This package imports no web framework.
"""

from ferro.rest._page import Page
from ferro.rest._problems import Problem, problem_for
from ferro.rest.resource import Resource

__all__ = ["Page", "Problem", "Resource", "problem_for"]
