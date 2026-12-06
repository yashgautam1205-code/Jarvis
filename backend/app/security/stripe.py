"""Stripe test-mode enforcement and signed webhook verification."""

import hashlib
import hmac
import time


STRIPE_SIGNATURE_TOLERANCE_SECONDS = 300


def is_stripe_test_secret(secret: str | None) -> bool:
    return bool(secret and secret.startswith("sk_test_"))


def verify_stripe_webhook_signature(
    payload: bytes,
    signature_header: str | None,
    secret: str | None,
    now: int | None = None,
) -> bool:
    if not secret or not secret.startswith("whsec_") or not signature_header:
        return False

    timestamp: int | None = None
    signatures: list[str] = []
    for component in signature_header.split(","):
        key, separator, value = component.strip().partition("=")
        if not separator:
            continue
        if key == "t":
            try:
                timestamp = int(value)
            except ValueError:
                return False
        elif key == "v1":
            signatures.append(value)

    current_time = int(time.time()) if now is None else now
    if timestamp is None or abs(current_time - timestamp) > STRIPE_SIGNATURE_TOLERANCE_SECONDS:
        return False

    signed_payload = str(timestamp).encode("ascii") + b"." + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, candidate) for candidate in signatures)
