"""Compile an agent version into AgentCore Harness requests (Task 9, ADR-0009).

Pure functions: the same version and context always give the same request, so the
manifest can record a hash of exactly what was sent (ADR-0005 decision 4). Rules:

- `allowedTools` is always sent, `[]` for agents without tools. Omitting it gives the
  agent the default built-in set, which includes `shell` (Task 8 F32).
- Limits are always explicit (`maxIterations`, `maxTokens`, `timeoutSeconds`), never
  service defaults (75 iterations, 3600 s).
- Harness memory is always off; Cordin keeps conversations itself (ADR-0014).
- Sign-in (ADR-0016): an agent with per-user connectors takes the member's token and
  requires its `cordin_workspace` claim. Every other agent has no JWT authorizer, so
  only AWS sign-in (SigV4) reaches it.
- Sessions idle out after 60 s; the runner also stops each one (ADR-0008).
- Only typed model parameters are sent; never `additionalParams` (ADR-0002a).
- Tools (Task 10, ADR-0004a): one `agentcore_gateway` entry for the shared gateway,
  signed with the agent's own role, and one exact selector per pinned operation. The
  version's Cedar policy permits exactly the same operations for that role, so the
  selectors and the policy each deny what the other would miss.
- Built-in tools (Task 11, ADR-0011): exact selectors, a Code Interpreter tool entry,
  and one `before_tool_call` hook named after the version's rules. `hooks` is always
  sent, `[]` without built-ins, so a new version never keeps an older version's hook.
"""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from cordin.domain.agents import AgentSpec
from cordin.domain.builtins import (
    CODE_INTERPRETER_TOOL_NAME,
    BuiltinTool,
    ToolRules,
    builtin_selectors,
)
from cordin.domain.catalog import USER_GATEWAY_TOOL_NAME
from cordin.domain.connectors import GATEWAY_TOOL_NAME
from cordin.domain.lifecycle import PinnedTool

IDLE_SESSION_SECONDS: Final = 60
MAX_SESSION_SECONDS: Final = 960  # longest run (900 s) plus room to stop it
# The access token claim naming the workspace it was issued for (the pre token
# generation trigger adds it; lambda/pre_token).
WORKSPACE_CLAIM: Final = "cordin_workspace"
_AGENT_HEX_RE: Final = re.compile(r"^agt_([0-9a-f]{32})$")


def harness_name(prefix: str, agent_id: str) -> str:
    """`cordin_dev_` + the first 24 hex of the agent ID: 35 characters, within the
    harness name limit of 40. 96 bits keep collisions out of reach."""
    match = _AGENT_HEX_RE.fullmatch(agent_id)
    if match is None:
        raise ValueError("not an agent ID")
    name = f"{prefix}{match.group(1)[:24]}"
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,39}", name):
        raise ValueError(f"harness name {name!r} is not valid")
    return name


def harness_family(agent_name: str) -> str:
    """The start of the names of an agent's harnesses: `agent_name` (from
    `harness_name`) without its last 8 hex, then `_`."""
    return f"{agent_name[:-8]}_"


def deployment_harness_name(agent_name: str, deployment_id: str) -> str:
    """One harness per deployment: the family and 8 hex of the deployment ID."""
    return harness_family(agent_name) + deployment_id.removeprefix("dep_")[:8]


def client_token(deployment_id: str, step: str) -> str:
    """Idempotency token for one AWS call of one deployment (33-256 chars, no `_`), so
    a resumed build repeats a call safely instead of starting a second one."""
    return f"{deployment_id.replace('_', '-')}-{step}"


@dataclass(frozen=True, slots=True)
class HarnessContext:
    """Everything a request needs besides the agent version."""

    harness_name: str
    role_arn: str
    discovery_url: str
    member_client_id: str  # the app client of members' tokens
    workspace_id: str
    tags: dict[str, str] = field(default_factory=dict)
    gateway_arn: str | None = None  # the shared tool gateway; needed only with tools
    user_gateway: "UserGateway | None" = None  # needed only with catalog connectors
    tool_hook_arn: str | None = None  # the before_tool_call Lambda; needed with built-ins


ACCESS_TOKEN_TYPE: Final = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105


@dataclass(frozen=True, slots=True)
class UserGateway:
    """The per-user tool gateway and how a harness reaches it as the running member:
    Cognito token exchange through one AgentCore credential provider (ADR-0003
    decision 4). `scope` and `audience` are the gateway resource server's."""

    gateway_arn: str
    exchange_provider_arn: str
    exchange_secret_arn: str
    scope: str = "cordin-gateway/invoke"
    audience: str = "cordin-gateway"


def tool_selectors(tools: Sequence[PinnedTool]) -> list[str]:
    """`@<gateway>/<target>___<operation>` for each pinned operation, sorted. The
    gateway is `tools` (shared credentials) or `user` (catalog connectors)."""
    return sorted(f"@{t.gateway}/{a}" for t in tools for a in t.actions)


HOOK_TIMEOUT_SECONDS: Final = 10


def tool_hooks(builtins: Sequence[BuiltinTool], ctx: HarnessContext) -> list[dict[str, Any]]:
    """The version's `before_tool_call` hook, or none without built-in tools. A hook that
    fails, times out or answers badly denies the call (`failureMode: deny`)."""
    if not builtins:
        return []
    if ctx.tool_hook_arn is None:
        raise ValueError("an agent with built-in tools needs the tool hook")
    return [
        {
            "beforeToolCall": {
                "name": ToolRules.of(builtins).name,
                "target": {
                    "lambda": {
                        "arn": ctx.tool_hook_arn,
                        "timeoutSeconds": HOOK_TIMEOUT_SECONDS,
                        "failureMode": "deny",
                    }
                },
            }
        }
    ]


def allowed_tools(tools: Sequence[PinnedTool], builtins: Sequence[BuiltinTool]) -> list[str]:
    return sorted(tool_selectors(tools) + builtin_selectors(builtins))


def _tool_fields(
    tools: Sequence[PinnedTool], ctx: HarnessContext, builtins: Sequence[BuiltinTool] = ()
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    if any(t.gateway == GATEWAY_TOOL_NAME for t in tools):
        if ctx.gateway_arn is None:
            raise ValueError("an agent with connectors needs the tool gateway")
        entries.append(
            {
                "type": "agentcore_gateway",
                "name": GATEWAY_TOOL_NAME,
                "config": {
                    "agentCoreGateway": {
                        "gatewayArn": ctx.gateway_arn,
                        "outboundAuth": {"awsIam": {}},
                    }
                },
            }
        )
    if any(t.gateway == USER_GATEWAY_TOOL_NAME for t in tools):
        user = ctx.user_gateway
        if user is None:
            raise ValueError("an agent with catalog connectors needs the per-user gateway")
        entries.append(
            {
                "type": "agentcore_gateway",
                "name": USER_GATEWAY_TOOL_NAME,
                "config": {
                    "agentCoreGateway": {
                        "gatewayArn": user.gateway_arn,
                        "outboundAuth": {
                            "oauth": {
                                "providerArn": user.exchange_provider_arn,
                                "scopes": [user.scope],
                                "grantType": "TOKEN_EXCHANGE",
                                "customParameters": {
                                    "subject_token_type": ACCESS_TOKEN_TYPE,
                                    "audience": user.audience,
                                },
                            }
                        },
                    }
                },
            }
        )
    if BuiltinTool.CODE_INTERPRETER in builtins:
        # The AWS-managed interpreter (no `codeInterpreterArn`): no internet, no role (F74).
        entries.append(
            {
                "type": "agentcore_code_interpreter",
                "name": CODE_INTERPRETER_TOOL_NAME,
                "config": {"agentCoreCodeInterpreter": {}},
            }
        )
    return {
        "tools": entries,
        "allowedTools": allowed_tools(tools, builtins),
        "hooks": tool_hooks(builtins, ctx),
    }


def _common(spec: AgentSpec, ctx: HarnessContext, tools: Sequence[PinnedTool]) -> dict[str, Any]:
    model: dict[str, Any] = {
        "modelId": spec.model.model_id,
        "maxTokens": spec.model.inference.max_tokens,
    }
    if spec.model.inference.temperature is not None:
        model["temperature"] = spec.model.inference.temperature
    if spec.model.inference.top_p is not None:
        model["topP"] = spec.model.inference.top_p
    if spec.model.provider != "bedrock":
        raise NotImplementedError(f"no harness mapping for provider {spec.model.provider}")
    return {
        "executionRoleArn": ctx.role_arn,
        "model": {"bedrockModelConfig": model},
        "systemPrompt": [{"text": spec.instructions}],
        **_tool_fields(tools, ctx, spec.builtin_tools),
        "maxIterations": spec.limits.max_iterations,
        "maxTokens": spec.limits.max_tokens_per_run,
        "timeoutSeconds": spec.limits.timeout_seconds,
        "environment": {
            "agentCoreRuntimeEnvironment": {
                "lifecycleConfiguration": {
                    "idleRuntimeSessionTimeout": IDLE_SESSION_SECONDS,
                    "maxLifetime": MAX_SESSION_SECONDS,
                },
                "networkConfiguration": {"networkMode": "PUBLIC"},
            }
        },
    }


def _authorizer(ctx: HarnessContext) -> dict[str, Any]:
    """Members' tokens issued for this workspace only (Task 15 F116)."""
    return {
        "customJWTAuthorizer": {
            "discoveryUrl": ctx.discovery_url,
            "allowedClients": [ctx.member_client_id],
            "customClaims": [
                {
                    "inboundTokenClaimName": WORKSPACE_CLAIM,
                    "inboundTokenClaimValueType": "STRING",
                    "authorizingClaimMatchValue": {
                        "claimMatchOperator": "EQUALS",
                        "claimMatchValue": {"matchValueString": ctx.workspace_id},
                    },
                }
            ],
        }
    }


def create_request(
    spec: AgentSpec, ctx: HarnessContext, tools: Sequence[PinnedTool] = ()
) -> dict[str, Any]:
    return {
        "harnessName": ctx.harness_name,
        **_common(spec, ctx, tools),
        "memory": {"disabled": {}},
        **(
            {"authorizerConfiguration": _authorizer(ctx)}
            if any(t.gateway == USER_GATEWAY_TOOL_NAME for t in tools)
            else {}
        ),
        "tags": dict(ctx.tags),
    }


def request_sha256(request: dict[str, Any]) -> str:
    """SHA-256 of the request's canonical JSON, without the idempotency token."""
    body = {k: v for k, v in request.items() if k != "clientToken"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


_PROFILE_PREFIXES: Final = ("us.", "eu.", "apac.", "global.")


def foundation_model_id(model_id: str) -> str:
    """`us.amazon.nova-2-lite-v1:0` (an inference profile) -> `amazon.nova-2-lite-v1:0`."""
    return model_id.split(".", 1)[1] if model_id.startswith(_PROFILE_PREFIXES) else model_id


def role_policy(
    *,
    region: str,
    account: str,
    model_ids: list[str],
    harness_family: str,
    gateway_arn: str | None = None,
    user_gateway: UserGateway | None = None,
    tool_hook_arn: str | None = None,
    code_interpreter: bool = False,
) -> dict[str, Any]:
    """The agent's own execution role policy: the models of its retained versions (they
    share the role), its own logs and workload token, and calls to the shared tool
    gateway when one is configured. The gateway's Cedar policies decide which tools the
    role may see and call; without a policy for this role it gets none (ADR-0004a).
    `user_gateway` adds the token exchange, only for agents whose new or retained
    versions use catalog connectors (Task 10b). `tool_hook_arn` and `code_interpreter`
    are set when new or retained versions use built-in tools (Task 11). The permissions
    boundary (AgentsStack) caps everything in any case."""
    if not model_ids:
        raise ValueError("an execution role needs at least one model")
    models = sorted(
        {f"arn:aws:bedrock:{region}:{account}:inference-profile/{m}" for m in model_ids}
        | {f"arn:aws:bedrock:*::foundation-model/{foundation_model_id(m)}" for m in model_ids}
    )
    runtimes = "/aws/bedrock-agentcore/runtimes"
    logs = f"arn:aws:logs:{region}:{account}:log-group:{runtimes}/harness_{harness_family}*"
    agentcore = f"arn:aws:bedrock-agentcore:{region}:{account}"
    directory = f"{agentcore}:workload-identity-directory/default"
    gateway: list[dict[str, Any]] = []
    if gateway_arn is not None:
        gateway.append(
            {
                "Sid": "ToolGateway",
                "Effect": "Allow",
                "Action": "bedrock-agentcore:InvokeGateway",
                "Resource": gateway_arn,
            }
        )
    if user_gateway is not None:
        # The harness gets the running member's exchanged token through this provider
        # (ADR-0003 decision 4), and the provider's client secret with it. Nothing else
        # in the token vault.
        gateway += [
            {
                "Sid": "TokenExchange",
                "Effect": "Allow",
                "Action": "bedrock-agentcore:GetResourceOauth2Token",
                "Resource": [
                    directory,
                    f"{directory}/workload-identity/harness_{harness_family}*",
                    f"{agentcore}:token-vault/default",
                    user_gateway.exchange_provider_arn,
                ],
            },
            {
                "Sid": "TokenExchangeSecret",
                "Effect": "Allow",
                "Action": "secretsmanager:GetSecretValue",
                "Resource": user_gateway.exchange_secret_arn,
            },
        ]
    builtins: list[dict[str, Any]] = []
    if tool_hook_arn is not None:
        builtins.append(
            {
                "Sid": "ToolHook",
                "Effect": "Allow",
                "Action": "lambda:InvokeFunction",
                "Resource": tool_hook_arn,
            }
        )
    if code_interpreter:
        builtins.append(
            {
                "Sid": "ManagedCodeInterpreter",
                "Effect": "Allow",
                "Action": list(CODE_INTERPRETER_ACTIONS),
                "Resource": managed_code_interpreter_arn(region),
            }
        )
    return {
        "Version": "2012-10-17",
        "Statement": [
            *gateway,
            *builtins,
            {
                "Sid": "AgentModels",
                "Effect": "Allow",
                "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                "Resource": models,
            },
            {
                "Sid": "OwnLogs",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:DescribeLogStreams",
                    "logs:PutLogEvents",
                ],
                "Resource": [logs, f"{logs}:log-stream:*"],
            },
            {
                "Sid": "DescribeLogGroups",
                "Effect": "Allow",
                "Action": "logs:DescribeLogGroups",
                "Resource": f"arn:aws:logs:{region}:{account}:log-group:*",
            },
            {
                "Sid": "Traces",
                "Effect": "Allow",
                "Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords"],
                "Resource": "*",
            },
            {
                "Sid": "OwnWorkloadToken",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                "Resource": [
                    directory,
                    f"{directory}/workload-identity/harness_{harness_family}*",
                ],
            },
        ],
    }


CODE_INTERPRETER_ACTIONS: Final = (
    "bedrock-agentcore:StartCodeInterpreterSession",
    "bedrock-agentcore:StopCodeInterpreterSession",
    "bedrock-agentcore:GetCodeInterpreterSession",
    "bedrock-agentcore:ListCodeInterpreterSessions",
    "bedrock-agentcore:InvokeCodeInterpreter",
)


def managed_code_interpreter_arn(region: str) -> str:
    """AWS's own interpreter (`aws.codeinterpreter.v1`), owned by `aws`, not the account."""
    return f"arn:aws:bedrock-agentcore:{region}:aws:code-interpreter/aws.codeinterpreter.v1"


def trust_policy(*, region: str, account: str) -> dict[str, Any]:
    """Only AgentCore in this account may assume the role, from a harness or its managed
    runtime (both source ARNs are used: R3)."""
    arn = f"arn:aws:bedrock-agentcore:{region}:{account}"
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account},
                    "ArnLike": {"aws:SourceArn": [f"{arn}:harness/*", f"{arn}:runtime/*"]},
                },
            }
        ],
    }


# ---------------------------------------------------------------------- Cedar (ADR-0004a)

_CEDAR_SAFE_RE: Final = re.compile(r"^[A-Za-z0-9:/_.\-]+$")
MAX_POLICY_STATEMENT: Final = 10_000  # CreatePolicy limit


def tool_policy_name(harness_name: str, version: int) -> str:
    """One policy per version that has tools: `cordin_dev_<24 hex>_v<n>`, at most 48
    characters (the policy name limit)."""
    name = f"{harness_name}_v{version}"
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", name):
        raise ValueError(f"policy name {name!r} is not valid")
    return name


def assumed_role_arn(account: str, role_name: str) -> str:
    """The Cedar principal for calls signed by a role: the assumed-role ARN without the
    session name or the role's path (the gateway removes the session name)."""
    return f"arn:aws:sts::{account}:assumed-role/{role_name}"


def tool_policy_statement(
    *, principal_arn: str, gateway_arn: str, tools: Sequence[PinnedTool]
) -> str:
    """Permit exactly the version's operations to its agent's role on the shared gateway.
    Every other caller and tool stays denied by default."""
    actions = sorted(a for t in tools for a in t.actions)
    if not actions:
        raise ValueError("a tool policy needs at least one operation")
    for value in (principal_arn, gateway_arn, *actions):
        if not _CEDAR_SAFE_RE.fullmatch(value):  # nothing here may need escaping
            raise ValueError(f"unexpected characters in {value!r}")
    listed = ",\n    ".join(f'AgentCore::Action::"{a}"' for a in actions)
    statement = (
        "permit(\n"
        f'  principal == AgentCore::IamEntity::"{principal_arn}",\n'
        f"  action in [\n    {listed}\n  ],\n"
        f'  resource == AgentCore::Gateway::"{gateway_arn}"\n'
        ");"
    )
    if len(statement) > MAX_POLICY_STATEMENT:
        raise ValueError("the tool policy is longer than AgentCore allows")
    return statement


def block_policy_name(connector_id: str) -> str:
    """`block_<24 hex>`: one kill-switch policy per connector (Task 10c)."""
    name = f"block_{connector_id.removeprefix('con_')}"
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", name):
        raise ValueError(f"policy name {name!r} is not valid")
    return name


def block_policy_statement(*, gateway_arn: str, actions: Sequence[str]) -> str:
    """Forbid these tools to every caller of the gateway. `forbid` wins over every
    `permit`, so this holds for every agent version at once (ADR-0005 decision 3)."""
    if not actions:
        raise ValueError("a block needs at least one operation")
    for value in (gateway_arn, *actions):
        if not _CEDAR_SAFE_RE.fullmatch(value):
            raise ValueError(f"unexpected characters in {value!r}")
    listed = ",\n    ".join(f'AgentCore::Action::"{a}"' for a in sorted(set(actions)))
    statement = (
        "forbid(\n"
        "  principal,\n"
        f"  action in [\n    {listed}\n  ],\n"
        f'  resource == AgentCore::Gateway::"{gateway_arn}"\n'
        ");"
    )
    if len(statement) > MAX_POLICY_STATEMENT:
        raise ValueError("the block policy is longer than AgentCore allows")
    return statement


def statement_sha256(statement: str) -> str:
    return hashlib.sha256(statement.encode()).hexdigest()
