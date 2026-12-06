"""Retry and lease bounds for Stripe payment reconciliation."""

RETRY_DELAYS_SECONDS = (15, 60, 300, 900, 1800, 3600)
LEASE_SECONDS = 60
RECOVERABLE_PAYMENT_STATES = (
    "checkout_request_pending",
    "outcome_unknown",
    "checkout_created",
    "checkout_open",
)


def retry_delay_seconds(attempt: int) -> int:
    """Return bounded exponential retry delays, capped at one hour."""
    index = max(0, attempt - 1)
    return RETRY_DELAYS_SECONDS[min(index, len(RETRY_DELAYS_SECONDS) - 1)]
