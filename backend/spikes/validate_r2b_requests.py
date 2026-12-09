"""Offline: R2b requests pass botocore validation, and response keys the script reads
exist in the service model. No AWS call is made."""

import json
from typing import Any

import botocore.session
from botocore.validate import ParamValidator

import r2b_consent as r

ACCT = "123456789012"
ARN = f"arn:aws:bedrock-agentcore:us-east-1:{ACCT}"
PROVIDER = f"{ARN}:token-vault/default/oauth2credentialprovider/x"
DISCOVERY = (
    "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_abc/.well-known/openid-configuration"
)

CTL = "bedrock-agentcore-control"
REQUESTS: list[tuple[str, str, dict[str, Any]]] = [
    (
        CTL,
        "CreateOauth2CredentialProvider",
        {
            "name": r.COGNITO_PROVIDER,
            "credentialProviderVendor": "CustomOauth2",
            "oauth2ProviderConfigInput": {
                "customOauth2ProviderConfig": {
                    "oauthDiscovery": {"discoveryUrl": DISCOVERY},
                    "clientId": "a",
                    "clientSecret": "b",
                }
            },
            "tags": r.TAGS,
        },
    ),
    (
        CTL,
        "CreateOauth2CredentialProvider",
        {
            "name": r.GITHUB_PROVIDER,
            "credentialProviderVendor": "GithubOauth2",
            "oauth2ProviderConfigInput": {
                "githubOauth2ProviderConfig": {
                    "clientId": "placeholder",
                    "clientSecret": "placeholder",
                }
            },
            "tags": r.TAGS,
        },
    ),
    (
        CTL,
        "UpdateOauth2CredentialProvider",
        {
            "name": r.GITHUB_PROVIDER,
            "credentialProviderVendor": "GithubOauth2",
            "oauth2ProviderConfigInput": {
                "githubOauth2ProviderConfig": {"clientId": "a", "clientSecret": "b"}
            },
        },
    ),
    (
        CTL,
        "CreateGateway",
        {
            "name": r.GATEWAY,
            "roleArn": f"arn:aws:iam::{ACCT}:role/x",
            "protocolType": "MCP",
            "authorizerType": "CUSTOM_JWT",
            "authorizerConfiguration": {
                "customJWTAuthorizer": {"discoveryUrl": DISCOVERY, "allowedClients": ["a", "b"]}
            },
            "exceptionLevel": "DEBUG",
            "tags": r.TAGS,
        },
    ),
    (
        CTL,
        "CreateConsentPortal",
        {
            "name": r.PORTAL,
            "executionRoleArn": f"arn:aws:iam::{ACCT}:role/x",
            "idpConfig": {
                "credentialProviderArn": PROVIDER,
                "scopes": ["openid", "email", "profile"],
            },
            "sources": [{"identifier": "gw-1", "type": "agentcore-gateway"}],
            "tags": r.TAGS,
        },
    ),
    (
        CTL,
        "CreateGatewayTarget",
        {
            "gatewayIdentifier": "gw-1",
            "name": r.TARGET,
            "description": "d",
            "targetConfiguration": {
                "mcp": {"openApiSchema": {"inlinePayload": json.dumps(r.GITHUB_OPENAPI)}}
            },
            "credentialProviderConfigurations": [
                {
                    "credentialProviderType": "OAUTH",
                    "credentialProvider": {
                        "oauthCredentialProvider": {
                            "providerArn": PROVIDER,
                            "scopes": r.GITHUB_SCOPES,
                            "grantType": "AUTHORIZATION_CODE",
                            "defaultReturnUrl": "https://portal.example.com/connect/callback",
                        }
                    },
                }
            ],
        },
    ),
    (
        CTL,
        "UpdateHarness",
        {
            "harnessId": "h-1",
            "tools": [
                {
                    "type": "agentcore_gateway",
                    "name": "work",
                    "config": {
                        "agentCoreGateway": {
                            "gatewayArn": f"{ARN}:gateway/gw-1",
                            "outboundAuth": {
                                "oauth": {
                                    "providerArn": PROVIDER,
                                    "scopes": ["openid"],
                                    "grantType": "AUTHORIZATION_CODE",
                                    "defaultReturnUrl": "https://portal.example.com/connect/callback",
                                }
                            },
                        }
                    },
                }
            ],
            "allowedTools": ["@work"],
            "systemPrompt": [{"text": "x"}],
        },
    ),
]

# Response members the script reads.
READS: list[tuple[str, list[str]]] = [
    ("CreateOauth2CredentialProvider", ["callbackUrl"]),
    (
        "GetOauth2CredentialProvider",
        ["callbackUrl", "credentialProviderArn", "clientSecretArn", "oauth2ProviderConfigOutput"],
    ),
    ("ListOauth2CredentialProviders", ["credentialProviders", "nextToken"]),
    ("ListGateways", ["items", "nextToken"]),
    ("GetGateway", ["gatewayId", "gatewayArn", "gatewayUrl", "status", "statusReasons"]),
    ("CreateGateway", ["gatewayId"]),
    ("ListGatewayTargets", ["items"]),
    ("CreateGatewayTarget", ["targetId"]),
    ("GetGatewayTarget", ["status", "statusReasons"]),
    ("ListConsentPortals", []),
    ("CreateConsentPortal", []),
    ("GetConsentPortal", []),
]


def main() -> None:
    model = botocore.session.get_session().get_service_model(CTL)
    validator = ParamValidator()
    bad = 0
    for _, op, params in REQUESTS:
        rep = validator.validate(params, model.operation_model(op).input_shape)
        print(("FAIL " + op + "\n" + rep.generate_report()) if rep.has_errors() else f"ok   {op}")
        bad += rep.has_errors()
    for op, keys in READS:
        members = set(model.operation_model(op).output_shape.members)
        missing = [k for k in keys if k not in members]
        print(
            f"{'FAIL' if missing else 'ok  '} {op} output: "
            f"{sorted(members) if not keys else missing or 'all present'}"
        )
        bad += bool(missing)
    raise SystemExit(1 if bad else 0)


if __name__ == "__main__":
    main()
