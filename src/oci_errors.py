"""Classification of OCI API and network exceptions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

FATAL_ERROR_CODES = {
    "LimitExceeded",
    "QuotaExceeded",
    "NotAuthenticated",
    "NotAuthorizedOrNotFound",
    "InvalidParameter",
}

FATAL_HTTP_STATUSES = {400, 401, 403, 404, 409}
TRANSIENT_HTTP_STATUSES = {502, 503, 504}


class ErrorAction(Enum):
    RETRY_CAPACITY = "retry_capacity"
    BACKOFF_RATE_LIMIT = "backoff_rate_limit"
    RETRY_TRANSIENT = "retry_transient"
    STOP_FATAL = "stop_fatal"


@dataclass
class ClassifiedError:
    action: ErrorAction
    status: int | None
    code: str
    message: str
    reason: str


def classify_error(exc: Exception) -> ClassifiedError:
    """Classify an OCI or network exception using duck-typed attributes."""
    status = getattr(exc, "status", None)
    code = str(getattr(exc, "code", "") or "")
    raw_msg = getattr(exc, "message", None)
    message = str(raw_msg if raw_msg is not None else exc)
    lower_msg = message.lower()
    lower_code = code.lower()
    cls_name = type(exc).__name__

    # 1. Rate limiting (429 / TooManyRequests)
    if status == 429 or lower_code == "toomanyrequests":
        return ClassifiedError(
            action=ErrorAction.BACKOFF_RATE_LIMIT,
            status=status,
            code=code or "TooManyRequests",
            message=message,
            reason="rate_limited",
        )

    # 2. Out of host capacity (expected during free-tier launches)
    if status == 500 and (
        "out of host capacity" in lower_msg or "out of capacity" in lower_msg
    ):
        return ClassifiedError(
            action=ErrorAction.RETRY_CAPACITY,
            status=status,
            code=code or "InternalError",
            message=message,
            reason="out_of_host_capacity",
        )

    # 3. Fatal / permanent configuration, auth, quota or conflict errors
    if status in FATAL_HTTP_STATUSES or code in FATAL_ERROR_CODES:
        return ClassifiedError(
            action=ErrorAction.STOP_FATAL,
            status=status,
            code=code or f"HTTP_{status}",
            message=message,
            reason="fatal_client_or_quota_error",
        )

    # 4. Transient gateway or network errors
    if (
        status in TRANSIENT_HTTP_STATUSES
        or isinstance(exc, (TimeoutError, ConnectionError, OSError))
        or any(tok in cls_name for tok in ("RequestException", "Timeout", "Connection"))
    ):
        return ClassifiedError(
            action=ErrorAction.RETRY_TRANSIENT,
            status=status,
            code=code or cls_name,
            message=message,
            reason="transient_network_or_gateway",
        )

    # 5. Any other 500 / unknown error (caller stops after consecutive threshold)
    return ClassifiedError(
        action=ErrorAction.RETRY_TRANSIENT,
        status=status,
        code=code or cls_name,
        message=message,
        reason="unknown_server_error",
    )
