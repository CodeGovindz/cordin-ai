"""ping_model() against botocore's Stubber.

The Stubber validates every request against the real Bedrock service model, so these
tests also prove the request is well-formed and that maxTokens is always sent.
"""

from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import EndpointConnectionError
from botocore.stub import Stubber

from cordin.integrations.bedrock import ping_model
from tests.support.bedrock import (
    MODEL_ID,
    converse_response,
    expected_ping_request,
    offline_runtime_client,
)

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


def test_successful_ping_reports_usage(
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
) -> None:
    client, stubber = bedrock_stub
    stubber.add_response("converse", converse_response(9, 2), expected_ping_request())

    ping = ping_model(client, MODEL_ID)

    assert ping.reachable
    assert (ping.input_tokens, ping.output_tokens, ping.stop_reason) == (9, 2, "end_turn")
    assert ping.error_code is None
    assert ping.latency_ms >= 0


@pytest.mark.parametrize(
    "aws_code", ["AccessDeniedException", "ThrottlingException", "ValidationException"]
)
def test_aws_errors_return_code_only(
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber], aws_code: str
) -> None:
    client, stubber = bedrock_stub
    stubber.add_client_error(
        "converse",
        service_error_code=aws_code,
        service_message="account 123456789012 is not authorized",
        http_status_code=400,
        expected_params=expected_ping_request(),
    )

    ping = ping_model(client, MODEL_ID)

    assert not ping.reachable
    assert ping.error_code == aws_code
    assert ping.input_tokens is None


def test_network_failure_is_reported_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    # A dedicated client: monkeypatching the shared one would leak into other tests.
    client = offline_runtime_client()

    def fail(**_: Any) -> None:
        raise EndpointConnectionError(
            endpoint_url="https://bedrock-runtime.us-east-1.amazonaws.com"
        )

    monkeypatch.setattr(client, "converse", fail)

    ping = ping_model(client, MODEL_ID)

    assert not ping.reachable
    assert ping.error_code == "EndpointConnectionError"
