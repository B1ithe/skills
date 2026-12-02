"""Structured exception hierarchy for pve-skill."""

from __future__ import annotations

from typing import Any


class PveSkillError(Exception):
    """Base error with machine-readable JSON fields."""

    error_type: str = "error"
    exit_code: int = 1

    def __init__(
        self,
        message: str,
        *,
        error_type: str | None = None,
        detail: Any = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if error_type is not None:
            self.error_type = error_type
        self.detail = detail
        self.extra = extra or {}

    def to_payload(self, operation: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "success": False,
            "error_type": self.error_type,
            "error": self.message,
        }
        if operation:
            payload["operation"] = operation
        if self.detail is not None:
            payload["detail"] = self.detail
        if self.extra:
            payload.update(self.extra)
        return payload


class ConfigError(PveSkillError):
    error_type = "config_error"
    exit_code = 2


class ValidationError(PveSkillError):
    error_type = "validation_error"
    exit_code = 2


class ConfirmationRequiredError(PveSkillError):
    error_type = "confirmation_required"
    exit_code = 3

    def __init__(self, operation: str, hint: str | None = None) -> None:
        msg = (
            f"Destructive or mutating operation '{operation}' requires explicit --yes confirmation."
        )
        if hint:
            msg = f"{msg} {hint}"
        super().__init__(
            msg,
            extra={"requires_confirmation": True},
        )


class TargetNotFoundError(PveSkillError):
    error_type = "not_found"
    exit_code = 4


class AmbiguousTargetError(PveSkillError):
    error_type = "ambiguous_target"
    exit_code = 4


class InvalidTargetTypeError(PveSkillError):
    error_type = "invalid_target_type"
    exit_code = 2


class PveApiError(PveSkillError):
    error_type = "api_error"
    exit_code = 1

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        detail: Any = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        merged_extra = dict(extra or {})
        if status_code is not None:
            merged_extra["status_code"] = status_code
        super().__init__(message, detail=detail, extra=merged_extra)


class TaskFailedError(PveSkillError):
    error_type = "task_failed"
    exit_code = 1


class TaskTimeoutError(PveSkillError):
    error_type = "task_timeout"
    exit_code = 124
