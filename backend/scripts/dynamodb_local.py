"""Download, verify and run DynamoDB Local (the official AWS emulator) without Docker.

DynamoDB Local is a Java application; it needs a Java 17+ runtime. This script keeps
the download in a per-user cache outside the repo and verifies AWS's published SHA-256
before extracting.

    uv run python scripts/dynamodb_local.py install       # download + verify (idempotent)
    uv run python scripts/dynamodb_local.py run --port 8000

Tests do not call this script; tests/support/dynamodb.py imports `ensure_installed`
and `start` from here and runs an in-memory instance per test session.
"""

import argparse
import hashlib
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Final

# DynamoDB Local v3.x (current major version per the AWS developer guide). v3 is
# published as .zip only; the v3 .tar.gz URL returns 403 although a stale checksum
# file for it still exists.
BASE_URL: Final = "https://d1ni2b6xgvw0s0.cloudfront.net/v3.x"
ARCHIVE: Final = "dynamodb_local_latest.zip"
DOWNLOAD_TIMEOUT_SECONDS: Final = 120


def cache_dir() -> Path:
    """Overridable with CORDIN_DYNAMODB_LOCAL_DIR (CI points this at its cache path)."""
    if override := os.environ.get("CORDIN_DYNAMODB_LOCAL_DIR"):
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "cordin" / "dynamodb-local"


def _fetch(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-HTTPS download: {url}")
    with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:  # noqa: S310
        data: bytes = response.read()
        return data


def _expected_sha256() -> str:
    # The published file looks like "<64 hex chars> *dynamodb_local_latest.zip".
    text = _fetch(f"{BASE_URL}/{ARCHIVE}.sha256").decode("ascii").strip()
    digest = text.split()[0].lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise RuntimeError(f"unexpected checksum file format: {text!r}")
    return digest


def jar_path() -> Path:
    return cache_dir() / "DynamoDBLocal.jar"


def ensure_installed() -> Path:
    """Download and extract once. Re-downloads only if the jar is missing."""
    jar = jar_path()
    if jar.exists():
        return jar
    target = cache_dir()
    target.mkdir(parents=True, exist_ok=True)
    expected = _expected_sha256()
    archive = _fetch(f"{BASE_URL}/{ARCHIVE}")
    actual = hashlib.sha256(archive).hexdigest()
    if actual != expected:
        raise RuntimeError(f"DynamoDB Local checksum mismatch: expected {expected}, got {actual}")
    staging = target.with_name(target.name + ".partial")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    archive_path = staging / ARCHIVE
    archive_path.write_bytes(archive)
    with zipfile.ZipFile(archive_path) as archive_zip:
        root = staging.resolve()
        for member in archive_zip.namelist():
            # Reject entries that would land outside the staging directory.
            if not (root / member).resolve().is_relative_to(root):
                raise RuntimeError(f"unsafe path in archive: {member!r}")
        archive_zip.extractall(staging)
    archive_path.unlink()
    if not (staging / "DynamoDBLocal.jar").exists():
        raise RuntimeError("archive did not contain DynamoDBLocal.jar")
    shutil.rmtree(target)
    staging.rename(target)
    return jar


def java_executable() -> str:
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        candidate = Path(java_home) / "bin" / ("java.exe" if sys.platform == "win32" else "java")
        if candidate.exists():
            return str(candidate)
    found = shutil.which("java")
    if found is None:
        raise RuntimeError("Java 17+ is required for DynamoDB Local; `java` was not found")
    return found


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@dataclass
class LocalProcess:
    """A running DynamoDB Local. Output goes to a log file, never to an unread pipe:
    a pipe nobody drains fills up and blocks the Java process."""

    proc: subprocess.Popen[bytes]
    log_path: Path
    _log: IO[bytes]

    def stop(self) -> None:
        try:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        finally:
            self._log.close()

    def log_tail(self, chars: int = 2000) -> str:
        self._log.flush()
        return self.log_path.read_text(errors="replace")[-chars:]


def start(port: int, *, in_memory: bool = True) -> LocalProcess:
    jar = ensure_installed()
    args = [
        java_executable(),
        f"-Djava.library.path={jar.parent / 'DynamoDBLocal_lib'}",
        "-jar",
        str(jar),
        "-port",
        str(port),
        "-inMemory" if in_memory else "-sharedDb",
    ]
    log_path = cache_dir() / f"dynamodb-local-{port}.log"
    log = log_path.open("wb")
    proc = subprocess.Popen(  # noqa: S603 - fixed argument list, no shell
        args, cwd=jar.parent, stdout=log, stderr=subprocess.STDOUT
    )
    local = LocalProcess(proc=proc, log_path=log_path, _log=log)
    try:
        wait_until_listening(local, port)
    except BaseException:
        local.stop()
        raise
    return local


def wait_until_listening(local: LocalProcess, port: int, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if local.proc.poll() is not None:
            raise RuntimeError(
                f"DynamoDB Local exited with code {local.proc.returncode}:\n{local.log_tail()}"
            )
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.2)
    raise TimeoutError(f"DynamoDB Local did not listen on port {port} within {timeout}s")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("install")
    run = sub.add_parser("run")
    run.add_argument("--port", type=int, default=8000)
    run.add_argument("--persist", action="store_true", help="keep data in the cache dir")
    args = parser.parse_args()
    if args.cmd == "install":
        print(ensure_installed())
        return
    local = start(args.port, in_memory=not args.persist)
    print(f"DynamoDB Local listening on http://127.0.0.1:{args.port} (Ctrl+C to stop)")
    try:
        local.proc.wait()
    except KeyboardInterrupt:
        pass
    finally:
        local.stop()


if __name__ == "__main__":
    main()
