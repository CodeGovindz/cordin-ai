"""AgentCore data-plane clients for calling harnesses (ADR-0003, ADR-0016).

A harness for an agent with per-user connectors takes a member's token in the
`Authorization` header and no SigV4 signature. Every other harness is called with the
backend's own AWS sign-in. A client is built per run, with that run's token baked in,
so two runs can never send each other's token. Building a client from a shared session
reuses the parsed service model and costs well under a millisecond after the first.

Retries are off: a retried `InvokeHarness` would start the agent a second time.

The trace header is dropped. In a Lambda function botocore copies the invocation's header
onto every call, and without tracing it says `Sampled=0`, which AgentCore obeys: the run
left no spans, so a test case run by the worker could not be scored (Task 15b spike).
"""

from collections.abc import Callable
from typing import Any, Final

import boto3
from botocore import UNSIGNED
from botocore.config import Config

SERVICE: Final = "bedrock-agentcore"

# A member's token, or None for AWS sign-in.
BearerClientFactory = Callable[[str | None], Any]


def bearer_client_factory(region: str, *, read_timeout: int = 960) -> BearerClientFactory:
    """`read_timeout` must exceed the longest run (900 s) so a quiet stream is not cut."""
    session = boto3.session.Session(region_name=region)
    config = Config(
        connect_timeout=10,
        read_timeout=read_timeout,
        retries={"total_max_attempts": 1, "mode": "standard"},
    )
    unsigned = config.merge(Config(signature_version=UNSIGNED))

    def drop_trace_header(request: Any, **_: Any) -> None:
        # Removed just before sending: botocore adds it after any `before-call` handler of
        # ours would run, and it is not part of the signature.
        if "X-Amzn-Trace-Id" in request.headers:
            del request.headers["X-Amzn-Trace-Id"]

    def build(token: str | None) -> Any:
        client = session.client(SERVICE, config=config if token is None else unsigned)
        client.meta.events.register(f"before-send.{SERVICE}", drop_trace_header)
        if token is not None:

            def add_bearer(request: Any, **_: Any) -> None:
                request.headers["Authorization"] = f"Bearer {token}"

            client.meta.events.register(f"before-send.{SERVICE}", add_bearer)
        return client

    return build
