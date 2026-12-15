"""Workspace API keys for invoking published agents (Task 7b).

A key is `ck_<id>.<secret>`. The secret is 32 random bytes; only its SHA-256 is stored,
and it is compared in constant time. A fast hash is enough because the secret is random
(256 bits), not a password. The full key is shown once, when it is created.

Owner's choices (2026-12-15):
- a key may invoke only the agents listed when it was created;
- it expires after 90 days by default, at most after 365;
- it has its own monthly budget, like a person (ADR-0006), and its runs also count
  against the workspace and platform budgets;
- it belongs to the workspace, not to its creator: it keeps working if the creator
  leaves, until it is revoked or expires.
"""

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

KEY_ID_PATTERN: Final = r"^ck_[0-9a-f]{16}$"
_KEY_RE: Final = re.compile(r"^(ck_[0-9a-f]{16})\.([A-Za-z0-9_-]{43})$")
DEFAULT_LIFETIME: Final = timedelta(days=90)
MAX_LIFETIME_DAYS: Final = 365
MAX_AGENTS_PER_KEY: Final = 20
MAX_KEYS_PER_WORKSPACE: Final = 50
PRINCIPAL_PREFIX: Final = "apikey:"


def principal_of(key_id: str) -> str:
    """How a key appears as `started_by`, as an audit actor and as a usage meter."""
    return f"{PRINCIPAL_PREFIX}{key_id}"


def secret_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def new_key() -> tuple[str, str, str]:
    """A new key: (key ID, full key to show once, hash of its secret to store)."""
    key_id = f"ck_{secrets.token_hex(8)}"
    secret = secrets.token_urlsafe(32)  # 43 characters
    return key_id, f"{key_id}.{secret}", secret_hash(secret)


def parse_key(value: str) -> tuple[str, str] | None:
    """(key ID, secret) for a well-formed key, else None."""
    match = _KEY_RE.fullmatch(value)
    return (match.group(1), match.group(2)) if match else None


def secret_matches(secret: str, stored_hash: str) -> bool:
    return hmac.compare_digest(secret_hash(secret), stored_hash)


@dataclass(frozen=True, slots=True)
class ApiKey:
    id: str
    tenant_id: str
    name: str
    agent_ids: frozenset[str]
    created_by: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    revoked_by: str | None = None

    @property
    def principal(self) -> str:
        return principal_of(self.id)

    def usable_at(self, now: datetime) -> bool:
        return self.revoked_at is None and now < self.expires_at
