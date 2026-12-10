"""The one exception a route answers as an RFC 9457 problem body, and Ferro's errors as problems."""

from typing import Any, NotRequired, TypedDict

from ferro.exceptions import ModelDoesNotExist

NOT_FOUND = "https://ferro-orm.x54.sh/reference/problems/not-found/"
"""The type of the problem a missing row answers."""

PROBLEM_JSON = "application/problem+json"
"""The media type of every problem body."""


class ProblemBody(TypedDict):
    """The JSON a problem answers, which each router documents its problem responses with."""

    type: str
    title: str
    status: int
    detail: str
    field: NotRequired[str]


class Problem(Exception):
    """An error a route answers as an RFC 9457 problem body.

    Raise it from a route, or from code a route calls, and an app with
    [`install`][ferro.rest.fastapi.install] or
    [`FerroPlugin`][ferro.rest.litestar.FerroPlugin] answers it with its
    `status` and its [`body`][ferro.rest.Problem.body] as
    `application/problem+json`. Each problem type has its own page in the
    docs, which its `type` URL points at.

    Examples:
        ```python {test=run prelude=reference}
        from ferro.rest import Problem

        problem = Problem(
            "https://ferro-orm.x54.sh/reference/problems/not-found/",
            "Not found",
            404,
            "No Author has the id 99.",
        )
        assert problem.body()["status"] == 404
        ```
    """

    type: str
    """The URL of the problem type's page."""
    title: str
    """The problem type's title, the same on every answer of that type."""
    status: int
    """The HTTP status the problem answers with."""
    detail: str
    """What went wrong with this request, as a sentence."""
    field: str | None
    """The field the problem is about, or `None`."""

    def __init__(
        self, type: str, title: str, status: int, detail: str, field: str | None = None
    ) -> None:
        """Describe one problem.

        Args:
            type: The URL of the problem type's page.
            title: The problem type's title.
            status: The HTTP status to answer with.
            detail: What went wrong with this request, as a sentence.
            field: The field the problem is about. Defaults to `None`, left
                out of the body.
        """
        super().__init__(detail)
        self.type = type
        self.title = title
        self.status = status
        self.detail = detail
        self.field = field

    def body(self) -> dict[str, Any]:
        """Return the problem body a route answers.

        Returns:
            `type`, `title`, `status` and `detail`, and `field` when it is set.
        """
        body: dict[str, Any] = {
            "type": self.type,
            "title": self.title,
            "status": self.status,
            "detail": self.detail,
        }
        if self.field is not None:
            body["field"] = self.field
        return body


def problem_for(error: Exception) -> Problem | None:
    """Return the problem a Ferro error answers as, or `None`.

    A missing row ([`ModelDoesNotExist`][ferro.ModelDoesNotExist]) is the
    not-found problem, status 404.

    Args:
        error: The error a route raised.

    Returns:
        The problem to answer with, or `None` for an error that is not one.

    Examples:
        ```python {test=run prelude=reference}
        from ferro import ModelDoesNotExist
        from ferro.rest import problem_for

        problem = problem_for(ModelDoesNotExist(Author, 99))
        assert problem.body()["detail"] == "No Author has the id 99."
        assert problem_for(ValueError("not Ferro's")) is None
        ```
    """
    if isinstance(error, ModelDoesNotExist):
        return not_found(error)
    return None


def not_found(error: ModelDoesNotExist) -> Problem:
    """The not-found problem of a missing row, naming its model and key."""
    key = getattr(error.model, "__ferro_pk__", None) or "primary key"
    return Problem(
        NOT_FOUND,
        "Not found",
        404,
        f"No {error.model.__name__} has the {key} {error.pk}.",
    )
