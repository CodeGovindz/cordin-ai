"""Thin wrapper over the Bedrock runtime client.

Rules every model call in this codebase follows:
- ``maxTokens`` is always set explicitly. Leaving it unset reserves the model's maximum
  output quota per request, which causes throttling (see the Bedrock quota docs).
- Model IDs here are inference profile IDs (``us.`` prefix), not base model IDs.
- Only AWS error *codes* leave this module; AWS error messages can contain account
  details and are logged, not returned.
"""

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

logger = logging.getLogger("cordin.integrations.bedrock")

# The health check asks for a one-word reply; a small cap keeps each call well under
# a cent and bounds quota reservation.
PING_MAX_TOKENS: Final = 16
_PING_PROMPT: Final = "Reply with the single word OK."


@dataclass(frozen=True, slots=True)
class ModelPing:
    model_id: str
    reachable: bool
    latency_ms: float
    input_tokens: int | None = None
    output_tokens: int | None = None
    stop_reason: str | None = None
    error_code: str | None = None


def create_runtime_client(region: str) -> "BedrockRuntimeClient":
    """Credentials come from the default AWS chain (``AWS_PROFILE``, a role, ...)."""
    config = Config(
        region_name=region,
        retries={"max_attempts": 3, "mode": "adaptive"},
        connect_timeout=5,
        read_timeout=30,
    )
    return boto3.session.Session().client("bedrock-runtime", config=config)


def ping_model(client: "BedrockRuntimeClient", model_id: str) -> ModelPing:
    """Send one tiny Converse request and report reachability and token usage."""
    started = time.perf_counter()

    def elapsed_ms() -> float:
        return round((time.perf_counter() - started) * 1000, 1)

    try:
        response = client.converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": _PING_PROMPT}]}],
            inferenceConfig={"maxTokens": PING_MAX_TOKENS, "temperature": 0.0},
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "ClientError")
        logger.warning(
            "model ping failed", extra={"model_id": model_id, "aws_error_code": code}, exc_info=exc
        )
        return ModelPing(model_id, reachable=False, latency_ms=elapsed_ms(), error_code=code)
    except BotoCoreError as exc:
        # Raised before a response exists: no credentials, endpoint unreachable, timeout.
        code = type(exc).__name__
        logger.warning(
            "model ping failed", extra={"model_id": model_id, "aws_error_code": code}, exc_info=exc
        )
        return ModelPing(model_id, reachable=False, latency_ms=elapsed_ms(), error_code=code)

    usage = response["usage"]
    return ModelPing(
        model_id=model_id,
        reachable=True,
        latency_ms=elapsed_ms(),
        input_tokens=usage["inputTokens"],
        output_tokens=usage["outputTokens"],
        stop_reason=response["stopReason"],
    )
