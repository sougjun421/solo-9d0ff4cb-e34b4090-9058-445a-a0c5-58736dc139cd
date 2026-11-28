"""Domain errors rendered as a stable JSON error envelope."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """An error with an explicit HTTP status and machine-readable code."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        context: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = context
        self.headers = headers

    def payload(self) -> dict[str, Any]:
        detail: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.context is not None:
            detail["context"] = self.context
        return {"detail": detail}
