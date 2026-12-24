"""Translate AgentCore Harness stream events into run events (used by Task 8's runner).

Written now, against the streams recorded in R1, so both runners share one event model
from the start. Observed in R1:
- Text blocks get no `contentBlockStart`; deltas arrive straight away.
- Tool calls get `contentBlockStart` with the ID and name; the JSON input arrives in
  `toolUse.input` delta fragments and is complete at `contentBlockStop`.
- After a returned tool result, the stream echoes it as a `user` message ending with
  stop reason `tool_result`, then streams the assistant's answer.
- One `metadata` event carries token usage per invocation.
"""

import json
import logging
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, Final

from cordin.domain.catalog import catalog_for_target
from cordin.runners.base import RunnerEvent
from cordin.runners.events import (
    ConsentRequired,
    Done,
    RunError,
    StopReason,
    TextDelta,
    ToolCall,
    ToolResult,
    Usage,
    preview,
)

logger = logging.getLogger("cordin.runners.harness_mapping")

STOP_REASONS: Final[dict[str, StopReason]] = {
    "end_turn": StopReason.END_TURN,
    "stop_sequence": StopReason.END_TURN,
    "max_tokens": StopReason.MAX_TOKENS,
    "max_output_tokens_exceeded": StopReason.TOKEN_BUDGET,
    "max_iterations_exceeded": StopReason.MAX_ITERATIONS,
    "timeout_exceeded": StopReason.TIMEOUT,
    "interrupted": StopReason.CANCELLED,
    "content_filtered": StopReason.CONTENT_FILTERED,
    "tool_use": StopReason.TOOL_HANDOFF,
}

# Stop reasons that end one message inside a stream that continues.
_INTERMEDIATE: Final = frozenset({"tool_result"})


# A per-user tool the member has not connected returns an MCP URL elicitation, which the
# harness turns into this tool result text (R2b F15):
#   MCP Elicitation required: [...] with data [{"mode": "url", ..., "url": "https://..."}]
_ELICITATION_PREFIX: Final = "MCP Elicitation required"
_URL_IN_DATA: Final = re.compile(r'"url"\s*:\s*"([^"\s]+)"')
# Only a result carrying AgentCore Identity's own authorize link counts as a consent
# request, so a tool result can never raise a "Connect" prompt on its own.
_AUTHORIZE_URL: Final = re.compile(
    r"^https://bedrock-agentcore\.[a-z0-9-]+\.amazonaws\.com/identities/oauth2/authorize\?"
    r"[A-Za-z0-9._~%&=+\-]+$"
)


def consent_url(tool_result: str) -> str | None:
    """The consent link in an elicitation tool result, if it is AgentCore's own."""
    if not tool_result.startswith(_ELICITATION_PREFIX):
        return None
    for match in _URL_IN_DATA.finditer(tool_result):
        url = match.group(1).replace("\\u0026", "&")
        if _AUTHORIZE_URL.fullmatch(url):
            return url
    logger.warning("consent request without an AgentCore authorize link")
    return None


def connector_of(tool_name: str) -> str:
    """`githubv1___getAuthenticatedUser` -> `github`."""
    found = catalog_for_target(tool_name.split("___", 1)[0])
    return found.id if found is not None else "unknown"


@dataclass
class _Block:
    kind: str  # "tool_use" | "tool_result" | "text"
    tool_use_id: str = ""
    name: str = ""
    status: str = "success"
    parts: list[str] = field(default_factory=list)


def map_harness_stream(
    events: Iterable[dict[str, Any]],
    on_usage: Callable[[int, int], None] | None = None,
    *,
    portal_url: str | None = None,
) -> Iterator[RunnerEvent]:
    """`on_usage` gets the running token totals at every `metadata` event, so a caller
    keeps them even if the stream is closed before the final `Usage` (ADR-0006).

    A consent request becomes a `ConsentRequired` pointing at the Consent Portal
    (`portal_url`), never at the authorize link itself: the portal completes only the
    connections it starts from its own Connect button, so a link from a run is refused
    with `invalid_state` (Task 10c2 F58)."""
    blocks: dict[int, _Block] = {}
    tool_names: dict[str, str] = {}  # tool use ID -> tool name, for consent events
    input_tokens = output_tokens = 0
    final_stop: str | None = None

    for event in events:
        ((kind, body),) = event.items()
        if kind == "messageStart":
            blocks = {}
        elif kind == "contentBlockStart":
            start = body["start"]
            index = body["contentBlockIndex"]
            if "toolUse" in start:
                use = start["toolUse"]
                blocks[index] = _Block("tool_use", use["toolUseId"], use["name"])
            elif "toolResult" in start:
                res = start["toolResult"]
                blocks[index] = _Block(
                    "tool_result", res["toolUseId"], status=res.get("status", "success")
                )
        elif kind == "contentBlockDelta":
            delta = body["delta"]
            block = blocks.get(body["contentBlockIndex"])
            if "text" in delta:
                yield TextDelta(text=delta["text"])
            elif block is not None and block.kind == "tool_use" and "toolUse" in delta:
                block.parts.append(delta["toolUse"].get("input", ""))
            elif block is not None and block.kind == "tool_result" and "toolResult" in delta:
                block.parts += [c["text"] for c in delta["toolResult"] if "text" in c]
        elif kind == "contentBlockStop":
            block = blocks.pop(body["contentBlockIndex"], None)
            if block is not None and block.kind == "tool_use":
                tool_names[block.tool_use_id] = block.name
                yield ToolCall(
                    tool_use_id=block.tool_use_id,
                    name=block.name,
                    input=json.loads("".join(block.parts) or "{}"),
                )
            elif block is not None and block.kind == "tool_result":
                text = " ".join(block.parts)
                if text.startswith(_ELICITATION_PREFIX):
                    # The tool result shown in test chat never repeats an elicitation's
                    # link, even one that is not AgentCore's (R2b F15, Task 10d); the
                    # client gets the portal as a structured event, for AgentCore's only.
                    genuine = consent_url(text) is not None
                    if genuine and portal_url is not None:
                        yield ConsentRequired(
                            tool_use_id=block.tool_use_id,
                            connector=connector_of(tool_names.get(block.tool_use_id, "")),
                            url=portal_url,
                        )
                    elif genuine:
                        logger.warning("consent request but no Consent Portal is configured")
                    text = "The member must connect this account first."
                yield ToolResult(
                    tool_use_id=block.tool_use_id,
                    status="error" if block.status == "error" else "success",
                    preview=preview(text),
                )
        elif kind == "messageStop":
            if body["stopReason"] not in _INTERMEDIATE:
                final_stop = body["stopReason"]
        elif kind == "metadata":
            input_tokens += body["usage"]["inputTokens"]
            output_tokens += body["usage"]["outputTokens"]
            if on_usage is not None:
                on_usage(input_tokens, output_tokens)
        elif kind.endswith("Exception") or kind == "runtimeClientError":
            logger.warning("harness stream error", extra={"harness_event": kind})
            yield Usage(input_tokens=input_tokens, output_tokens=output_tokens)
            yield RunError(code="runtime_error", message="The agent runtime reported an error.")
            return

    yield Usage(input_tokens=input_tokens, output_tokens=output_tokens)
    if final_stop is None:
        yield RunError(code="internal_error", message="The run ended without a stop reason.")
        return
    reason = STOP_REASONS.get(final_stop, StopReason.OTHER)
    if reason is StopReason.OTHER:
        logger.warning("unmapped harness stop reason", extra={"stop_reason": final_stop})
    yield Done(stop_reason=reason)
