"""The shared tool gateway's AWS side (Task 10, ADR-0004a): connector credentials,
gateway targets and the per-version Cedar policies.

- A connector's API key is a Secrets Manager secret under `cordin/<stage>/connectors/`,
  read by an AgentCore API key credential provider (`EXTERNAL` source). The backend
  writes the secret and never reads it back; only the gateway's role can read it.
- A connector revision is one gateway target, created once and never updated
  (ADR-0005). Targets are found by their generated name, so a call repeated after a
  crash finds what the first one created.
- A version with tools gets one Cedar policy that permits its operations to its agent's
  role. Policies are found by name for the same reason.

Every method is safe to repeat.
"""

import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, Final

from botocore.exceptions import ClientError

from cordin.domain.connectors import ApiKeyAuth, Connector, ConnectorRevision, CredentialLocation

logger = logging.getLogger("cordin.integrations.agentcore_tools")

SECRET_JSON_KEY: Final = "api_key"  # noqa: S105 (a JSON field name, not a secret)
_READY: Final = "READY"
_ACTIVE: Final = "ACTIVE"
_NOT_FOUND: Final = "ResourceNotFoundException"


_ACCOUNT_RE: Final = re.compile(r"\b\d{12}\b")


class ToolBackendError(Exception):
    """AgentCore refused or failed a change. The message is AWS's reason, which says
    what is wrong with a schema, with account IDs removed; it is shown to the owner."""

    def __init__(self, message: str) -> None:
        super().__init__(_ACCOUNT_RE.sub("<account>", message)[:500])


@dataclass(frozen=True, slots=True)
class ToolsConfig:
    stage: str
    gateway_id: str
    gateway_arn: str
    policy_engine_id: str
    secret_prefix: str  # cordin/<stage>/connectors/
    provider_prefix: str  # cordin-<stage>-
    poll_seconds: float = 3.0
    timeout_seconds: float = 300.0


@dataclass(frozen=True, slots=True)
class Credential:
    provider_arn: str
    secret_arn: str


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _message(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Message", ""))[:500]


class AgentCoreTools:
    def __init__(
        self,
        config: ToolsConfig,
        *,
        control: Any,
        secrets: Any,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._c = config
        self._control = control
        self._secrets = secrets
        self._sleep = sleep
        self._monotonic = monotonic

    @property
    def gateway_arn(self) -> str:
        return self._c.gateway_arn

    # ------------------------------------------------------------------ names

    def secret_name(self, tenant_id: str, connector_id: str) -> str:
        return f"{self._c.secret_prefix}{tenant_id}/{connector_id}"

    def provider_name(self, connector_id: str) -> str:
        # Provider ARNs allow letters, digits, '-' and '.': no underscore.
        return f"{self._c.provider_prefix}{connector_id.replace('_', '-')}"

    # ------------------------------------------------------------------ credentials

    def put_credential(self, tenant_id: str, connector_id: str, api_key: str) -> Credential:
        """Store the key (a new secret, or a new value of the existing one) and make
        sure the credential provider points at it."""
        name = self.secret_name(tenant_id, connector_id)
        value = json.dumps({SECRET_JSON_KEY: api_key})
        try:
            secret_arn = str(
                self._secrets.create_secret(
                    Name=name,
                    SecretString=value,
                    Description=f"API key of Cordin connector {connector_id}",
                    Tags=[
                        {"Key": "project", "Value": "cordin-ai"},
                        {"Key": "stage", "Value": self._c.stage},
                        {"Key": "workspace", "Value": tenant_id},
                    ],
                )["ARN"]
            )
        except ClientError as exc:
            if _code(exc) != "ResourceExistsException":
                raise
            secret_arn = str(
                self._secrets.put_secret_value(SecretId=name, SecretString=value)["ARN"]
            )
        provider = self.provider_name(connector_id)
        source = {
            "apiKeySecretSource": "EXTERNAL",
            "apiKeySecretConfig": {"secretId": secret_arn, "jsonKey": SECRET_JSON_KEY},
        }
        try:
            try:
                self._control.get_api_key_credential_provider(name=provider)
            except ClientError as exc:
                if _code(exc) != _NOT_FOUND:
                    raise
                made = self._control.create_api_key_credential_provider(
                    name=provider,
                    **source,
                    tags={"project": "cordin-ai", "stage": self._c.stage, "workspace": tenant_id},
                )
            else:
                made = self._control.update_api_key_credential_provider(name=provider, **source)
        except ClientError as exc:
            if _code(exc) == "ValidationException":
                raise ToolBackendError(_message(exc)) from None
            raise
        return Credential(provider_arn=str(made["credentialProviderArn"]), secret_arn=secret_arn)

    def delete_credential(self, tenant_id: str, connector_id: str) -> None:
        try:
            self._control.delete_api_key_credential_provider(name=self.provider_name(connector_id))
        except ClientError as exc:
            if _code(exc) != _NOT_FOUND:
                raise
        try:
            self._secrets.delete_secret(
                SecretId=self.secret_name(tenant_id, connector_id),
                ForceDeleteWithoutRecovery=True,
            )
        except ClientError as exc:
            if _code(exc) != _NOT_FOUND:
                raise

    # ------------------------------------------------------------------ targets

    def _targets(self) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            page = self._control.list_gateway_targets(
                gatewayIdentifier=self._c.gateway_id, **({"nextToken": token} if token else {})
            )
            yield from page.get("items", [])
            token = page.get("nextToken")
            if not token:
                return

    def find_target(self, target_name: str) -> dict[str, Any] | None:
        found = next((t for t in self._targets() if t["name"] == target_name), None)
        return None if found is None else self.target(str(found["targetId"]))

    def target(self, target_id: str) -> dict[str, Any] | None:
        try:
            return dict(
                self._control.get_gateway_target(
                    gatewayIdentifier=self._c.gateway_id, targetId=target_id
                )
            )
        except ClientError as exc:
            if _code(exc) == _NOT_FOUND:
                return None
            raise

    def target_names(self) -> set[str]:
        return {str(t["name"]) for t in self._targets()}

    def create_target(
        self,
        connector: Connector,
        revision: ConnectorRevision,
        schema: str,
        credential: Credential | None,
    ) -> str:
        """Create the revision's target, or find the one an earlier attempt created,
        and wait until it is ready. Returns the target ID."""
        found = self.find_target(revision.target_name)
        if found is not None and str(found["status"]) in ("FAILED", "CREATE_PENDING_AUTH"):
            self.delete_target(revision.target_name)
            found = None
        if found is None:
            request: dict[str, Any] = {
                "gatewayIdentifier": self._c.gateway_id,
                "name": revision.target_name,
                "description": f"{connector.name} (revision {revision.number})"[:200],
                "targetConfiguration": {"mcp": {"openApiSchema": {"inlinePayload": schema}}},
            }
            if connector.auth is not None:
                if credential is None:
                    raise ToolBackendError("the connector has no stored API key")
                request["credentialProviderConfigurations"] = [
                    credential_configuration(connector.auth, credential.provider_arn)
                ]
            try:
                target_id = str(self._control.create_gateway_target(**request)["targetId"])
            except ClientError as exc:
                if _code(exc) in ("ValidationException", "ConflictException"):
                    raise ToolBackendError(_message(exc)) from None
                raise
        else:
            target_id = str(found["targetId"])
        self._wait_target(target_id)
        return target_id

    def _wait_target(self, target_id: str) -> None:
        deadline = self._monotonic() + self._c.timeout_seconds
        while True:
            found = self.target(target_id)
            if found is None:
                raise ToolBackendError(f"gateway target {target_id} disappeared")
            status = str(found["status"])
            if status == _READY:
                return
            if status.endswith(("FAILED", "UNSUCCESSFUL", "PENDING_AUTH")):
                reasons = "; ".join(str(r) for r in found.get("statusReasons", []))
                raise ToolBackendError(reasons or status)
            if self._monotonic() > deadline:
                raise ToolBackendError("timed out waiting for the gateway target")
            self._sleep(self._c.poll_seconds)

    def delete_target(self, target_name: str) -> None:
        found = next((t for t in self._targets() if t["name"] == target_name), None)
        if found is None:
            return
        try:
            self._control.delete_gateway_target(
                gatewayIdentifier=self._c.gateway_id, targetId=found["targetId"]
            )
        except ClientError as exc:
            if _code(exc) != _NOT_FOUND:
                raise

    # ------------------------------------------------------------------ policies

    def _policies(self) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            page = self._control.list_policies(
                policyEngineId=self._c.policy_engine_id, **({"nextToken": token} if token else {})
            )
            yield from page.get("policies", [])
            token = page.get("nextToken")
            if not token:
                return

    def policies_named(self, prefix: str) -> list[dict[str, Any]]:
        return [p for p in self._policies() if str(p["name"]).startswith(prefix)]

    def policy(self, policy_id: str) -> dict[str, Any] | None:
        try:
            return dict(
                self._control.get_policy(
                    policyEngineId=self._c.policy_engine_id, policyId=policy_id
                )
            )
        except ClientError as exc:
            if _code(exc) == _NOT_FOUND:
                return None
            raise

    def put_policy(self, name: str, statement: str, description: str, token: str) -> str:
        """Create the policy, or update the existing one of that name if its statement
        differs, and wait until it is active. Returns the policy ID."""
        found = next((p for p in self._policies() if p["name"] == name), None)
        engine = self._c.policy_engine_id
        definition = {"cedar": {"statement": statement}}
        try:
            if found is None:
                policy_id = str(
                    self._control.create_policy(
                        policyEngineId=engine,
                        name=name,
                        description=description,
                        definition=definition,
                        validationMode="FAIL_ON_ANY_FINDINGS",
                        clientToken=token,
                    )["policyId"]
                )
            else:
                policy_id = str(found["policyId"])
                current = found.get("definition", {}).get("cedar", {}).get("statement")
                if current != statement:
                    self._wait_policy(policy_id)
                    self._control.update_policy(
                        policyEngineId=engine,
                        policyId=policy_id,
                        definition=definition,
                        validationMode="FAIL_ON_ANY_FINDINGS",
                    )
        except ClientError as exc:
            if _code(exc) == "ValidationException":
                raise ToolBackendError(_message(exc)) from None
            raise
        self._wait_policy(policy_id)
        return policy_id

    def _wait_policy(self, policy_id: str) -> None:
        deadline = self._monotonic() + self._c.timeout_seconds
        while True:
            found = self.policy(policy_id)
            if found is None:
                raise ToolBackendError(f"policy {policy_id} disappeared")
            status = str(found["status"])
            if status == _ACTIVE:
                return
            if status.endswith("FAILED"):
                reasons = "; ".join(str(r) for r in found.get("statusReasons", []))
                raise ToolBackendError(reasons or status)
            if self._monotonic() > deadline:
                raise ToolBackendError("timed out waiting for the tool policy")
            self._sleep(self._c.poll_seconds)

    def delete_policy(self, policy_id: str) -> None:
        try:
            self._control.delete_policy(policyEngineId=self._c.policy_engine_id, policyId=policy_id)
        except ClientError as exc:
            if _code(exc) != _NOT_FOUND:
                raise


def credential_configuration(auth: ApiKeyAuth, provider_arn: str) -> dict[str, Any]:
    provider: dict[str, Any] = {
        "providerArn": provider_arn,
        "credentialParameterName": auth.parameter_name,
        "credentialLocation": (
            "HEADER" if auth.location is CredentialLocation.HEADER else "QUERY_PARAMETER"
        ),
    }
    if auth.prefix is not None:
        provider["credentialPrefix"] = auth.prefix
    return {
        "credentialProviderType": "API_KEY",
        "credentialProvider": {"apiKeyCredentialProvider": provider},
    }
