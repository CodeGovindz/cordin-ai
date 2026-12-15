"""Live: LocalStrandsRunner against Bedrock (Nova 2 Lite). Costs a fraction of a cent.

$env:AWS_PROFILE = "cordin-dev"; uv run pytest -m aws
"""

import pytest

from cordin.core.config import Settings
from cordin.runners.base import UsageMeter
from cordin.runners.events import Done, StopReason, TextDelta, Usage
from cordin.runners.local_strands import LocalStrandsRunner, bedrock_model_factory
from tests.support.agents import make_spec


@pytest.mark.aws
@pytest.mark.anyio
async def test_local_runner_streams_a_real_answer() -> None:
    runner = LocalStrandsRunner(bedrock_model_factory(Settings().aws_region))
    spec = make_spec(
        instructions="Answer in one short sentence.",
        model={
            "provider": "bedrock",
            "model_id": "us.amazon.nova-2-lite-v1:0",
            "inference": {"max_tokens": 200},
        },
    )

    meter = UsageMeter()
    events = [e async for e in runner.run(spec, "What is a unit test?", meter)]

    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert text.strip()
    [usage] = [e for e in events if isinstance(e, Usage)]
    assert usage.input_tokens > 0
    assert 0 < usage.output_tokens <= 200
    assert (meter.input_tokens, meter.output_tokens) == (usage.input_tokens, usage.output_tokens)
    assert events[-1] == Done(stop_reason=StopReason.END_TURN)
