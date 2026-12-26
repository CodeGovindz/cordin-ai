"""The shared tool gateway's AWS side (Task 10, ADR-0004a): connector credentials,
gateway targets and the per-version Cedar policies.

- A connector's API key is a Secrets Manager secret under `cordin/<stage>/connectors/`,
  read by an AgentCore API key credential provider (`EXTERNAL` source). The backend
  writes the secret and never reads it back; only the gateway's role can read it.
- A connector revision is one gateway target, created once and never updated
  (ADR-0005). Targets are found by their generated name, so a call repeated after a
  crash finds what the first one created.
- A web connector's target is the fetch Lambda with the `fetch` tool (Task 11b); its
  hosts are stored by target name before the target exists.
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

from cordin.domain.compiler import statement_sha256
from cordin.domain.connectors import (
    ApiKeyAuth,
    Connector,
    ConnectorKind,
    ConnectorRevision,
    CredentialLocation,
)
from cordin.domain.knowledge import definition_of, target_configuration
from cordin.domain.web import web_definition
from cordin.integrations.agentcore_knowledge import AgentCoreKnowledge
from cordin.integrations.web_hosts import WebHostsStore

logger = logging.getLogger("cordin.integrations.agentcore_tools")

SECRET_JSON_KEY: Final = "api_key"  # noqa: S105 (a JSON field name, not a secret)
_READY: Final = "READY"
_ACTIVE: Final = "ACTIVE"
STRICT_VALIDATION: Final = "FAIL_ON_ANY_FINDINGS"
SCHEMA_ONLY_VALIDATION: Final = "IGNORE_ALL_FINDINGS"  # kill switches only (F54)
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


@dataclass(frozen=True, slots=True)
class WebFetch:
    """The fetch Lambda behind web connector targets, and their hosts (Task 11b)."""

    function_arn: str
    hosts: WebHostsStore


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _message(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Message", ""))[:500]


class GatewayTargets:
    """Targets of one gateway, found by their never-reused names, so every call is safe
    to repeat after a crash. Targets are created once and never updated (ADR-0005)."""

    def __init__(
        self,
        gateway_id: str,
        control: Any,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        poll_seconds: float = 3.0,
        timeout_seconds: float = 300.0,
    ) -> None:
        self._gateway = gateway_id
        self._control = control
        self._sleep = sleep
        self._monotonic = monotonic
        self._poll = poll_seconds
        self._timeout = timeout_seconds

    def _list(self) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            page = self._control.list_gateway_targets(
                gatewayIdentifier=self._gateway, **({"nextToken": token} if token else {})
            )
            yield from page.get("items", [])
            token = page.get("nextToken")
            if not token:
                return

    def names(self) -> set[str]:
        return {str(t["name"]) for t in self._list()}

    def find(self, name: str) -> dict[str, Any] | None:
        found = next((t for t in self._list() if t["name"] == name), None)
        return None if found is None else self.get(str(found["targetId"]))

    def get(self, target_id: str) -> dict[str, Any] | None:
        try:
            return dict(
                self._control.get_gateway_target(
                    gatewayIdentifier=self._gateway, targetId=target_id
                )
            )
        except ClientError as exc:
            if _code(exc) == _NOT_FOUND:
                return None
            raise

    def ensure(
        self,
        name: str,
        description: str,
        configuration: dict[str, Any],
        credentials: list[dict[str, Any]],
    ) -> str:
        """Create a target with the MCP `configuration` (`openApiSchema` or `lambda`), or
        find the one an earlier attempt created, and wait until it is ready. A failed one
        is replaced. Returns the target ID."""
        found = self.find(name)
        if found is not None and str(found["status"]) in ("FAILED", "CREATE_PENDING_AUTH"):
            self.delete(name)
            found = None
        if found is None:
            request: dict[str, Any] = {
                "gatewayIdentifier": self._gateway,
                "name": name,
                "description": description[:200],
                "targetConfiguration": {"mcp": configuration},
            }
            if credentials:
                request["credentialProviderConfigurations"] = credentials
            try:
                target_id = str(self._control.create_gateway_target(**request)["targetId"])
            except ClientError as exc:
                if _code(exc) in ("ValidationException", "ConflictException"):
                    raise ToolBackendError(_message(exc)) from None
                raise
        else:
            target_id = str(found["targetId"])
        self._wait(target_id)
        return target_id

    def _wait(self, target_id: str) -> None:
        deadline = self._monotonic() + self._timeout
        while True:
            found = self.get(target_id)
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
            self._sleep(self._poll)

    def delete(self, name: str) -> None:
        found = next((t for t in self._list() if t["name"] == name), None)
        if found is None:
            return
        try:
            self._control.delete_gateway_target(
                gatewayIdentifier=self._gateway, targetId=found["targetId"]
            )
        except ClientError as exc:
            if _code(exc) != _NOT_FOUND:
                raise


class AgentCoreTools:
    def __init__(
        self,
        config: ToolsConfig,
        *,
        control: Any,
        secrets: Any,
        web: WebFetch | None = None,
        knowledge: AgentCoreKnowledge | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._c = config
        self._control = control
        self._secrets = secrets
        self._web = web
        self._knowledge = knowledge
        self._sleep = sleep
        self._monotonic = monotonic
        self._targets = GatewayTargets(
            config.gateway_id,
            control,
            sleep=sleep,
            monotonic=monotonic,
            poll_seconds=config.poll_seconds,
            timeout_seconds=config.timeout_seconds,
        )

    @property
    def gateway_arn(self) -> str:
        return self._c.gateway_arn

    @property
    def web_available(self) -> bool:
        return self._web is not None

    @property
    def knowledge_available(self) -> bool:
        return self._knowledge is not None

    @property
    def knowledge(self) -> AgentCoreKnowledge | None:
        return self._knowledge

    def _need_knowledge(self) -> AgentCoreKnowledge:
        if self._knowledge is None:
            raise ToolBackendError("knowledge connectors are not configured")
        return self._knowledge

    def create_knowledge_base(self, tenant_id: str, connector_id: str) -> tuple[str, str]:
        return self._need_knowledge().ensure(tenant_id, connector_id)

    def delete_knowledge_base(self, connector_id: str) -> None:
        self._need_knowledge().delete(connector_id)

    def knowledge_definition_of(self, connector_id: str, target: dict[str, Any]) -> str | None:
        """The definition a knowledge target describes now, for the drift check; None
        if it is not the query-only search of the connector's own knowledge base."""
        if self._knowledge is None:
            return None
        kb_id = self._knowledge.find(connector_id)
        if kb_id is None:
            return None
        return definition_of(target.get("targetConfiguration", {}).get("mcp", {}), kb_id)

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

    def find_target(self, target_name: str) -> dict[str, Any] | None:
        return self._targets.find(target_name)

    def target(self, target_id: str) -> dict[str, Any] | None:
        return self._targets.get(target_id)

    def target_names(self) -> set[str]:
        return self._targets.names()

    def create_target(
        self,
        connector: Connector,
        revision: ConnectorRevision,
        schema: str,
        credential: Credential | None,
    ) -> str:
        """Create the revision's target, or find the one an earlier attempt created,
        and wait until it is ready. Returns the target ID."""
        if connector.kind is ConnectorKind.WEB:
            return self._create_web_target(connector, revision, schema)
        if connector.kind is ConnectorKind.KNOWLEDGE:
            return self._create_knowledge_target(connector, revision)
        credentials: list[dict[str, Any]] = []
        if connector.auth is not None:
            if credential is None:
                raise ToolBackendError("the connector has no stored API key")
            credentials = [credential_configuration(connector.auth, credential.provider_arn)]
        return self._targets.ensure(
            revision.target_name,
            f"{connector.name} (revision {revision.number})",
            {"openApiSchema": {"inlinePayload": schema}},
            credentials,
        )

    def _create_knowledge_target(self, connector: Connector, revision: ConnectorRevision) -> str:
        kb_id = self._need_knowledge().find(connector.id)
        if kb_id is None:
            raise ToolBackendError("the knowledge base is missing")
        description = f"Search the documents in '{connector.name}'. {connector.description}"
        return self._targets.ensure(
            revision.target_name,
            f"{connector.name} (knowledge)",
            target_configuration(kb_id, description.strip()),
            [{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
        )

    def _create_web_target(
        self, connector: Connector, revision: ConnectorRevision, schema: str
    ) -> str:
        if self._web is None:
            raise ToolBackendError("web connectors are not configured")
        self._web.hosts.put(revision.target_name, revision.web_hosts)  # before the target
        tool = json.loads(schema)["tool"]
        return self._targets.ensure(
            revision.target_name,
            f"{connector.name} (revision {revision.number})",
            {
                "lambda": {
                    "lambdaArn": self._web.function_arn,
                    "toolSchema": {"inlinePayload": [tool]},
                }
            },
            [{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
        )

    def web_definition_of(self, target_name: str, target: dict[str, Any]) -> str | None:
        """The web definition a Lambda target and its stored hosts describe now, for the
        drift check; None if it is not the fetch Lambda with one tool and known hosts."""
        if self._web is None:
            return None
        lambda_ = target.get("targetConfiguration", {}).get("mcp", {}).get("lambda", {})
        tools = lambda_.get("toolSchema", {}).get("inlinePayload") or []
        hosts = self._web.hosts.get(target_name)
        if lambda_.get("lambdaArn") != self._web.function_arn or len(tools) != 1 or not hosts:
            return None
        return web_definition(hosts, tools[0])

    def delete_target(self, target_name: str) -> None:
        self._targets.delete(target_name)
        if self._web is not None:
            self._web.hosts.delete(target_name)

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

    def put_policy(
        self,
        name: str,
        statement: str,
        description: str,
        token: str,
        *,
        validation_mode: str = STRICT_VALIDATION,
    ) -> str:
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
                        validationMode=validation_mode,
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
                        validationMode=validation_mode,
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

    def put_block(self, name: str, statement: str, description: str) -> None:
        """Create or replace a kill-switch policy and wait until it is active.

        A kill switch denies every caller the listed tools, which the engine's semantic
        checks reject as "Overly Restrictive" (Task 10c F54). Only schema checks run for
        it, so it must still name real tools; per-version permits stay strict."""
        token = f"{name.replace('_', '-')}-{statement_sha256(statement)[:24]}"
        self.put_policy(name, statement, description, token, validation_mode=SCHEMA_ONLY_VALIDATION)

    def remove_block(self, name: str) -> None:
        for found in self.policies_named(name):
            if found["name"] == name:
                self.delete_policy(str(found["policyId"]))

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
