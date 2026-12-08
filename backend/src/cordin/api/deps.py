"""Shared FastAPI dependencies.

``create_app()`` stores long-lived objects on ``app.state``; these dependencies hand
routes the same objects, and tests substitute them by passing their own to create_app.
"""

from typing import TYPE_CHECKING, Annotated, cast

from fastapi import Depends, Request

from cordin.core.config import Settings
from cordin.repositories.agents import AgentRepository

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient


def _app_settings(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def _bedrock_runtime(request: Request) -> "BedrockRuntimeClient":
    return cast("BedrockRuntimeClient", request.app.state.bedrock_runtime)


def _agent_repository(request: Request) -> AgentRepository:
    return cast(AgentRepository, request.app.state.agent_repository)


AppSettings = Annotated[Settings, Depends(_app_settings)]
BedrockRuntime = Annotated["BedrockRuntimeClient", Depends(_bedrock_runtime)]
Agents = Annotated[AgentRepository, Depends(_agent_repository)]
