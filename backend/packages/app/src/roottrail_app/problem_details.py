"""RFC 9457 problem-details types shared by `roottrail_app.api` and `roottrail_app.security`.

Kept outside both so that the security dependencies can raise problems without importing the API
routers (no cycle between the sub-packages, import-linter R21-6). The FastAPI handlers that turn
these into `application/problem+json` responses live in `roottrail_app.api.problems`.
"""

from http import HTTPStatus
from typing import Final

from pydantic import BaseModel, ConfigDict

PROBLEM_MEDIA_TYPE: Final = "application/problem+json"
ABOUT_BLANK: Final = "about:blank"
PROBLEM_TYPE_PREFIX: Final = "urn:roottrail:problem:"


class Problem(BaseModel):
    """The contract's `Problem` schema."""

    model_config = ConfigDict(frozen=True)

    type: str = ABOUT_BLANK
    title: str
    status: int
    detail: str | None = None
    instance: str | None = None


class ProblemError(Exception):
    """Raise to answer a request with a problem response.

    `problem_type` is a short slug (e.g. `csrf-rejected`) turned into
    `urn:roottrail:problem:<slug>`; omit it for plain HTTP problems (`about:blank`, title = the HTTP
    reason phrase). `detail` is shown to the caller: never put request content or secrets in it.
    """

    def __init__(
        self,
        status: int,
        detail: str | None = None,
        *,
        problem_type: str | None = None,
        title: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail or HTTPStatus(status).phrase)
        self.status = status
        self.detail = detail
        self.problem_type = problem_type
        self.title = title or HTTPStatus(status).phrase
        self.headers = headers
