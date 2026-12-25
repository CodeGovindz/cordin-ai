"""The per-user tool gateway's AWS side (Task 10b, ADR-0004b): one gateway target per
catalog connector version, signing each call with the running member's own OAuth token.

The target's credential configuration is AUTHORIZATION_CODE with the connector's
credential provider (Cordin's OAuth app) and returns to the Consent Portal, which binds
each consent to the member who signed in there (session binding, acceptance gate 5).
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cordin.domain.catalog import CatalogConnector
from cordin.domain.compiler import UserGateway
from cordin.integrations.agentcore_tools import GatewayTargets, ToolBackendError

logger = logging.getLogger("cordin.integrations.agentcore_user_tools")


@dataclass(frozen=True, slots=True)
class UserToolsConfig:
    gateway: UserGateway
    gateway_id: str
    portal_url: str
    providers: dict[str, str]  # catalog ID -> its OAuth2 credential provider ARN
    poll_seconds: float = 3.0
    timeout_seconds: float = 300.0


class AgentCoreUserTools:
    def __init__(
        self,
        config: UserToolsConfig,
        *,
        control: Any,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._c = config
        self._targets = GatewayTargets(
            config.gateway_id,
            control,
            sleep=sleep,
            monotonic=monotonic,
            poll_seconds=config.poll_seconds,
            timeout_seconds=config.timeout_seconds,
        )
        self._ids: dict[str, str] = {}

    @property
    def gateway(self) -> UserGateway:
        return self._c.gateway

    @property
    def portal_url(self) -> str:
        return self._c.portal_url

    def available(self, connector: CatalogConnector) -> bool:
        """Whether Cordin has an OAuth app for this connector in this stage."""
        return connector.id in self._c.providers

    def ensure_target(self, connector: CatalogConnector) -> str:
        """The connector version's target, created on first use. Returns its ID."""
        if connector.target_name in self._ids:
            return self._ids[connector.target_name]
        provider = self._c.providers.get(connector.id)
        if provider is None:
            raise ToolBackendError(f"no OAuth app is configured for {connector.name}")
        credentials = [
            {
                "credentialProviderType": "OAUTH",
                "credentialProvider": {
                    "oauthCredentialProvider": {
                        "providerArn": provider,
                        "scopes": list(connector.scopes),
                        "grantType": "AUTHORIZATION_CODE",
                        "defaultReturnUrl": f"{self._c.portal_url}/connect/callback",
                    }
                },
            }
        ]
        target_id = self._targets.ensure(
            connector.target_name,
            f"{connector.name}: {connector.description}",
            {"openApiSchema": {"inlinePayload": connector.canonical_schema}},
            credentials,
        )
        self._ids[connector.target_name] = target_id
        return target_id

    def target(self, target_id: str) -> dict[str, Any] | None:
        return self._targets.get(target_id)
