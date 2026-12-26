"""Estimated AgentCore Runtime cost of a harness run (Task 8, ADR-0006).

Runtime bills each second of CPU actually used and of peak memory, from microVM start
to stop. The harness stream reports neither, so we charge a conservative estimate:
wall-clock seconds at the full default allocation of a session (2 vCPU, 8 GB) at the
x86 rates, the higher of the two architectures. The runner stops each session when its
run ends, so no idle time is billed after it. Compare with Cost Explorer before trusting
the estimate any further.
"""

import math
from datetime import date
from decimal import Decimal
from typing import Final

# AWS Price List API, AmazonBedrockAgentCore, us-east-1, read 2026-12-15:
# USE1-Runtime:Consumption-based:vCPU-v2-x86 and :Memory-v2-x86.
VCPU_USD_PER_HOUR: Final = Decimal("0.1505")
GB_USD_PER_HOUR: Final = Decimal("0.0199")
PRICE_CHECKED_ON: Final = date(2026, 12, 15)
ALLOCATED_VCPU: Final = 2
ALLOCATED_GB: Final = 8
# Allowed for session start and stop around the run's own timeout.
OVERHEAD_SECONDS: Final = 30

_MICRO_USD_PER_SECOND: Final = (
    (ALLOCATED_VCPU * VCPU_USD_PER_HOUR + ALLOCATED_GB * GB_USD_PER_HOUR) / 3600 * 1_000_000
)


def runtime_cost_micro_usd(seconds: float) -> int:
    """Estimated cost of a session that lasted `seconds`, rounded up."""
    if seconds <= 0:
        return 0
    return math.ceil(Decimal(str(seconds)) * _MICRO_USD_PER_SECOND)


def worst_case_runtime_micro_usd(timeout_seconds: int) -> int:
    return runtime_cost_micro_usd(timeout_seconds + OVERHEAD_SECONDS)


# ---------------------------------------------------------------- Code Interpreter (Task 11)
# The AWS-managed Code Interpreter bills its own sandbox per second: CPU actually used and
# peak memory, from start until the session ends (AgentCore pricing page). Nothing reports
# that usage to Cordin, so each call is charged a fixed, conservative estimate: its own
# session (each spike call opened one, Task 11 F74), 2 vCPU busy for a minute, and 4 GB
# held until the session's 900-second timeout in case the harness does not stop it.
# AWS Price List API, AmazonBedrockAgentCore, us-east-1, read 2026-12-24:
# USE1-CodeInterpreter:Consumption-based:vCPU and :Memory.
CI_VCPU_USD_PER_HOUR: Final = Decimal("0.0895")
CI_GB_USD_PER_HOUR: Final = Decimal("0.00945")
CI_PRICE_CHECKED_ON: Final = date(2026, 12, 24)
CI_VCPU: Final = 2
CI_GB: Final = 4
CI_ACTIVE_SECONDS: Final = 60
CI_SESSION_TIMEOUT_SECONDS: Final = 900


def code_interpreter_call_micro_usd() -> int:
    """The estimate for one Code Interpreter call, rounded up."""
    cpu = CI_VCPU * CI_ACTIVE_SECONDS * CI_VCPU_USD_PER_HOUR
    memory = CI_GB * (CI_ACTIVE_SECONDS + CI_SESSION_TIMEOUT_SECONDS) * CI_GB_USD_PER_HOUR
    return math.ceil((cpu + memory) / 3600 * 1_000_000)


def code_interpreter_cost_micro_usd(calls: int) -> int:
    return max(calls, 0) * code_interpreter_call_micro_usd()


# ---------------------------------------------------------------- knowledge search (Task 12)

# Bedrock Managed Knowledge Base `Retrieve`: $1 per 1,000 calls (AWS Price List API,
# AmazonBedrockAgentCore, USE1-Knowledge-Base:Consumption-based:Retrieval, read
# 2026-12-25). Storage is not metered: the workspace cap bounds it at $0.10 a month.
KNOWLEDGE_SEARCH_MICRO_USD: Final = 1_000
