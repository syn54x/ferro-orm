# pyright: strict
"""Type-checked (never executed): a bare `Model` annotation needs no type argument.

test_static_contracts.py runs pyright over this file and asserts it reports
no `reportMissingTypeArgument` and no `reportArgumentType`: the key type
`Model[K]` takes has a default, so code that annotates `Model` or
`type[Model]` keeps passing strict mode, and takes a model that states its
key type.
"""

from ferro import Model


class Article(Model[str]):
    slug: str | None = None


def describe(instance: Model) -> str:
    return type(instance).__name__


def names(models: list[type[Model]]) -> list[str]:
    return [model.__name__ for model in models]


describe(Article())
names([Article])
