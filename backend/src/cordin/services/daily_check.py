"""Once a day, look for what changed behind Cordin's back (ADR-0017).

Two checks, both read-only and free of model calls:
- drift: every published or waiting deployment's AWS resources against its manifest;
- models: every model Cordin offers that AWS no longer lists as active.
The owner is told only when there is something to say.
"""

import logging
from collections.abc import Callable, Iterable

from cordin.repositories.lifecycle import LifecycleRepository
from cordin.services.publishing import PublishingService

logger = logging.getLogger("cordin.services.daily_check")

# Model ID -> its lifecycle status at AWS, or None when it cannot be read.
ModelStatus = Callable[[str], str | None]
Notify = Callable[[str, str], None]  # subject, body

_MAX_LINES = 200  # an SNS message holds 256 KB


class DailyCheck:
    def __init__(
        self,
        publishing: PublishingService,
        lifecycle: LifecycleRepository,
        *,
        models: Iterable[str],
        model_status: ModelStatus,
        notify: Notify,
    ) -> None:
        self._publishing = publishing
        self._lifecycle = lifecycle
        self._models = tuple(models)
        self._model_status = model_status
        self._notify = notify

    def run(self) -> list[str]:
        """What was found, one line each. Sends nothing when the list is empty."""
        lines: list[str] = []
        for tenant_id, agent_id in self._lifecycle.agents_with_pointers():
            where = f"workspace {tenant_id}, agent {agent_id}"
            try:
                findings = self._publishing.drift(tenant_id, agent_id)
            except Exception:
                logger.exception("drift check failed", extra={"agent_id": agent_id})
                lines.append(f"{where}: the drift check failed (see the worker's log)")
                continue
            lines += [
                f"{where}: {f.resource}: expected {f.expected}, found {f.actual}" for f in findings
            ]
        for model_id in self._models:
            status = self._model_status(model_id)
            if status is not None and status != "ACTIVE":
                lines.append(f"model {model_id}: AWS lists it as {status}")
        logger.info("daily check finished", extra={"findings": len(lines)})
        if lines:
            shown = lines[:_MAX_LINES]
            if len(lines) > len(shown):
                shown.append(f"... and {len(lines) - len(shown)} more")
            self._notify(f"Cordin daily check: {len(lines)} to look at", "\n".join(shown))
        return lines
