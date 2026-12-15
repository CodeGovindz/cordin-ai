"""Usage limits for tests, equal to the production defaults (ADR-0006).

Written out rather than read from `Settings()`, which would see the developer's
environment at import time. `test_config.py` checks they match the defaults.
"""

from cordin.domain.usage import UsageLimits

LIMITS = UsageLimits(
    platform_monthly_micro_usd=5_000_000,
    user_monthly_micro_usd=2_000_000,
    workspace_monthly_micro_usd=1_000_000,
    max_active_runs_per_user=2,
    max_active_runs_per_workspace=5,
    run_starts_per_minute_per_user=10,
)
