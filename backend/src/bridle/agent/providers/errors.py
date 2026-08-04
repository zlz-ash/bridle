"""Safe domain errors raised by upstream model providers."""
from __future__ import annotations


class UpstreamProviderError(Exception):
    """Value-redacted provider failure with stable machine-readable fields."""

    def __init__(
        self,
        *,
        provider: str,
        code: str,
        upstream_status: int | None,
        upstream_code: str,
        retryable: bool,
        attempts: int,
        request_id: str,
        interruption_state: str,
    ) -> None:
        self.provider = provider
        self.code = code
        self.error_code = code
        self.upstream_code = upstream_code
        self.upstream_status = upstream_status
        self.status_code = upstream_status
        self.retryable = retryable
        self.attempts = attempts
        self.request_id = request_id
        self.interruption_state = interruption_state
        super().__init__(code)
