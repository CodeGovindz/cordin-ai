"""Shared FastAPI dependencies."""

from typing import Annotated, cast

from fastapi import Depends, Request

from cordin.core.config import Settings


def _app_settings(request: Request) -> Settings:
    # create_app() stores the Settings it was built with; routes read the same object.
    return cast(Settings, request.app.state.settings)


AppSettings = Annotated[Settings, Depends(_app_settings)]
