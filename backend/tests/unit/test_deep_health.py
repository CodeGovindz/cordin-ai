from typing import TYPE_CHECKING

from botocore.stub import Stubber
from fastapi.testclient import TestClient

from cordin.core.config import Environment, Settings
from cordin.main import create_app
from tests.support.bedrock import MODEL_ID, converse_response, expected_ping_request

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


def test_deep_health_ok_when_model_answers(
    client: TestClient, bedrock_stub: tuple["BedrockRuntimeClient", Stubber]
) -> None:
    bedrock_stub[1].add_response("converse", converse_response(9, 2), expected_ping_request())

    response = client.get("/health/deep")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["model"] | {"latency_ms": 0} == {
        "model_id": MODEL_ID,
        "reachable": True,
        "latency_ms": 0,
        "input_tokens": 9,
        "output_tokens": 2,
        "error_code": None,
    }


def test_deep_health_503_with_code_when_model_fails(
    client: TestClient, bedrock_stub: tuple["BedrockRuntimeClient", Stubber]
) -> None:
    bedrock_stub[1].add_client_error(
        "converse",
        service_error_code="AccessDeniedException",
        service_message="secret account detail",
        http_status_code=403,
        expected_params=expected_ping_request(),
    )

    response = client.get("/health/deep")

    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["model"]["error_code"] == "AccessDeniedException"
    assert "secret account detail" not in response.text


def test_deep_health_not_mounted_in_production(
    bedrock_stub: tuple["BedrockRuntimeClient", Stubber],
) -> None:
    # No queued responses: if the route called AWS, the Stubber would fail the test.
    prod_app = create_app(Settings(env=Environment.PROD), bedrock_runtime=bedrock_stub[0])

    with TestClient(prod_app) as prod_client:
        assert prod_client.get("/health/deep").status_code == 404
