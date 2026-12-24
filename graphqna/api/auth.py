"""The key that protects the API."""

import secrets
from typing import Optional


def require_configured_key(configured: Optional[str]) -> None:
    """Refuse to start without a key, which would open the API to everyone."""
    if not (configured or "").strip():
        raise RuntimeError(
            "GRAPHQNA_API_KEY is not set. The API does not start without it. "
            "Run ./secure_deploy.sh --new-key and put the key in your .env file."
        )


def is_valid_key(given: str, configured: Optional[str]) -> bool:
    """Compare without upper and lower case. Without a configured key nobody gets in."""
    expected = (configured or "").strip().lower()
    return bool(expected) and secrets.compare_digest(
        given.strip().lower().encode(), expected.encode()
    )
