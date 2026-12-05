"""Domain errors for the reproducible remote-sensing challenge backend."""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """An HTTP-facing business error."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }


class DuplicateJsonKey(ValueError):
    """Raised when a JSON object contains a repeated key."""

    def __init__(self, key: str) -> None:
        super().__init__(f"Duplicate JSON key: {key}")
        self.key = key
