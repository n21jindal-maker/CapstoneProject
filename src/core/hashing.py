"""
hashing.py — Keyed hashes for identifiers that must not be re-linkable.

A plain SHA-256 of a public Play Store review ID can be reproduced by anyone who
hashes the public listing, so these use HMAC-SHA256 keyed with HASH_SECRET
(architecture §5.3).
"""

from __future__ import annotations

import hashlib
import hmac

from src.core.config import settings


def keyed_hash(value: str, secret: str | None = None) -> str:
    key = (secret if secret is not None else settings.hash_secret).encode()
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()


def hashed_store_id(play_store_review_id: str) -> str:
    """Dedup key for a Play Store review; the raw ID is never stored."""
    return keyed_hash(play_store_review_id)


def input_hash(redacted_text: str) -> str:
    """Short keyed hash of an agent input, for AGENT_LOG.input_hash."""
    return keyed_hash(redacted_text)[:16]
