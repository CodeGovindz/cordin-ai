"""Cognito pre sign-up trigger (Task 15b, ADR-0017): only invited emails get an account.

The owner's list is one SecureString parameter, one email a line, which
`backend/scripts/invite.py` edits. Which attribute holds the email depends on who is
signing up (spike F129):
- a password sign-up is judged by `email`, never by `custom:google_email`, which its
  caller could set to someone else's address;
- a Google sign-up carries only `custom:google_email`.
Anything unexpected is refused, including a list that cannot be read.

It runs only when an account is created: taking an email off the list does not shut
anyone out (F130).
"""

import logging
import os
from functools import lru_cache
from typing import Any

logger = logging.getLogger()

# The backend recognises these words in the callback (cordin/api/auth.py).
NOT_INVITED = "Sign-up is by invitation only."
EMAIL_ATTRIBUTE = {
    "PreSignUp_SignUp": "email",
    "PreSignUp_ExternalProvider": "custom:google_email",
}


@lru_cache(maxsize=1)
def _ssm() -> Any:
    import boto3  # in the Lambda runtime; the infrastructure tests run without it

    return boto3.client("ssm")


def _invited() -> set[str]:
    value = _ssm().get_parameter(Name=os.environ["ALLOWLIST_PARAMETER"], WithDecryption=True)[
        "Parameter"
    ]["Value"]
    return {line.strip().lower() for line in value.splitlines() if line.strip()}


def lambda_handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    source = event.get("triggerSource")
    if source == "PreSignUp_AdminCreateUser":  # only an administrator can do this
        return event
    attributes = (event.get("request") or {}).get("userAttributes") or {}
    attribute = EMAIL_ATTRIBUTE.get(str(source))
    email = str(attributes.get(attribute) or "").strip().lower() if attribute else ""
    try:
        invited = bool(email) and email in _invited()
    except Exception:
        logger.exception("the invite list cannot be read")
        invited = False
    if not invited:
        # Cognito shows this text to the person, and nothing else.
        raise Exception(NOT_INVITED)
    return event
