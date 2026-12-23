"""Typed errors for the HubSpot CRM integration."""


class HubSpotError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        correlation_id: str | None = None,
        ambiguous: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.correlation_id = correlation_id
        self.ambiguous = ambiguous


class HubSpotConfigError(HubSpotError):
    """HUBSPOT_ACCESS_TOKEN is not configured."""


class HubSpotAuthError(HubSpotError):
    """401: invalid, expired, or revoked token."""


class HubSpotPermissionError(HubSpotError):
    """403: token lacks required scopes."""


class HubSpotNotFoundError(HubSpotError):
    """404: CRM object not found."""


class HubSpotValidationError(HubSpotError):
    """400/409/422: HubSpot rejected the request payload."""


class HubSpotRateLimitError(HubSpotError):
    """429: rate limit exceeded."""

    def __init__(self, message: str, *, retry_after: str | None = None, **kwargs) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class HubSpotTimeoutError(HubSpotError):
    """Upstream HubSpot request timed out."""


class HubSpotUnavailableError(HubSpotError):
    """5xx response or network error talking to HubSpot."""


class HubSpotWritesDisabledError(HubSpotError):
    """Write attempted while HUBSPOT_ALLOW_WRITES=false."""
