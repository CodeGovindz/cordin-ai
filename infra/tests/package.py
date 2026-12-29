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
