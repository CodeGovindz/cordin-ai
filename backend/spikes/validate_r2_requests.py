"""Offline: R2 requests pass botocore's parameter validation. No AWS call is made."""

from typing import Any

import botocore.session
from botocore.validate import ParamValidator

import r2_identity as r

ACCOUNT = "123456789012"  # documentation example account
POOL = "us-east-1_abc"

REQUESTS: list[tuple[str, str, dict[str, Any]]] = [
    (
        "cognito-idp",
        "CreateUserPool",
        {
            "PoolName": "x",
            "UserPoolTier": "ESSENTIALS",
            "UsernameAttributes": ["email"],
            "AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True},
            "DeletionProtection": "INACTIVE",
            "UserPoolTags": r.TAGS,
        },
    ),
    (
        "cognito-idp",
        "CreateUserPoolDomain",
        {"Domain": "cordin-r2-abcd1234", "UserPoolId": POOL, "ManagedLoginVersion": 1},
    ),
    (
        "cognito-idp",
        "CreateUserPoolClient",
        {
            "UserPoolId": POOL,
            "ClientName": "c",
            "GenerateSecret": True,
            "ExplicitAuthFlows": ["ALLOW_ADMIN_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
            "AccessTokenValidity": 5,
            "IdTokenValidity": 5,
            "RefreshTokenValidity": 1,
            "TokenValidityUnits": {
                "AccessToken": "minutes",
                "IdToken": "minutes",
                "RefreshToken": "days",
            },
            "PreventUserExistenceErrors": "ENABLED",
            "EnableTokenRevocation": True,
            "AllowedOAuthFlows": ["code"],
            "AllowedOAuthFlowsUserPoolClient": True,
            "AllowedOAuthScopes": ["openid", "email", "profile"],
            "CallbackURLs": [r.LOCAL_CALLBACK],
            "SupportedIdentityProviders": ["COGNITO"],
        },
    ),
    (
        "bedrock-agentcore-control",
        "CreateHarness",
        {
            "harnessName": r.HARNESS,
            "executionRoleArn": f"arn:aws:iam::{ACCOUNT}:role/x",
            "model": {"bedrockModelConfig": {"modelId": r.MODEL, "maxTokens": 500}},
            "systemPrompt": [{"text": "x"}],
            "tools": [
                {
                    "type": "inline_function",
                    "name": "noop",
                    "config": {
                        "inlineFunction": {
                            "description": "d",
                            "inputSchema": {"type": "object", "properties": {}},
                        }
                    },
                }
            ],
            "allowedTools": ["@noop"],
            "memory": {"disabled": {}},
            "authorizerConfiguration": {
                "customJWTAuthorizer": {
                    "discoveryUrl": f"https://cognito-idp.us-east-1.amazonaws.com/{POOL}/.well-known/openid-configuration",
                    "allowedClients": ["abc"],
                }
            },
            "environment": {
                "agentCoreRuntimeEnvironment": {
                    "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 60, "maxLifetime": 900},
                    "networkConfiguration": {"networkMode": "PUBLIC"},
                }
            },
            "tags": r.TAGS,
            **r.LIMITS,
        },
    ),
    (
        "bedrock-agentcore",
        "InvokeAgentRuntimeCommand",
        {
            "agentRuntimeArn": f"arn:aws:bedrock-agentcore:us-east-1:{ACCOUNT}:harness/x",
            "runtimeSessionId": "r2-" + "a" * 36,
            "body": {"command": "echo cordin-probe", "timeout": 10},
        },
    ),
]


def main() -> None:
    session = botocore.session.get_session()
    validator = ParamValidator()
    failures = 0
    for service, operation, params in REQUESTS:
        shape = session.get_service_model(service).operation_model(operation).input_shape
        report = validator.validate(params, shape)
        if report.has_errors():
            failures += 1
            print(f"FAIL {operation}:\n{report.generate_report()}")
        else:
            print(f"ok   {operation}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
