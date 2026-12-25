"""Built-in tools an agent may use, and the rules its `before_tool_call` hook enforces
(Task 11, ADR-0011).

Offered: `todo_write` (the agent keeps a task list), `retrieve_context` (large tool
results move out of context and are fetched on demand) and the AWS-managed Code
Interpreter (a sandbox without internet access or an IAM role: Task 11 F74). Not
offered: `shell`, `read`, `write` and `edit` run in the runtime VM, where the agent role's
credentials can be fetched (R2a F3); `subagent` multiplies cost; Browser opens the
internet; `web_fetch` follows redirects inside the runtime VM (Task 11 F76), so web pages
are read through web connectors instead (`domain/web.py`).

A version with built-in tools gets one `before_tool_call` hook. The hook payload names
neither the agent nor the version (F71), so the hook's name is the rules' own SHA-256:
rules are written once under that name and never change, and each harness version keeps
the hook it was built with (F70), so a rollback also restores the earlier rules.
"""

import hashlib
import json
from collections.abc import Iterable
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict


class BuiltinTool(StrEnum):
    TODO_WRITE = "todo_write"
    RETRIEVE_CONTEXT = "retrieve_context"
    CODE_INTERPRETER = "code_interpreter"


# Tool names the model sees. The harness types them `builtin` and
# `agentcore_code_interpreter` (F71, F74).
CODE_INTERPRETER_TOOL_NAME: Final = "code_interpreter"
HARNESS_BUILTINS: Final = frozenset({BuiltinTool.TODO_WRITE, BuiltinTool.RETRIEVE_CONTEXT})


def builtin_selectors(tools: Iterable[BuiltinTool]) -> list[str]:
    """`allowedTools` selectors: plain names for harness built-ins (the form tested
    live, F70) and `@code_interpreter` for the configured Code Interpreter tool."""
    chosen = set(tools)
    selectors = [t.value for t in HARNESS_BUILTINS if t in chosen]
    if BuiltinTool.CODE_INTERPRETER in chosen:
        selectors.append(f"@{CODE_INTERPRETER_TOOL_NAME}")
    return sorted(selectors)


class ToolRules(BaseModel):
    """What one version's hook allows beyond gateway tools, which Cedar checks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    builtins: tuple[str, ...]  # harness built-in tool names, sorted
    code_interpreter: bool

    @classmethod
    def of(cls, tools: Iterable[BuiltinTool]) -> "ToolRules":
        chosen = set(tools)
        return cls(
            builtins=tuple(sorted(t.value for t in HARNESS_BUILTINS if t in chosen)),
            code_interpreter=BuiltinTool.CODE_INTERPRETER in chosen,
        )

    def canonical(self) -> str:
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

    @property
    def name(self) -> str:
        """`cordin_` + 32 hex of the rules' SHA-256: 39 characters, within the hook name
        limit of 64 (`[a-zA-Z0-9_-]+`)."""
        return f"cordin_{hashlib.sha256(self.canonical().encode()).hexdigest()[:32]}"
