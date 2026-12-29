"""What the harness clients put on the wire (ADR-0016, ADR-0017)."""

from typing import Any

import pytest

from cordin.integrations.agentcore import bearer_client_factory


class NotSentError(Exception):
    """Raised in place of sending the request."""


def headers_of_a_call(token: str | None) -> dict[str, str]:
    client = bearer_client_factory("us-east-1")(token)
    seen: dict[str, str] = {}

    def capture(request: Any, **_: Any) -> None:
        for name, value in request.headers.items():
            seen[name.lower()] = value.decode() if isinstance(value, bytes) else str(value)
        raise NotSentError()

    client.meta.events.register_last("before-send.bedrock-agentcore", capture)
    with pytest.raises(NotSentError):
        client.invoke_harness(
            harnessArn="arn:aws:bedrock-agentcore:us-east-1:000000000000:harness/x",
            runtimeSessionId="cordin-" + "0" * 32,
            messages=[{"role": "user", "content": [{"text": "hi"}]}],
        )
    return seen


@pytest.mark.parametrize("token", [None, "member-token"])
def test_a_lambda_functions_trace_header_is_not_passed_on(
    token: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `Sampled=0` AgentCore records nothing about the run."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "cordin-dev-worker")
    monkeypatch.setenv("_X_AMZN_TRACE_ID", "Root=1-6b33563b-0;Parent=0;Sampled=0")

    headers = headers_of_a_call(token)

    assert "x-amzn-trace-id" not in headers
    assert headers["authorization"].startswith("AWS4-HMAC-SHA256" if token is None else "Bearer ")
