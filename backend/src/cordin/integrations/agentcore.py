"""AgentCore data-plane clients that authenticate with a bearer JWT (ADR-0003).

Harnesses use JWT inbound auth, so requests are not SigV4-signed: the token goes in the
`Authorization` header. A client is built per run, with that run's token baked in, so
two runs can never send each other's token. Building a client from a shared session
reuses the parsed service model and costs well under a millisecond after the first.

Retries are off: a retried `InvokeHarness` would start the agent a second time.
"""

from collections.abc import Callable
from typing import Any, Final

import boto3
from botocore import UNSIGNED
from botocore.config import Config

SERVICE: Final = "bedrock-agentcore"

BearerClientFactory = Callable[[str], Any]


def bearer_client_factory(region: str, *, read_timeout: int = 960) -> BearerClientFactory:
    """`read_timeout` must exceed the longest run (900 s) so a quiet stream is not cut."""
    session = boto3.session.Session(region_name=region)
    config = Config(
        signature_version=UNSIGNED,
        connect_timeout=10,
        read_timeout=read_timeout,
        retries={"total_max_attempts": 1, "mode": "standard"},
    )

    def build(token: str) -> Any:
        client = session.client(SERVICE, config=config)

        def add_bearer(request: Any, **_: Any) -> None:
            request.headers["Authorization"] = f"Bearer {token}"

        client.meta.events.register(f"before-send.{SERVICE}", add_bearer)
        return client

    return build
