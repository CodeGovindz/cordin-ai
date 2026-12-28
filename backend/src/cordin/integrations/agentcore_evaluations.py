"""Quality scores from AgentCore Evaluations (Task 14, ADR-0015).

The judge reads a run's telemetry: spans from `aws/spans` and, from the harness's runtime
log group, the records holding the message text. Both arrive within about a minute, if the
session was not stopped at once (F106-F108). It is told what a good answer does
(`Builtin.GoalSuccessRate` with an assertion), because without that it fails a correct
refusal (F109). A score decides nothing, so every failure becomes a note.
"""

import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from botocore.exceptions import BotoCoreError, ClientError

from cordin.domain.evaluation import Score

logger = logging.getLogger("cordin.integrations.agentcore_evaluations")

EVALUATOR: Final = "Builtin.GoalSuccessRate"
_SPANS_GROUP: Final = "aws/spans"
_SESSION_ID_RE: Final = re.compile(r"^cordin-[0-9a-f]{32}$")  # it goes into a query
_POLL_SECONDS: Final = 15
_TELEMETRY_WAIT: Final = timedelta(seconds=240)
_QUERY_POLLS: Final = 60  # one a second


class AgentCoreScorer:
    def __init__(
        self,
        *,
        logs: Any,
        data: Any,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._logs = logs  # the CloudWatch Logs client
        self._data = data  # the `bedrock-agentcore` client
        self._sleep = sleep
        self._now = now

    def score(
        self,
        harness_id: str,
        session_id: str,
        expect: str,
        started: datetime,
        finished: datetime,
        heartbeat: Callable[[], None],
    ) -> Score:
        """Wait for the session's telemetry, then judge it against `expect`. The wait
        ends a fixed time after the runs finished, so many cases share it."""
        if not _SESSION_ID_RE.fullmatch(session_id):
            return Score(note="no session to score")
        try:
            while True:
                heartbeat()
                records = self._telemetry(harness_id, session_id, int(started.timestamp()))
                if records is not None:
                    found = self._evaluate(records, session_id, expect)
                    if found is not None:
                        return found
                if self._now() >= finished + _TELEMETRY_WAIT:
                    return Score(note="the run's telemetry did not arrive in time")
                self._sleep(_POLL_SECONDS)
        except ClientError as exc:
            logger.warning("scoring failed", exc_info=True)
            return Score(note=f"scoring failed ({exc.response.get('Error', {}).get('Code', '?')})")
        except BotoCoreError:
            logger.warning("scoring failed", exc_info=True)
            return Score(note="scoring failed (AWS could not be reached)")

    def _telemetry(
        self, harness_id: str, session_id: str, since: int
    ) -> list[dict[str, Any]] | None:
        """The session's spans and log records, once the agent's own span and the record
        with its text are both there."""
        name = harness_id.rsplit("-", 1)[0]
        groups = self._logs.describe_log_groups(
            logGroupNamePrefix=f"/aws/bedrock-agentcore/runtimes/harness_{name}-"
        )["logGroups"]
        if not groups:
            return None
        events = self._query(str(groups[0]["logGroupName"]), session_id, since)
        spans = self._query(_SPANS_GROUP, session_id, since)
        agent = {
            s.get("spanId") for s in spans if str(s.get("name", "")).startswith("invoke_agent")
        }
        if not agent & {e.get("spanId") for e in events if "body" in e}:
            return None
        return spans + events

    def _query(self, group: str, session_id: str, since: int) -> list[dict[str, Any]]:
        query_id = self._logs.start_query(
            logGroupName=group,
            startTime=since - 60,
            endTime=int(self._now().timestamp()) + 60,
            queryString=(
                "fields @message "
                "| filter ispresent(scope.name) and ispresent(attributes.session.id) "
                f'| filter attributes.session.id = "{session_id}" '
                "| sort @timestamp asc | limit 1000"
            ),
        )["queryId"]
        for _ in range(_QUERY_POLLS):
            found = self._logs.get_query_results(queryId=query_id)
            if found["status"] not in ("Scheduled", "Running"):
                break
            self._sleep(1)
        else:
            return []
        return [
            json.loads(field["value"])
            for row in found["results"]
            for field in row
            if field["field"] == "@message" and field["value"].startswith("{")
        ]

    def _evaluate(
        self, records: list[dict[str, Any]], session_id: str, expect: str
    ) -> Score | None:
        """None if AWS says the telemetry is still incomplete."""
        results = self._data.evaluate(
            evaluatorId=EVALUATOR,
            evaluationInput={"sessionSpans": records},
            evaluationReferenceInputs=[
                {
                    "context": {"spanContext": {"sessionId": session_id}},
                    "assertions": [{"text": expect}],
                }
            ],
        )["evaluationResults"]
        if not results:
            return Score(note="the evaluator returned nothing")
        result = results[0]
        code = result.get("errorCode")
        if code == "LogEventMissingException":
            return None
        if code:
            return Score(note=f"scoring failed ({code})")
        value, label = result.get("value"), result.get("label")
        return Score(
            value=None if value is None else float(value),
            label=None if label is None else str(label),
        )
