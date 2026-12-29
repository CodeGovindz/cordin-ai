"""The worker function: publish jobs from the queue, and the scheduled tasks (ADR-0017).

Events:
- from the queue: `{"Records": [{"body": "{\\"job_id\\": ...}"}]}`, one job at a time;
- `{"task": "sweep"}`: queue again the jobs that were lost or cut off;
- `{"task": "daily_check"}`: drift and retiring models.

A job's failure is logged, not raised: the sweep retries it, with growing waits.
"""

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

import boto3
from fastapi import FastAPI

from cordin.domain.models import REGISTRY
from cordin.main import create_app
from cordin.repositories.lifecycle import LifecycleRepository
from cordin.services.daily_check import DailyCheck
from cordin.services.publishing import PublishingService, run_claimed

logger = logging.getLogger("cordin.worker")


@lru_cache(maxsize=1)
def _app() -> FastAPI:
    # The same wiring as the API. Its web server is never started here.
    return create_app()


def run_records(
    records: list[dict[str, Any]],
    publishing: PublishingService,
    lifecycle: LifecycleRepository,
    *,
    owner: str,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    for record in records:
        job_id = None
        try:
            job_id = str(json.loads(record["body"])["job_id"])
            for follow_up in run_claimed(publishing, lifecycle, job_id, owner=owner, clock=clock):
                publishing.runner.submit(follow_up)
        except Exception:
            logger.exception("job failed", extra={"job_id": job_id})


def sweep(publishing: PublishingService, lifecycle: LifecycleRepository) -> int:
    overdue = lifecycle.overdue_jobs()
    for job in overdue:
        logger.info("queueing a job again", extra={"job_id": job.id, "attempts": job.attempts})
        publishing.runner.submit(job)
    return len(overdue)


def daily_check(app: FastAPI) -> list[str]:
    settings = app.state.settings
    topic = settings.alerts_topic_arn
    sns = boto3.session.Session(region_name=settings.aws_region).client("sns")

    def notify(subject: str, body: str) -> None:
        if topic is None:
            logger.warning("no alerts topic; findings are only logged", extra={"findings": body})
            return
        sns.publish(TopicArn=topic, Subject=subject[:100], Message=body)

    return DailyCheck(
        app.state.publishing,
        app.state.lifecycle,
        models=[m.model_id for m in REGISTRY],
        model_status=app.state.publishing.builder.model_lifecycle,
        notify=notify,
    ).run()


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    app = _app()
    publishing: PublishingService = app.state.publishing
    lifecycle: LifecycleRepository = app.state.lifecycle
    task = event.get("task")
    if task == "sweep":
        return {"queued": sweep(publishing, lifecycle)}
    if task == "daily_check":
        return {"findings": len(daily_check(app))}
    run_records(event["Records"], publishing, lifecycle, owner=f"lambda-{context.aws_request_id}")
    return {}
