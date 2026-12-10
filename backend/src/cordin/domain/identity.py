"""Who a signed-in caller is."""

import re
from dataclasses import dataclass
from typing import Final

_COGNITO_SUB_RE: Final = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def is_cognito_sub(value: str) -> bool:
    return _COGNITO_SUB_RE.fullmatch(value) is not None


def personal_tenant_id(user_sub: str) -> str:
    """Placeholder until Task 5d adds workspaces and memberships: every user works in a
    tenant of their own, derived from their Cognito sub (ownership keys on the sub,
    ADR-0003 decision 9). `u-` + a 36-character UUID fits the tenant ID pattern."""
    if not is_cognito_sub(user_sub):
        raise ValueError("not a Cognito sub")
    return f"u-{user_sub}"


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller of one request."""

    user_sub: str
    email: str | None
    tenant_id: str
