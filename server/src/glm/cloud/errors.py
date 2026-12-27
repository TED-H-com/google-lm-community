"""Actionable cloud errors, redacted before truncation or display."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from glm.cloud.models import CloudError, PaidStartRefused

if TYPE_CHECKING:
    from glm.cloud.files import PrivateFiles

_passwords: ContextVar[Callable[[], Sequence[str]]] = ContextVar(
    "cloud_passwords", default=lambda: ()
)


def detail(exc: Exception, passwords: Sequence[str] | None = None) -> str:
    # Inspect the SDK exception's fields, never its repr/str (which includes request data).
    service_error = any(
        cls.__name__ == "ServiceError" and cls.__module__.startswith("oci.")
        for cls in type(exc).__mro__
    )
    if service_error:
        request_id = getattr(exc, "request_id", None) or getattr(exc, "opc_request_id", None)
        text = (
            f"HTTP {getattr(exc, 'status', None)} {getattr(exc, 'code', '')}; "
            f"opc-request-id={request_id or 'unknown'}: {getattr(exc, 'message', '')}"
        )
    elif isinstance(exc, CloudError):
        text = str(exc)
    else:
        text = f"{type(exc).__name__}: {str(exc)}"
    for password in sorted(
        passwords if passwords is not None else _passwords.get()(), key=len, reverse=True
    ):
        if password:
            text = text.replace(password, "***")
    # Redact the complete string before selecting a line or truncating a password in half.
    lines = text.splitlines()
    text = " ".join(lines) if service_error else (lines[0] if lines else type(exc).__name__)
    return text[:300]


@contextmanager
def secret_scope(files: "PrivateFiles") -> Iterator[None]:
    token = _passwords.set(files.known_passwords)
    try:
        yield
    finally:
        _passwords.reset(token)


@contextmanager
def operation_errors(files: "PrivateFiles") -> Iterator[None]:
    # Snapshot secrets as well: delete can fail after it has removed some credential files.
    saved = files.known_passwords()
    with secret_scope(files):
        try:
            yield
        except TimeoutError as exc:
            raise TimeoutError(detail(exc, [*saved, *files.known_passwords()])) from None
        except Exception as exc:
            error = PaidStartRefused if isinstance(exc, PaidStartRefused) else CloudError
            raise error(detail(exc, [*saved, *files.known_passwords()])) from None
