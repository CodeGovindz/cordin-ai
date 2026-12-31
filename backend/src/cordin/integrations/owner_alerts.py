"""Email the platform's owner through the alerts topic (ADR-0017)."""

import logging
from collections.abc import Callable

import boto3

from cordin.core.config import Settings

logger = logging.getLogger("cordin.owner_alerts")

Notify = Callable[[str, str], None]


def owner_notifier(settings: Settings) -> Notify:
    """Without a topic (local runs), messages are only logged, without their text."""
    topic = settings.alerts_topic_arn
    if topic is None:

        def log_only(subject: str, body: str) -> None:
            logger.warning("no alerts topic; the owner was not told", extra={"subject": subject})

        return log_only
    sns = boto3.session.Session(region_name=settings.aws_region).client("sns")

    def publish(subject: str, body: str) -> None:
        sns.publish(TopicArn=topic, Subject=subject[:100], Message=body)

    return publish
