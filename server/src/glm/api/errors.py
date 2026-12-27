"""RFC 9457 problem responses shared by dependencies and exception handlers."""

import logging
from typing import Any

from fastapi.responses import JSONResponse

from glm.db.sql import DATABASE_UNAVAILABLE_MESSAGE, SESSION_LIMIT_MESSAGE
from glm.dto import Problem


class APIError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        title: str | None = None,
        *,
        problem_type: str = "about:blank",
    ) -> None:
        # Only NotebookUnavailable builds a public reachability notice. A bare
        # connection failure may carry the driver's connection string instead.
        if type(self) is APIError and code == "notebook_unreachable":
            logging.getLogger(__name__).warning("Notebook connection failed: %s", detail)
            detail = DATABASE_UNAVAILABLE_MESSAGE
        self.problem = Problem(
            type=problem_type,
            status=status,
            code=code,
            detail=detail,
            title=title or code.replace("_", " ").capitalize(),
        )
        self._headers: dict[str, str] = {}

    @property
    def headers(self) -> dict[str, str]:
        return self._headers


class DatabaseSessionLimit(APIError):
    session_limit = True

    def __init__(self) -> None:
        super().__init__(
            503,
            "database_unreachable",
            SESSION_LIMIT_MESSAGE,
        )
        self._headers["Retry-After"] = "30"


def response(problem: Problem) -> JSONResponse:
    return JSONResponse(
        problem.model_dump(mode="json"),
        status_code=problem.status,
        media_type="application/problem+json",
        headers={"WWW-Authenticate": "Bearer"} if problem.status == 401 else None,
    )


ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    code: {
        "description": "Problem details",
        "content": {"application/problem+json": {"schema": Problem.model_json_schema()}},
    }
    for code in (401, 403, 404, 409, 410, 422, 429, 500, 503)
}
