"""Domain errors, mapped to HTTP status by the API layer."""

from __future__ import annotations


class KaloError(Exception):
    """Base for all domain errors."""

    status_code = 400
    code = "kalo_error"

    def __init__(self, message: str, **details: object) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"error": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class NotFound(KaloError):
    status_code = 404
    code = "not_found"


class ValidationFailed(KaloError):
    status_code = 422
    code = "validation_failed"


class PermissionDenied(KaloError):
    status_code = 403
    code = "permission_denied"


class Unauthenticated(KaloError):
    status_code = 401
    code = "unauthenticated"


class ConsentDenied(KaloError):
    """Raised by the consent gate. The send path must never swallow this."""

    status_code = 403
    code = "consent_denied"


class SuppressedRecipient(KaloError):
    status_code = 403
    code = "suppressed"


class FrequencyCapExceeded(KaloError):
    status_code = 429
    code = "frequency_cap_exceeded"


class ApprovalRequired(KaloError):
    status_code = 409
    code = "approval_required"


class ProviderError(KaloError):
    """A channel provider failed. Retryable unless `permanent` is set."""

    status_code = 502
    code = "provider_error"

    def __init__(self, message: str, *, permanent: bool = False, **details: object):
        super().__init__(message, **details)
        self.permanent = permanent


class CreditLimitExceeded(KaloError):
    status_code = 402
    code = "credit_limit_exceeded"
