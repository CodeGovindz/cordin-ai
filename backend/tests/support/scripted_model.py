"""A Strands `Model` that replays scripted turns.

Runner tests use it so the real Strands agent loop, limits and stream processing run,
while no Bedrock call is made. Each `stream()` call consumes the next turn.
"""

import asyncio
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from strands.models import Model


@dataclass
class Turn:
    chunks: Sequence[str] = ("Hello", " there.")
    stop_reason: str = "end_turn"
    input_tokens: int = 12
    output_tokens: int = 3
    delay_seconds: float = 0.0  # pause before streaming, to exercise timeouts
    raises: BaseException | None = None


@dataclass
class ScriptedModel(Model):
    turns: list[Turn] = field(default_factory=lambda: [Turn()])
    calls: list[dict[str, Any]] = field(default_factory=list)

    def update_config(self, **model_config: Any) -> None:
        pass

    def get_config(self) -> dict[str, Any]:
        return {"model_id": "scripted"}

    def structured_output(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    async def stream(  # type: ignore[override]
        self,
        messages: Any,
        tool_specs: Any = None,
        system_prompt: str | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.calls.append({"messages": messages, "system_prompt": system_prompt})
        if not self.turns:
            raise AssertionError("ScriptedModel ran out of turns")
        turn = self.turns.pop(0)
        if turn.delay_seconds:
            await asyncio.sleep(turn.delay_seconds)
        if turn.raises is not None:
            raise turn.raises
        yield {"messageStart": {"role": "assistant"}}
        for chunk in turn.chunks:
            yield {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": chunk}}}
        yield {"contentBlockStop": {"contentBlockIndex": 0}}
        yield {"messageStop": {"stopReason": turn.stop_reason}}
        yield {
            "metadata": {
                "usage": {
                    "inputTokens": turn.input_tokens,
                    "outputTokens": turn.output_tokens,
                    "totalTokens": turn.input_tokens + turn.output_tokens,
                },
                "metrics": {"latencyMs": 1},
            }
        }
