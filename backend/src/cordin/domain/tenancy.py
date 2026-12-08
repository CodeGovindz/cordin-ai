"""Tenant identifiers."""

import re
from typing import Final

TENANT_ID_PATTERN: Final = r"^[a-z0-9][a-z0-9-]{2,39}$"
_TENANT_ID_RE: Final = re.compile(TENANT_ID_PATTERN)


def is_tenant_id(value: str) -> bool:
    return _TENANT_ID_RE.fullmatch(value) is not None
