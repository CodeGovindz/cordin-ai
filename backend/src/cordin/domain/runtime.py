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
