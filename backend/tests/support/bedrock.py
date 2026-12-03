"""Shared Bedrock test helpers: a Stubber-backed client and canned Converse payloads."""

from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config

from cordin.integrations.bedrock import PING_MAX_TOKENS

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

MODEL_ID = "us.amazon.nova-micro-v1:0"


def offline_runtime_client() -> "BedrockRuntimeClient":
    """A real client with fake credentials, for use under botocore's Stubber."""
    return boto3.session.Session(
        aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1"
    ).client("bedrock-runtime", config=Config(retries={"max_attempts": 1}))


def converse_response(input_tokens: int = 9, output_tokens: int = 2) -> dict[str, Any]:
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": "OK"}]}},
        "stopReason": "end_turn",
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": input_tokens + output_tokens,
        },
        "metrics": {"latencyMs": 120},
    }


def expected_ping_request() -> dict[str, Any]:
    return {
        "modelId": MODEL_ID,
        "messages": [{"role": "user", "content": [{"text": "Reply with the single word OK."}]}],
        "inferenceConfig": {"maxTokens": PING_MAX_TOKENS, "temperature": 0.0},
    }
