"""Team API keys: 256 random bits, shown once, stored only as a hash.

Plain SHA-256 is enough because the keys are random. Slow password hashes protect guessable
secrets, and would add their cost to every gateway request.
"""

import hashlib
import secrets
from dataclasses import dataclass, field

KEY_MARKER = "tmt_"
VISIBLE_LENGTH = len(KEY_MARKER) + 8
MAX_KEY_LENGTH = 128


@dataclass(frozen=True)
class NewKey:
    secret: str = field(repr=False)
    prefix: str
    key_hash: bytes = field(repr=False)


def generate_key() -> NewKey:
    secret = KEY_MARKER + secrets.token_urlsafe(32)
    return NewKey(secret=secret, prefix=secret[:VISIBLE_LENGTH], key_hash=hash_key(secret))


def hash_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode()).digest()


def looks_like_key(value: str) -> bool:
    """Cheap filter that keeps obvious junk away from the database."""
    return value.startswith(KEY_MARKER) and len(value) <= MAX_KEY_LENGTH
