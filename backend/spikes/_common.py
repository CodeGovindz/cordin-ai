"""Helpers shared by spike scripts (R2 onwards). Not imported by the application."""

import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import IO, Any

import boto3

REGION = "us-east-1"
BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent


def session() -> boto3.session.Session:
    return boto3.session.Session(region_name=REGION)


@cache
def account_id() -> str:
    """The signed-in account, read at run time so it is never stored in the repo."""
    return str(session().client("sts").get_caller_identity()["Account"])


def redact(text: str) -> str:
    """Results are committed to a public repo: replace the account ID."""
    return text.replace(account_id(), "<ACCOUNT_ID>")


class Recorder:
    """Appends one JSON line per measurement. Never pass tokens or secrets in."""

    def __init__(self, results_dir: Path) -> None:
        self.dir = results_dir
        self.dir.mkdir(parents=True, exist_ok=True)

    def __call__(self, kind: str, **fields: Any) -> None:
        entry = {"at": datetime.now(UTC).isoformat(), "kind": kind, **fields}
        line = redact(json.dumps(entry, default=str))
        with (self.dir / "measurements.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        print(line, flush=True)


def single_instance_lock(results_dir: Path) -> IO[str]:
    """Refuse to run if another copy of the spike is active (R1 incident)."""
    results_dir.mkdir(parents=True, exist_ok=True)
    handle = (results_dir / ".spike.lock").open("a+")
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("another copy of this spike is running; stop it first")
    return handle


def wait_for(
    get: Callable[[], dict[str, Any]], label: str, timeout: int = 20 * 60, poll: int = 10
) -> tuple[str, float, dict[str, Any]]:
    """Poll until status is READY/ACTIVE or ends in FAILED."""
    started = time.monotonic()
    while True:
        resp = get()
        status = str(resp["status"])
        if status in {"READY", "ACTIVE"} or status.endswith("FAILED"):
            return status, round(time.monotonic() - started, 1), resp
        if time.monotonic() - started > timeout:
            raise TimeoutError(f"{label} still {status} after {timeout}s")
        time.sleep(poll)
