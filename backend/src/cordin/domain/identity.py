"""Who a signed-in caller is."""

import re
from dataclasses import dataclass
from typing import Final

_COGNITO_SUB_RE: Final = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def is_cognito_sub(value: str) -> bool:
    return _COGNITO_SUB_RE.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller of one request."""

    user_sub: str
    email: str | None
    tenant_id: str
