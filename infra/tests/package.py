"""A stand-in for `backend/dist/lambda.zip`, so template tests need no build."""

import tempfile
import zipfile
from functools import cache
from pathlib import Path


@cache
def stand_in_package() -> str:
    path = Path(tempfile.mkdtemp(prefix="cordin-infra-test-")) / "lambda.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("run.sh", "#!/bin/sh\n")
    return str(path)


@cache
def stand_in_site() -> str:
    """A stand-in for `web/dist`."""
    folder = Path(tempfile.mkdtemp(prefix="cordin-infra-site-"))
    (folder / "index.html").write_text("<!doctype html>", encoding="utf-8")
    return str(folder)
