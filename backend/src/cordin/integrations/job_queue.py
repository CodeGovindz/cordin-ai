"""Sending publish jobs to the worker function (Task 15b, ADR-0017).

The message names a job; the job itself is in the table, written with the change that needs
it. A lost or failed message therefore costs only time: the worker's sweep sends it again.
"""

import json
import logging
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from cordin.domain.lifecycle import Job

logger = logging.getLogger("cordin.integrations.job_queue")


class SqsJobRunner:
    """A `JobRunner` that hands each job to the queue."""

    def __init__(self, client: Any, queue_url: str) -> None:
        self._client = client
        self._queue_url = queue_url

    def submit(self, job: Job) -> None:
        try:
            self._client.send_message(
                QueueUrl=self._queue_url, MessageBody=json.dumps({"job_id": job.id})
            )
        except (BotoCoreError, ClientError):
            # The request that made the job has already changed state: do not fail it.
            logger.exception("could not queue a job", extra={"job_id": job.id})
