"""Live Bedrock check. Costs a fraction of a cent. Run manually:

$env:AWS_PROFILE = "cordin-dev"; uv run pytest -m aws
"""

import pytest

from cordin.core.config import Settings
from cordin.integrations.bedrock import PING_MAX_TOKENS, create_runtime_client, ping_model


@pytest.mark.aws
def test_health_model_answers_within_token_cap() -> None:
    settings = Settings()
    client = create_runtime_client(settings.aws_region)

    ping = ping_model(client, settings.health_model_id)

    assert ping.reachable, f"model unreachable: {ping.error_code}"
    assert ping.input_tokens is not None
    assert ping.input_tokens > 0
    assert ping.output_tokens is not None
    assert 0 < ping.output_tokens <= PING_MAX_TOKENS
