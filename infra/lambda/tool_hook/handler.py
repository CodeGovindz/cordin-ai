"""`before_tool_call` hook for Cordin agents' built-in tools (Task 11, ADR-0011).

Every harness version with built-in tools runs this hook, named after its rules
(`cordin_<32 hex>`, the SHA-256 of the rules' canonical JSON). The payload carries no
agent or version (Task 11 F71), so the name is the only key. Rules are read from
RULES_TABLE, checked against their name, and cached for the life of the function: an
item never changes once written.

Decisions:
- gateway tools (`agentcore_gateway`) are allowed; Cedar on each gateway decides them;
- a harness built-in (`builtin`) is allowed if the rules list it;
- Code Interpreter (`agentcore_code_interpreter`) is allowed if the rules allow it;
- anything else, unknown rules, or rules that do not match their name: denied.

A failure raises, and the hook's `failureMode: deny` denies the call. Tool inputs are
never logged.
"""

import hashlib
import json
import logging
import os
import re
from typing import Any, Final

logger = logging.getLogger()
logger.setLevel(logging.INFO)

RULES_TABLE: Final = os.environ.get("RULES_TABLE", "")
_NAME: Final = re.compile(r"^cordin_[0-9a-f]{32}$")
NOT_ENABLED: Final = "Cordin: this tool is not enabled for this agent version."
ALLOW: Final = {"decision": "allow"}


def rules_name(canonical: str) -> str:
    return f"cordin_{hashlib.sha256(canonical.encode()).hexdigest()[:32]}"


class Rules:
    def __init__(self, canonical: str) -> None:
        data = json.loads(canonical)
        self.builtins = frozenset(str(b) for b in data.get("builtins") or [])
        self.code_interpreter = data.get("code_interpreter") is True


class RulesTable:
    def __init__(self, client: Any, table: str) -> None:
        self._client, self._table = client, table
        self._cache: dict[str, Rules] = {}

    def get(self, name: str) -> Rules | None:
        if name in self._cache:
            return self._cache[name]
        item = self._client.get_item(
            TableName=self._table, Key={"pk": {"S": name}}, ConsistentRead=True
        ).get("Item")
        canonical = (item or {}).get("rules", {}).get("S")
        if not isinstance(canonical, str):
            return None  # not cached: a build may be writing it right now
        if rules_name(canonical) != name:
            raise ValueError("stored rules do not match their name")
        rules = Rules(canonical)
        self._cache[name] = rules
        return rules


def deny(reason: str = NOT_ENABLED) -> dict[str, str]:
    return {"decision": "deny", "reason": reason}


def decide(event: dict[str, Any], table: RulesTable) -> dict[str, str]:
    if event.get("event") != "before_tool_call":
        return ALLOW  # only before_tool_call hooks point here
    context = event.get("context") or {}
    tool_type = context.get("toolType")
    tool_name = context.get("toolName")
    if tool_type == "agentcore_gateway":
        return ALLOW
    name = str(event.get("name", ""))
    if not _NAME.fullmatch(name):
        return deny()
    rules = table.get(name)
    if rules is None:
        return deny()
    if tool_type == "builtin" and isinstance(tool_name, str) and tool_name in rules.builtins:
        return ALLOW
    if tool_type == "agentcore_code_interpreter" and rules.code_interpreter:
        return ALLOW
    return deny()


def _make_table() -> RulesTable | None:
    """Built while the module loads, in Lambda's init phase: it has its own time limit
    and full CPU, while an invocation has the hook's few seconds. Importing boto3 inside
    the first invocation took over 5 s at 128 MB and the call was denied (Task 11 F75)."""
    if not RULES_TABLE:
        return None
    try:
        import boto3  # type: ignore[import-not-found]  # in the Lambda runtime, not infra's venv
    except ImportError:  # tests, where boto3 is absent
        return None
    return RulesTable(boto3.client("dynamodb"), RULES_TABLE)


_table: RulesTable | None = _make_table()


def _rules_table() -> RulesTable:
    global _table
    if _table is None:
        import boto3  # type: ignore[import-not-found]  # in the Lambda runtime, not infra's venv

        _table = RulesTable(boto3.client("dynamodb"), RULES_TABLE)
    return _table


def lambda_handler(event: dict[str, Any], _context: Any) -> dict[str, str]:
    result = decide(event, _rules_table())
    context = event.get("context") or {}
    logger.info(
        "tool call %s",
        result["decision"],
        extra={
            "rules": str(event.get("name", ""))[:64],
            "tool_type": str(context.get("toolType", ""))[:40],
            "tool_name": str(context.get("toolName", ""))[:64],
        },
    )
    return result
