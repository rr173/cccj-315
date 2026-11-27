"""Typed API error used by the service layer."""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """An error that should be rendered as a structured JSON response."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return {"error": payload}


def not_found(entity: str, entity_id: Any) -> ApiError:
    return ApiError(
        404,
        "not_found",
        f"{entity} {entity_id!r} does not exist",
        {"entity": entity, "id": entity_id},
    )


def conflict(code: str, message: str, **details: Any) -> ApiError:
    return ApiError(409, code, message, details or None)
