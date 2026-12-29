"""Build `backend/dist/lambda.zip`, the code of the hosted API and worker (ADR-0017).

    uv run python scripts/build_lambda.py

Linux arm64 wheels of the locked dependencies, plus the `cordin` package, without Docker.
The zip is written here, not by the CDK, so `run.sh` is executable even when built on
Windows, and the same input gives the same bytes: an unchanged build is not redeployed.
"""

import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Final

BACKEND: Final = Path(__file__).resolve().parents[1]
OUTPUT: Final = BACKEND / "dist" / "lambda.zip"
PYTHON: Final = "3.12"
PLATFORM: Final = "aarch64-manylinux2014"
# Lambda's limit for code and layers, unzipped.
MAX_UNZIPPED_BYTES: Final = 250 * 2**20
# Started by the Lambda Web Adapter for the API; the worker imports `cordin.worker`.
RUN_SH: Final = (
    "#!/bin/sh\n"
    "PYTHONPATH=$LAMBDA_TASK_ROOT:$PYTHONPATH:$LAMBDA_RUNTIME_DIR "
    "exec python -m uvicorn --factory cordin.main:create_app --port=$PORT --no-access-log\n"
)
_EPOCH: Final = (1980, 1, 1, 0, 0, 0)  # the earliest date a zip can hold


def install(work: Path) -> Path:
    target = work / "package"
    requirements = work / "requirements.txt"
    env = {**os.environ, "UV_LINK_MODE": "copy"}
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("uv is not on PATH")

    def run(*args: str) -> None:
        subprocess.run([uv, *args], cwd=BACKEND, env=env, check=True)  # noqa: S603 (fixed)

    run(
        "export",
        "--locked",
        "--no-dev",
        "--no-emit-project",
        "--format=requirements-txt",
        "--quiet",
        "--output-file",
        str(requirements),
    )
    pip = ["pip", "install", "--quiet", "--target", str(target), "--only-binary=:all:"]
    platform = ["--python-platform", PLATFORM, "--python-version", PYTHON]
    run(*pip, *platform, "--require-hashes", "-r", str(requirements))
    # Installed, not copied: `cordin` reads its version from the package metadata.
    run("pip", "install", "--quiet", "--target", str(target), "--no-deps", ".")
    return target


def left_out(path: Path) -> bool:
    # `direct_url.json` names the folder it was built from, on this computer.
    return "__pycache__" in path.parts or path.name in ("direct_url.json", ".lock")


def entry(name: str, mode: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=_EPOCH)
    info.create_system = 3  # Unix, so the permissions count
    info.external_attr = (0o100000 | mode) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def write_zip(source: Path, output: Path) -> int:
    """Returns the size of what was packed, unzipped."""
    files = {
        path.relative_to(source).as_posix(): path
        for path in source.rglob("*")
        if path.is_file() and not left_out(path.relative_to(source))
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    size = len(RUN_SH)
    with zipfile.ZipFile(output, "w") as archive:
        for name in sorted(files):
            data = files[name].read_bytes()
            size += len(data)
            archive.writestr(entry(name, 0o644), data, compresslevel=9)
        archive.writestr(entry("run.sh", 0o755), RUN_SH, compresslevel=9)
    return size


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cordin-lambda-") as work:
        size = write_zip(install(Path(work)), OUTPUT)
    if size > MAX_UNZIPPED_BYTES:
        OUTPUT.unlink()
        raise SystemExit(f"the package is {size / 2**20:.0f} MB unzipped; Lambda allows 250")
    print(
        f"{OUTPUT.relative_to(BACKEND)}: {OUTPUT.stat().st_size / 2**20:.1f} MB, "
        f"{size / 2**20:.1f} MB unzipped"
    )


if __name__ == "__main__":
    main()
