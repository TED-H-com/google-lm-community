"""Project operation failures into the same public problem for HTTP and MCP."""

import oracledb

from glm.api.errors import APIError
from glm.db.registry import MissingNotebookConfiguration
from glm.db.sql import SESSION_LIMIT_MESSAGE, error_code, public_database_error, session_limit
from glm.dto import Problem
from glm.llm.base import ModelError
from glm.llm.errors import public_model_error
from glm.store.chat import ThreadBusyError


def public_problem(exc: Exception) -> Problem:
    if isinstance(exc, APIError):
        return exc.problem
    if isinstance(exc, ModelError):
        code, detail = public_model_error(exc)
        return APIError(503, code, detail).problem
    if isinstance(exc, ThreadBusyError):
        return APIError(409, "thread_busy", "The thread is busy / 對話執行緒忙碌中").problem
    if isinstance(exc, MissingNotebookConfiguration):
        return Problem(
            title="Notebook unavailable / 筆記本無法使用",
            status=503,
            detail="Notebook configuration is unavailable / 筆記本設定無法使用",
            code="notebook_configuration_unavailable",
        )
    if isinstance(exc, oracledb.Error):
        capacity = session_limit(exc)
        refused = not capacity and error_code(exc) in {1, 2290, 2291, 2292, 20091}
        detail = public_database_error(exc, refused=refused)
        if capacity:
            detail = f"{SESSION_LIMIT_MESSAGE}; {detail}"
        return Problem(
            title="Database error",
            status=409 if refused else 503,
            detail=detail,
            code="database_error",
        )
    if isinstance(exc, KeyError):
        return Problem(
            title="Not found",
            status=404,
            detail="Resource not found / 找不到資源",
            code="not_found",
        )
    if isinstance(exc, ValueError):
        return Problem(
            title="Invalid value",
            status=422,
            detail="The request contains an invalid value",
            code="invalid_value",
        )
    return Problem(
        title="Internal error",
        status=500,
        detail="An internal error occurred",
        code="internal_error",
    )
