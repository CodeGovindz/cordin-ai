"""Builds published agents on AgentCore Harness (Task 9, ADR-0009 and its amendment).

One execution role per agent, and one harness per deployment, never updated. Both are
named from IDs, so a resumed job finds what an interrupted one created. Every create
carries an idempotency token derived from the deployment, so repeating a call is safe.

- build: ensure the role (inside the permissions boundary), then create the deployment's
  harness. AWS builds it once, for its DEFAULT endpoint, which Cordin calls. Nothing is
  sent to it until the deployment is approved (or an approver tries it).
- promote: check the harness is still what was built, so the pointer can flip.
- release: delete the harnesses and tool policies nothing retained uses.
- cleanup: delete the agent's harnesses, role and log groups.

IAM is eventually consistent: a harness created right after its role can fail with
"Role validation failed" (R3). That failure is retried a bounded number of times after
deleting the failed harness; any other failure ends the build.
"""

import json
import logging
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, Final

from botocore.exceptions import ClientError

from cordin.domain.builtins import BuiltinTool, ToolRules
from cordin.domain.compiler import (
    HarnessContext,
    UserGateway,
    allowed_tools,
    assumed_role_arn,
    client_token,
    create_request,
    deployment_harness_name,
    foundation_model_id,
    harness_family,
    harness_name,
    request_sha256,
    role_policy,
    statement_sha256,
    tool_policy_name,
    tool_policy_statement,
    trust_policy,
)
from cordin.domain.connectors import schema_sha256
from cordin.domain.drift import DriftClass, DriftFinding
from cordin.domain.lifecycle import (
    DEFAULT_ENDPOINT,
    AgentVersion,
    Deployment,
    DeploymentState,
    HarnessRecord,
    Manifest,
    PinnedTool,
)
from cordin.integrations.agentcore_tools import AgentCoreTools
from cordin.integrations.agentcore_user_tools import AgentCoreUserTools
from cordin.integrations.tool_rules import ToolRulesStore
from cordin.services.publishing import (
    DeployedVersion,
    Heartbeat,
    Retained,
    base_manifest,
)

logger = logging.getLogger("cordin.integrations.agentcore_builder")

NAME: Final = "agentcore_harness"
LOG_RETENTION_DAYS: Final = 7
_ROLE_POLICY_NAME: Final = "agent"
_ROLE_RETRIES: Final = 5  # waits of 15, 30, 45 and 60 s: 2.5 minutes in all
_ROLE_NOT_READY: Final = "Role validation failed"
_READY: Final = "READY"


def arn_name(arn: str) -> str:
    """`arn:aws:iam::<account>:role/cordin/dev/agents/r1` -> `r1`. Drift findings reach
    every viewer of the agent, and ARNs name Cordin's AWS account (Task 10d)."""
    return arn.rsplit("/", 1)[-1].rsplit(":", 1)[-1]


class BuildError(Exception):
    """AgentCore reported a failed build. The message is AWS's reason."""


@dataclass(frozen=True, slots=True)
class BuilderConfig:
    region: str
    account: str
    stage: str
    harness_prefix: str  # cordin_<stage>_
    role_path: str  # /cordin/<stage>/agents/
    boundary_arn: str
    discovery_url: str
    member_client_id: str
    poll_seconds: float = 10.0
    timeout_seconds: float = 20 * 60
    role_retry_seconds: float = 15.0


class AgentCoreBuilder:
    name = NAME

    def __init__(
        self,
        config: BuilderConfig,
        *,
        control: Any,
        iam: Any,
        logs: Any,
        bedrock: Any,
        tools: AgentCoreTools | None = None,
        user_tools: AgentCoreUserTools | None = None,
        tool_hook_arn: str | None = None,
        tool_rules: ToolRulesStore | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._c = config
        self._control = control
        self._iam = iam
        self._logs = logs
        self._bedrock = bedrock
        self._tools = tools  # the shared tool gateway, if deployed (Task 10)
        self._user_tools = user_tools  # the per-user tool gateway, if deployed (Task 10b)
        self._hook_arn = tool_hook_arn  # the built-in tools hook, if deployed (Task 11)
        self._rules = tool_rules
        self._sleep = sleep
        self._monotonic = monotonic

    # ------------------------------------------------------------------ build

    def build(
        self,
        deployment: Deployment,
        version: AgentVersion,
        retained_models: frozenset[str],
        heartbeat: Heartbeat,
        *,
        retained_user_tools: bool = False,
        retained_builtins: frozenset[BuiltinTool] = frozenset(),
    ) -> tuple[Manifest, HarnessRecord | None]:
        name = harness_name(self._c.harness_prefix, deployment.agent_id)  # the agent's name
        this = deployment_harness_name(name, deployment.id)
        role_name = self._role_name(name)
        models = frozenset({version.spec.model.model_id}) | retained_models
        shared = [t for t in version.tools if t.gateway == "tools"]
        own = [t for t in version.tools if t.gateway == "user"]
        if shared and self._tools is None:
            raise BuildError("this version uses connectors, but no tool gateway is configured")
        if own and self._user_tools is None:
            raise BuildError(
                "this version uses GitHub or other catalog connectors, but no "
                "per-user tool gateway is configured"
            )
        gateway_arn = self._tools.gateway_arn if self._tools is not None else None
        # The token exchange only for agents whose new or retained versions need it.
        user_gateway = (
            self._user_tools.gateway
            if self._user_tools is not None and (own or retained_user_tools)
            else None
        )
        builtins = version.builtin_tools
        if builtins and (self._hook_arn is None or self._rules is None):
            raise BuildError("this version uses built-in tools, but no tool hook is configured")
        # The hook and Code Interpreter grants stay while a retained version uses them.
        kept = builtins | retained_builtins
        self._check_user_targets(own)
        role_arn = self._ensure_role(
            role_name,
            harness_family(name),
            models,
            deployment,
            gateway_arn,
            user_gateway,
            tool_hook_arn=self._hook_arn if kept else None,
            code_interpreter=BuiltinTool.CODE_INTERPRETER in kept,
        )
        # Rules exist before the harness version whose hook names them.
        rules = ToolRules.of(builtins) if builtins else None
        if rules is not None and self._rules is not None:
            self._rules.put(rules)
        # The policy exists before the harness version that relies on it (ADR-0004a).
        policy: tuple[str, str] | None = None
        if shared and self._tools is not None:
            policy = self._put_tool_policy(name, role_name, version, shared, deployment)
        ctx = HarnessContext(
            harness_name=this,
            role_arn=role_arn,
            discovery_url=self._c.discovery_url,
            member_client_id=self._c.member_client_id,
            workspace_id=deployment.tenant_id,
            tags={
                "project": "cordin-ai",
                "stage": self._c.stage,
                "workspace": deployment.tenant_id,
                "agent": deployment.agent_id,
            },
            gateway_arn=gateway_arn,
            user_gateway=self._user_tools.gateway if self._user_tools is not None else None,
            tool_hook_arn=self._hook_arn,
        )
        request = create_request(version.spec, ctx, version.tools)
        found = self._find_harness(this)  # an interrupted build of this deployment made it
        if found is not None and found["status"] == "CREATE_FAILED":
            self._delete_harness(found["harnessId"], heartbeat)
            found = None
        if found is None:
            result = self._create(request, deployment, heartbeat)
        else:
            result = self._wait_harness(found["harnessId"], heartbeat)
        self._set_log_retention(f"harness_{this}-")
        record = HarnessRecord(harness_name=name, role_name=role_name, role_arn=role_arn)
        manifest = base_manifest(self.name, version).model_copy(
            update={
                "harness_id": str(result["harnessId"]),
                "harness_arn": str(result["arn"]),
                "harness_version": str(result["harnessVersion"]),
                "endpoint": DEFAULT_ENDPOINT,
                "member_sign_in": version.uses_user_tools,
                "request_sha256": request_sha256(request),
                "model_lifecycle": self._model_lifecycle(version.spec.model.model_id),
                "execution_role_arn": role_arn,
                "gateway_arn": gateway_arn if shared else None,
                "user_gateway_arn": (
                    self._user_tools.gateway.gateway_arn
                    if own and self._user_tools is not None
                    else None
                ),
                "tool_policy_id": policy[0] if policy else None,
                "tool_policy_sha256": policy[1] if policy else None,
                "tool_rules_name": rules.name if rules is not None else None,
            }
        )
        return manifest, record

    def _check_user_targets(self, tools: Sequence[PinnedTool]) -> None:
        if not tools or self._user_tools is None:
            return
        for tool in tools:
            target = self._user_tools.target(tool.target_id)
            if target is None or target.get("status") != _READY:
                raise BuildError(f"catalog connector {tool.connector_id} is not available")

    def _put_tool_policy(
        self,
        name: str,
        role_name: str,
        version: AgentVersion,
        tools: Sequence[PinnedTool],
        deployment: Deployment,
    ) -> tuple[str, str]:
        """The version's Cedar policy for its shared-credential connectors, after
        checking that every pinned target is still there and ready. Returns the policy
        ID and the statement's hash."""
        if self._tools is None:
            raise BuildError("no tool gateway is configured")
        for tool in tools:
            target = self._tools.target(tool.target_id)
            if target is None or target.get("status") != _READY:
                raise BuildError(
                    f"connector {tool.connector_id} revision {tool.revision} is not available"
                )
        statement = tool_policy_statement(
            principal_arn=assumed_role_arn(self._c.account, role_name),
            gateway_arn=self._tools.gateway_arn,
            tools=tools,
        )
        policy_id = self._tools.put_policy(
            tool_policy_name(name, version.number),
            statement,
            f"Tools of version {version.number} of Cordin agent {deployment.agent_id}",
            client_token(deployment.id, "policy"),
        )
        return policy_id, statement_sha256(statement)

    def _create(
        self, request: dict[str, Any], deployment: Deployment, heartbeat: Heartbeat
    ) -> dict[str, Any]:
        """A role that IAM has not propagated yet is reported either at once, as a
        ValidationException from CreateHarness (Task 9 live run), or later, as a
        CREATE_FAILED harness (R3). Both get the same bounded retry."""
        for attempt in range(1, _ROLE_RETRIES + 1):
            last = attempt == _ROLE_RETRIES
            token = client_token(deployment.id, f"create-{attempt}")
            try:
                made = self._control.create_harness(**request, clientToken=token)["harness"]
            except ClientError as exc:
                error = exc.response.get("Error", {})
                if (
                    error.get("Code") != "ValidationException"
                    or _ROLE_NOT_READY not in str(error.get("Message", ""))
                    or last
                ):
                    raise
                logger.info("new role not usable yet; retrying", extra={"attempt": attempt})
                self._sleep(self._c.role_retry_seconds * attempt)
                continue
            try:
                return self._wait_harness(made["harnessId"], heartbeat)
            except BuildError as exc:
                if _ROLE_NOT_READY not in str(exc) or last:
                    # A failed harness would only use up the account's quota.
                    self._start_delete(
                        {"harnessId": made["harnessId"], "harnessName": request["harnessName"]}
                    )
                    raise
                logger.info("new role not usable yet; retrying", extra={"attempt": attempt})
                self._delete_harness(made["harnessId"], heartbeat)
                self._sleep(self._c.role_retry_seconds * attempt)
        raise AssertionError("unreachable")

    # ------------------------------------------------------------------ promote

    def promote(self, deployment: Deployment, heartbeat: Heartbeat) -> Manifest:
        """Check that the harness is still what was built and approved. Nothing changes
        in AWS: its DEFAULT endpoint has served this version since the build."""
        manifest = deployment.manifest
        if manifest is None or manifest.harness_id is None:
            raise BuildError("deployment has no harness to promote")
        found = self._get_harness(manifest.harness_id)
        if found is None:
            raise BuildError("the harness was deleted after it was built")
        as_built = str(found["harnessVersion"]) == manifest.harness_version
        if str(found["status"]) != _READY or not as_built:
            raise BuildError("the harness was changed after it was built")
        self._set_log_retention(f"harness_{found['harnessName']}-")
        return manifest

    def _role_name(self, name: str) -> str:
        return f"cordin-{self._c.stage}-agent-{name.removeprefix(self._c.harness_prefix)}"

    def record_for(self, agent_id: str) -> HarnessRecord:
        name = harness_name(self._c.harness_prefix, agent_id)
        role_name = self._role_name(name)
        return HarnessRecord(
            harness_name=name,
            role_name=role_name,
            role_arn=f"arn:aws:iam::{self._c.account}:role{self._c.role_path}{role_name}",
        )

    def retain_logs(self, manifest: Manifest) -> None:
        """A harness's log group appears at its first run, which may be after the
        build set retention (Task 14: the test cases are that first run)."""
        if manifest.harness_id is not None:
            self._set_log_retention(f"harness_{manifest.harness_id.rsplit('-', 1)[0]}-")

    # ------------------------------------------------------------------ release

    def release(
        self,
        harness: HarnessRecord | None,
        retained: Callable[[], Retained],
        heartbeat: Heartbeat,
    ) -> None:
        """Delete the tool policies and harnesses that no retained deployment uses.
        Deleting a harness takes minutes and is not waited for."""
        if harness is None:
            return
        prefix = f"{harness.harness_name}_v"
        policies = self._tools.policies_named(prefix) if self._tools is not None else []
        harnesses = self._agent_harnesses(harness.harness_name)
        keep = retained()  # after listing, so a deployment started meanwhile counts
        for found in policies:
            number = str(found["name"]).removeprefix(prefix)
            if self._tools is None or (number.isdigit() and int(number) in keep.versions):
                continue
            heartbeat()
            self._tools.delete_policy(str(found["policyId"]))
            logger.info("deleted tool policy", extra={"policy": found["name"]})
        names = {deployment_harness_name(harness.harness_name, d) for d in keep.deployments}
        for found in harnesses:
            if found["harnessName"] not in names:
                heartbeat()
                self._start_delete(found)

    # ------------------------------------------------------------------ drift

    def drift(
        self, harness: HarnessRecord | None, deployed: Sequence[DeployedVersion]
    ) -> list[DriftFinding]:
        """D1: harnesses, pinned targets and tool policies as they are in AWS now,
        against the manifests. D3: a live model that is no longer active."""
        findings: list[DriftFinding] = []
        if harness is None:
            return findings
        for deployment, version in deployed:
            manifest = deployment.manifest
            if manifest is None or manifest.builder != NAME or manifest.harness_version is None:
                continue

            def found(
                resource: str,
                expected: str,
                actual: str,
                fixed_by_publishing: bool = False,
                deployment_id: str = deployment.id,
            ) -> None:
                findings.append(
                    DriftFinding(
                        drift_class=DriftClass.OUT_OF_BAND,
                        deployment_id=deployment_id,
                        resource=resource,
                        expected=expected,
                        actual=actual,
                        fixed_by_publishing=fixed_by_publishing,
                    )
                )

            replaced = partial(found, fixed_by_publishing=True)  # a new harness fixes it
            self._harness_drift(manifest, version, replaced, found)
            for tool in version.tools:
                self._target_drift(tool, found)
            if manifest.tool_policy_id is not None:
                self._policy_drift(manifest, found)
            if deployment.state is DeploymentState.LIVE:
                status = self._model_lifecycle(manifest.model_id)
                if status is not None and status != "ACTIVE":
                    findings.append(
                        DriftFinding(
                            drift_class=DriftClass.MODEL_LIFECYCLE,
                            deployment_id=deployment.id,
                            resource=f"model {manifest.model_id}",
                            expected="ACTIVE",
                            actual=status,
                        )
                    )
        return findings

    def _harness_drift(
        self,
        manifest: Manifest,
        version: AgentVersion,
        replaced: Callable[[str, str, str], None],
        found: Callable[[str, str, str], None],
    ) -> None:
        """The deployment's harness was created once and never updated, so any new
        version of it was made outside Cordin, and DEFAULT already serves it."""
        if manifest.harness_id is None:
            return
        got = self._get_harness(manifest.harness_id)
        if got is None:
            replaced("harness", "present", "missing")
            return
        if str(got.get("status")) != _READY:
            replaced("harness", _READY, str(got.get("status")))
        if str(got.get("harnessVersion")) != manifest.harness_version:
            replaced(
                "harness",
                f"version {manifest.harness_version}",
                f"version {got.get('harnessVersion')}",
            )
        resource = f"harness version {manifest.harness_version}"
        if (
            manifest.execution_role_arn
            and got.get("executionRoleArn") != manifest.execution_role_arn
        ):
            replaced(
                f"{resource} role",
                arn_name(manifest.execution_role_arn),
                arn_name(str(got.get("executionRoleArn"))),
            )
        expected_tools = allowed_tools(version.tools, version.spec.builtin_tools)
        actual_tools = sorted(str(t) for t in got.get("allowedTools") or [])
        if actual_tools != expected_tools:
            replaced(f"{resource} allowed tools", ",".join(expected_tools), ",".join(actual_tools))
        gateways = sorted(
            str(t.get("config", {}).get("agentCoreGateway", {}).get("gatewayArn"))
            for t in got.get("tools") or []
            if t.get("type") == "agentcore_gateway"
        )
        expected_gateways = sorted(
            g for g in (manifest.gateway_arn, manifest.user_gateway_arn) if g is not None
        )
        if gateways != expected_gateways:
            replaced(
                f"{resource} tools",
                ",".join(map(arn_name, expected_gateways)),
                ",".join(map(arn_name, gateways)),
            )
        # Task 11: the version's hook, and the rules it names, unchanged.
        expected_hooks = [manifest.tool_rules_name] if manifest.tool_rules_name else []
        hooks = sorted(
            str(entry.get("name")) for h in got.get("hooks") or [] for entry in h.values()
        )
        if hooks != expected_hooks:
            replaced(
                f"{resource} hooks", ",".join(expected_hooks) or "none", ",".join(hooks) or "none"
            )
        if manifest.tool_rules_name and self._rules is not None:
            stored = self._rules.get(manifest.tool_rules_name)
            if stored is None:
                found(f"tool rules {manifest.tool_rules_name}", "present", "missing")
            elif stored.name != manifest.tool_rules_name:
                found(f"tool rules {manifest.tool_rules_name}", "unchanged", "changed")

    def _target_drift(self, tool: PinnedTool, found: Callable[[str, str, str], None]) -> None:
        backend = self._tools if tool.gateway == "tools" else self._user_tools
        if backend is None:
            found(f"target {tool.target_name}", "present", "no tool gateway configured")
            return
        resource = f"target {tool.target_name}"
        target = backend.target(tool.target_id)
        if target is None:
            found(resource, "present", "missing")
            return
        if target.get("status") != _READY:
            found(resource, _READY, str(target.get("status")))
        mcp = target.get("targetConfiguration", {}).get("mcp", {})
        if "lambda" in mcp and tool.gateway == "tools" and self._tools is not None:
            # A web connector (Task 11b): the fetch Lambda, its tool and its hosts.
            payload = self._tools.web_definition_of(tool.target_name, target)
        elif "connector" in mcp and tool.gateway == "tools" and self._tools is not None:
            payload = self._tools.knowledge_definition_of(tool.connector_id, target)
        else:
            payload = mcp.get("openApiSchema", {}).get("inlinePayload")
        if not isinstance(payload, str) or schema_sha256(payload) != tool.schema_sha256:
            found(f"{resource} schema", tool.schema_sha256[:12], "changed")

    def _policy_drift(self, manifest: Manifest, found: Callable[[str, str, str], None]) -> None:
        if self._tools is None or manifest.tool_policy_id is None:
            return
        resource = f"tool policy {manifest.tool_policy_id}"
        policy = self._tools.policy(manifest.tool_policy_id)
        if policy is None:
            found(resource, "present", "missing")
            return
        statement = policy.get("definition", {}).get("cedar", {}).get("statement")
        if not isinstance(statement, str) or statement_sha256(statement) != (
            manifest.tool_policy_sha256
        ):
            found(f"{resource} statement", str(manifest.tool_policy_sha256)[:12], "changed")
        if policy.get("status") != "ACTIVE":
            found(resource, "ACTIVE", str(policy.get("status")))

    # ------------------------------------------------------------------ cleanup

    def cleanup(self, harness: HarnessRecord, heartbeat: Heartbeat) -> None:
        self.release(harness, Retained, heartbeat)  # nothing is retained; policies first

        def gone() -> bool:
            left = self._agent_harnesses(harness.harness_name)
            for found in left:
                self._start_delete(found)
            return not left

        self._poll(gone, heartbeat, "harnesses deleted")
        self._delete_role(harness.role_name)
        for group in self._log_groups(f"harness_{harness_family(harness.harness_name)}"):
            self._logs.delete_log_group(logGroupName=group["logGroupName"])

    # ------------------------------------------------------------------ IAM

    def _delete_role(self, role_name: str) -> None:
        """Look first: a build can fail before making the role, and IAM refuses a
        delete of a role that does not exist, since it has no path to match."""
        try:
            self._iam.get_role(RoleName=role_name)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise
            return
        try:
            self._iam.delete_role_policy(RoleName=role_name, PolicyName=_ROLE_POLICY_NAME)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise
        try:
            self._iam.delete_role(RoleName=role_name)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise

    def _ensure_role(
        self,
        role_name: str,
        family: str,
        models: frozenset[str],
        deployment: Deployment,
        gateway_arn: str | None,
        user_gateway: UserGateway | None,
        *,
        tool_hook_arn: str | None = None,
        code_interpreter: bool = False,
    ) -> str:
        trust = json.dumps(trust_policy(region=self._c.region, account=self._c.account))
        try:
            arn = str(self._iam.get_role(RoleName=role_name)["Role"]["Arn"])
            self._iam.update_assume_role_policy(RoleName=role_name, PolicyDocument=trust)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise
            arn = str(
                self._iam.create_role(
                    Path=self._c.role_path,
                    RoleName=role_name,
                    AssumeRolePolicyDocument=trust,
                    PermissionsBoundary=self._c.boundary_arn,
                    Description=f"Execution role of Cordin agent {deployment.agent_id}",
                    Tags=[
                        {"Key": "project", "Value": "cordin-ai"},
                        {"Key": "stage", "Value": self._c.stage},
                        {"Key": "agent", "Value": deployment.agent_id},
                    ],
                )["Role"]["Arn"]
            )
        policy = role_policy(
            region=self._c.region,
            account=self._c.account,
            model_ids=sorted(models),
            harness_family=family,
            gateway_arn=gateway_arn,
            user_gateway=user_gateway,
            tool_hook_arn=tool_hook_arn,
            code_interpreter=code_interpreter,
        )
        self._iam.put_role_policy(
            RoleName=role_name, PolicyName=_ROLE_POLICY_NAME, PolicyDocument=json.dumps(policy)
        )
        return arn

    # ------------------------------------------------------------------ harness helpers

    def _list_harnesses(self) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            page = self._control.list_harnesses(**({"nextToken": token} if token else {}))
            yield from page.get("harnesses", [])
            token = page.get("nextToken")
            if not token:
                return

    def _agent_harnesses(self, agent_name: str) -> list[dict[str, Any]]:
        family = harness_family(agent_name)
        return [h for h in self._list_harnesses() if str(h["harnessName"]).startswith(family)]

    def _find_harness(self, name: str) -> dict[str, Any] | None:
        for h in self._list_harnesses():
            if h["harnessName"] == name:
                return self._get_harness(h["harnessId"])
        return None

    def _start_delete(self, found: dict[str, Any]) -> None:
        """Ask for a harness to be deleted. One still being created or deleted is left
        for a later call."""
        if str(found.get("status")) == "DELETING":
            return
        try:
            self._control.delete_harness(harnessId=found["harnessId"])
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code not in ("ResourceNotFoundException", "ConflictException"):
                raise
            return
        logger.info("deleting harness", extra={"harness": found["harnessName"]})

    def _get_harness(self, harness_id: str) -> dict[str, Any] | None:
        try:
            return dict(self._control.get_harness(harnessId=harness_id)["harness"])
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ResourceNotFoundException":
                return None
            raise

    def _wait_harness(self, harness_id: str, heartbeat: Heartbeat) -> dict[str, Any]:
        result: dict[str, Any] = {}

        def ready() -> bool:
            nonlocal result
            found = self._get_harness(harness_id)
            if found is None:
                raise BuildError(f"harness {harness_id} disappeared")
            result = found
            if str(found["status"]).endswith("FAILED"):
                raise BuildError(str(found.get("failureReason") or found["status"]))
            return str(found["status"]) == _READY

        self._poll(ready, heartbeat, "harness ready")
        return result

    def _delete_harness(self, harness_id: str, heartbeat: Heartbeat) -> None:
        try:
            self._control.delete_harness(harnessId=harness_id)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
        self._poll(lambda: self._get_harness(harness_id) is None, heartbeat, "harness deleted")

    def _poll(self, done: Callable[[], bool], heartbeat: Heartbeat, what: str) -> None:
        deadline = self._monotonic() + self._c.timeout_seconds
        while not done():
            if self._monotonic() > deadline:
                raise BuildError(f"timed out waiting for {what}")
            heartbeat()
            self._sleep(self._c.poll_seconds)

    # ------------------------------------------------------------------ logs and models

    def _log_groups(self, start: str) -> list[dict[str, Any]]:
        """Runtime log groups whose names start with `start` (`harness_...`)."""
        prefix = f"/aws/bedrock-agentcore/runtimes/{start}"
        groups: list[dict[str, Any]] = []
        for page in self._logs.get_paginator("describe_log_groups").paginate(
            logGroupNamePrefix=prefix
        ):
            groups += page["logGroups"]
        return groups

    def _set_log_retention(self, start: str) -> None:
        for group in self._log_groups(start):
            if group.get("retentionInDays") != LOG_RETENTION_DAYS:
                self._logs.put_retention_policy(
                    logGroupName=group["logGroupName"], retentionInDays=LOG_RETENTION_DAYS
                )

    def _model_lifecycle(self, model_id: str) -> str | None:
        """D3 drift input (ADR-0005). Not knowing it does not stop a publish."""
        try:
            details = self._bedrock.get_foundation_model(
                modelIdentifier=foundation_model_id(model_id)
            )["modelDetails"]
        except ClientError as exc:
            logger.warning(
                "model lifecycle unavailable",
                extra={"model_id": model_id, "error": exc.response["Error"]["Code"]},
            )
            return None
        status = details.get("modelLifecycle", {}).get("status")
        return str(status) if status else None
