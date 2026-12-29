"""UserToolsStack: the gateway for per-user OAuth connectors and its Consent Portal
(Task 10b, ADR-0003 decisions 4-6, ADR-0004b).

- The gateway `cordin-<stage>-user-tools` takes JWTs from our Cognito pool, from two
  clients only: the token-exchange client (the harness, acting as the member who runs
  the agent) and the Consent Portal client. The token the backend holds for a member is
  rejected (R2b F14). MCP 2025-11-25 is enabled for consent prompts (R2b F12).
- Cedar (ENFORCE) permits tool calls only with exchanged tokens. Which tools an agent
  sees is decided by its exact `allowedTools` selectors (ADR-0004).
- The managed Consent Portal signs members in with the portal client and binds each
  GitHub consent to that member (session binding, acceptance gate 5).
- Two AgentCore OAuth2 credential providers for Cognito: one for the token exchange
  (used by harnesses) and one for the portal's sign-in. Their client secrets are in
  Secrets Manager secrets this stack creates with placeholder values;
  `backend/scripts/sync_client_secrets.py` copies the real ones from Cognito.
- With `github_secret_name` set, a GitHub credential provider whose client secret is
  the owner's secret. Gateway targets for catalog connectors are created by the backend.

Idle cost: the two placeholder secrets, $0.80 a month. The gateway, policy engine and
portal cost nothing while idle.
"""

from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

from cordin_infra.auth_stack import (
    GATEWAY_RESOURCE_SERVER,
    GATEWAY_SCOPE_NAME,
    AuthStack,
    user_tools_gateway_name,
)
from cordin_infra.config import StageConfig
from cordin_infra.tool_filter_stack import interceptors
from cordin_infra.tools_stack import MCP_VERSIONS

SECRET_JSON_KEY = "client_secret"  # noqa: S105 (a JSON field name)


def exchange_provider_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-exchange"


def portal_provider_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-portal-idp"


def github_provider_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-github"


def client_secret_name(stage: StageConfig, client: str) -> str:
    return f"cordin/{stage.name}/cognito/{client}"


def tool_call_policy(exchange_client_id: str) -> str:
    """Only exchanged tokens may call tools; the portal's own sign-in token may not. The
    engine serves this gateway alone, so the resource is a type test (an unconstrained
    action needs one).

    The exchange client also allows client credentials (Cognito needs an OAuth flow next
    to custom scopes, R2b F10), and agent roles can read its secret. A token minted that
    way names no member, so it must carry `username`, which only member tokens have
    (Task 10d: measured on both kinds of token)."""
    return (
        "permit(\n"
        "  principal is AgentCore::OAuthUser,\n"
        "  action,\n"
        "  resource is AgentCore::Gateway\n"
        ")\n"
        "when {\n"
        '  principal.hasTag("client_id") &&\n'
        f'  principal.getTag("client_id") == "{exchange_client_id}" &&\n'
        '  principal.hasTag("username")\n'
        "};"
    )


class UserToolsStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        stage: StageConfig,
        auth: AuthStack,
        tool_filter: lambda_.IFunction | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, cid, **kwargs)
        account, region = cdk.Aws.ACCOUNT_ID, cdk.Aws.REGION
        name = user_tools_gateway_name(stage)
        agentcore_arn = f"arn:aws:bedrock-agentcore:{region}:{account}"
        directory = f"{agentcore_arn}:workload-identity-directory/default"
        vault = f"{agentcore_arn}:token-vault/default"
        gateway_arns = f"{agentcore_arn}:gateway/{name}-*"
        discovery = f"{auth.user_pool.user_pool_provider_url}/.well-known/openid-configuration"

        # ------------------------------------------------------------ Cognito providers

        def cognito_secret(construct_id: str, client: str) -> secretsmanager.Secret:
            return secretsmanager.Secret(
                self,
                construct_id,
                secret_name=client_secret_name(stage, client),
                description=f"Cordin {stage.name}: client secret of the Cognito {client} "
                "client, for AgentCore Identity (set by scripts/sync_client_secrets.py)",
                generate_secret_string=secretsmanager.SecretStringGenerator(
                    secret_string_template="{}",  # noqa: S106 (a placeholder)
                    generate_string_key=SECRET_JSON_KEY,
                ),
            )

        self.exchange_secret = cognito_secret("ExchangeClientSecret", "exchange")
        self.portal_secret = cognito_secret("PortalClientSecret", "portal")

        def cognito_provider(
            construct_id: str,
            provider: str,
            client_id: str,
            secret: secretsmanager.Secret,
            exchange: bool,
        ) -> agentcore.CfnOAuth2CredentialProvider:
            config = agentcore.CfnOAuth2CredentialProvider.CustomOauth2ProviderConfigInputProperty(
                oauth_discovery=agentcore.CfnOAuth2CredentialProvider.Oauth2DiscoveryProperty(
                    discovery_url=discovery
                ),
                client_id=client_id,
                client_secret_source="EXTERNAL",  # noqa: S106 (where the secret lives)
                client_secret_config=agentcore.CfnOAuth2CredentialProvider.SecretReferenceProperty(
                    secret_id=secret.secret_arn, json_key=SECRET_JSON_KEY
                ),
                client_authentication_method="CLIENT_SECRET_BASIC",
                on_behalf_of_token_exchange_config=(
                    agentcore.CfnOAuth2CredentialProvider.OnBehalfOfTokenExchangeConfigProperty(
                        grant_type="TOKEN_EXCHANGE",
                        token_exchange_grant_type_config=(
                            agentcore.CfnOAuth2CredentialProvider.TokenExchangeGrantTypeConfigProperty(
                                actor_token_content="NONE"  # noqa: S106 (impersonation: no actor token)
                            )
                        ),
                    )
                    if exchange
                    else None
                ),
            )
            return agentcore.CfnOAuth2CredentialProvider(
                self,
                construct_id,
                name=provider,
                credential_provider_vendor="CustomOauth2",
                oauth2_provider_config_input=agentcore.CfnOAuth2CredentialProvider.Oauth2ProviderConfigInputProperty(
                    custom_oauth2_provider_config=config
                ),
            )

        self.exchange_provider = cognito_provider(
            "ExchangeProvider",
            exchange_provider_name(stage),
            auth.exchange_client.user_pool_client_id,
            self.exchange_secret,
            exchange=True,
        )
        self.portal_provider = cognito_provider(
            "PortalProvider",
            portal_provider_name(stage),
            auth.portal_client.user_pool_client_id,
            self.portal_secret,
            exchange=False,
        )

        github: agentcore.CfnOAuth2CredentialProvider | None = None
        self.github_provider = github
        github_secret_arns: list[str] = []
        if stage.github_secret_name is not None:
            secret = stage.github_secret_name
            github_secret_arns = [f"arn:aws:secretsmanager:{region}:{account}:secret:{secret}-*"]
            github = self.github_provider = agentcore.CfnOAuth2CredentialProvider(
                self,
                "GithubProvider",
                name=github_provider_name(stage),
                credential_provider_vendor="GithubOauth2",
                oauth2_provider_config_input=agentcore.CfnOAuth2CredentialProvider.Oauth2ProviderConfigInputProperty(
                    github_oauth2_provider_config=agentcore.CfnOAuth2CredentialProvider.GithubOauth2ProviderConfigInputProperty(
                        # Not secret (it appears in every GitHub sign-in URL); kept with
                        # the secret so the owner enters both in one place.
                        client_id=cdk.SecretValue.secrets_manager(
                            secret, json_field="client_id"
                        ).unsafe_unwrap(),
                        client_secret_source="EXTERNAL",  # noqa: S106 (where the secret lives)
                        client_secret_config=agentcore.CfnOAuth2CredentialProvider.SecretReferenceProperty(
                            secret_id=secret, json_key=SECRET_JSON_KEY
                        ),
                    )
                ),
            )

        # ------------------------------------------------------------ gateway

        engine = agentcore.CfnPolicyEngine(
            self,
            "PolicyEngine",
            name=f"cordin_{stage.name}_user_tools",
            description="Per-user tool gateway: tool calls need an exchanged token",
        )

        self.gateway_role = iam.Role(
            self,
            "GatewayRole",
            role_name=f"cordin-{stage.name}-user-tools-gateway",
            description="Service role of the Cordin per-user tool gateway",
            assumed_by=iam.ServicePrincipal(
                "bedrock-agentcore.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": account},
                    "ArnLike": {"aws:SourceArn": gateway_arns},
                },
            ),
        )
        workload = f"{directory}/workload-identity/{name}-*"
        self.gateway_role.add_to_policy(
            iam.PolicyStatement(
                sid="WorkloadToken",
                actions=[
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                    "bedrock-agentcore:GetWorkloadAccessTokenForUserId",
                ],
                resources=[directory, workload],
            )
        )
        self.gateway_role.add_to_policy(
            iam.PolicyStatement(
                sid="UserOauthTokens",
                actions=["bedrock-agentcore:GetResourceOauth2Token"],
                resources=[
                    directory,
                    workload,
                    vault,
                    f"{vault}/oauth2credentialprovider/{github_provider_name(stage)}",
                ],
            )
        )
        if github_secret_arns:
            self.gateway_role.add_to_policy(
                iam.PolicyStatement(
                    sid="GithubClientSecret",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=github_secret_arns,
                )
            )
        self.gateway_role.add_to_policy(
            iam.PolicyStatement(
                sid="PolicyEngine",
                actions=[
                    "bedrock-agentcore:GetPolicyEngine",
                    "bedrock-agentcore:AuthorizeAction",
                    "bedrock-agentcore:PartiallyAuthorizeActions",
                ],
                resources=[engine.attr_policy_engine_arn, gateway_arns],
            )
        )

        self.gateway = agentcore.CfnGateway(
            self,
            "Gateway",
            name=name,
            description="Cordin per-user tool gateway (GitHub and other OAuth connectors)",
            role_arn=self.gateway_role.role_arn,
            protocol_type="MCP",
            protocol_configuration=agentcore.CfnGateway.GatewayProtocolConfigurationProperty(
                mcp=agentcore.CfnGateway.MCPGatewayConfigurationProperty(
                    supported_versions=MCP_VERSIONS
                )
            ),
            authorizer_type="CUSTOM_JWT",
            authorizer_configuration=agentcore.CfnGateway.AuthorizerConfigurationProperty(
                custom_jwt_authorizer=agentcore.CfnGateway.CustomJWTAuthorizerConfigurationProperty(
                    discovery_url=discovery,
                    # No audience check: the portal's sign-in tokens have no `aud`
                    # (R2b F14). The BFF client is deliberately not listed.
                    allowed_clients=[
                        auth.exchange_client.user_pool_client_id,
                        auth.portal_client.user_pool_client_id,
                    ],
                )
            ),
            interceptor_configurations=(
                interceptors(tool_filter, pass_headers=True) if tool_filter else None
            ),  # headers carry the member, for reconnect requests (Task 10c2)
            policy_engine_configuration=agentcore.CfnGateway.GatewayPolicyEngineConfigurationProperty(
                arn=engine.attr_policy_engine_arn, mode="ENFORCE"
            ),
        )
        self.gateway.node.add_dependency(self.gateway_role)
        if tool_filter is not None:
            tool_filter.grant_invoke(self.gateway_role)  # the interceptor (Task 10c)

        policy = agentcore.CfnPolicy(
            self,
            "ExchangedTokensOnly",
            name="exchanged_tokens_only",
            policy_engine_id=engine.attr_policy_engine_id,
            description="Tool calls need a token from the Cordin token-exchange client",
            definition=agentcore.CfnPolicy.PolicyDefinitionProperty(
                cedar=agentcore.CfnPolicy.CedarPolicyProperty(
                    statement=tool_call_policy(auth.exchange_client.user_pool_client_id)
                )
            ),
        )
        policy.node.add_dependency(self.gateway)

        # ------------------------------------------------------------ consent portal

        portal_role = iam.Role(
            self,
            "PortalRole",
            role_name=f"cordin-{stage.name}-consent-portal",
            description="Execution role of the Cordin Consent Portal",
            assumed_by=iam.ServicePrincipal(
                "bedrock-agentcore.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": account},
                    "ArnLike": {"aws:SourceArn": f"{agentcore_arn}:consent-portal/{name}-*"},
                },
            ),
        )
        portal_role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadGateway",
                actions=[
                    "bedrock-agentcore:GetGateway",
                    "bedrock-agentcore:GetGatewayTarget",
                    "bedrock-agentcore:ListGatewayTargets",
                ],
                resources=[gateway_arns],
            )
        )
        portal_role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadProviders",
                actions=[
                    "bedrock-agentcore:GetOauth2CredentialProvider",
                    "bedrock-agentcore:ListOauth2CredentialProviders",
                ],
                resources=[vault, f"{vault}/oauth2credentialprovider/*"],
            )
        )
        portal_role.add_to_policy(
            iam.PolicyStatement(
                sid="SessionBinding",
                actions=[
                    "bedrock-agentcore:CompleteResourceTokenAuth",
                    "bedrock-agentcore:GetResourceOauth2Token",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                resources=["*"],  # as the AgentCore docs require for the portal
            )
        )
        portal_role.add_to_policy(
            iam.PolicyStatement(
                sid="ClientSecrets",
                actions=["secretsmanager:GetSecretValue"],
                resources=[self.portal_secret.secret_arn, *github_secret_arns],
            )
        )

        self.portal = agentcore.CfnConsentPortal(
            self,
            "ConsentPortal",
            name=name,
            description="Connect your accounts (GitHub) for Cordin agents",
            execution_role_arn=portal_role.role_arn,
            idp_config=agentcore.CfnConsentPortal.IdpConfigProperty(
                credential_provider_arn=self.portal_provider.attr_credential_provider_arn,
                scopes=["openid", "email", "profile"],
            ),
            sources=[
                agentcore.CfnConsentPortal.ConsentPortalSourceProperty(
                    identifier=self.gateway.attr_gateway_identifier, type="agentcore-gateway"
                )
            ],
        )
        self.portal.node.add_dependency(portal_role)

        # ------------------------------------------------------------ outputs

        cdk.CfnOutput(self, "UserToolsGatewayArn", value=self.gateway.attr_gateway_arn)
        cdk.CfnOutput(self, "UserToolsGatewayId", value=self.gateway.attr_gateway_identifier)
        cdk.CfnOutput(self, "UserToolsGatewayUrl", value=self.gateway.attr_gateway_url)
        # For the platform owner's catalog kill switch (scripts/block_catalog_operation.py).
        cdk.CfnOutput(self, "UserToolsPolicyEngineId", value=engine.attr_policy_engine_id)
        cdk.CfnOutput(self, "ConsentPortalUrl", value=self.portal.attr_portal_url)
        cdk.CfnOutput(
            self,
            "ExchangeProviderArn",
            value=self.exchange_provider.attr_credential_provider_arn,
        )
        cdk.CfnOutput(self, "ExchangeSecretArn", value=self.exchange_secret.secret_arn)
        cdk.CfnOutput(self, "GatewayAudience", value=GATEWAY_RESOURCE_SERVER)
        cdk.CfnOutput(self, "GatewayScope", value=f"{GATEWAY_RESOURCE_SERVER}/{GATEWAY_SCOPE_NAME}")
        if github is not None:
            cdk.CfnOutput(self, "GithubProviderArn", value=github.attr_credential_provider_arn)
            # Register this as the GitHub OAuth App's callback URL.
            cdk.CfnOutput(self, "GithubCallbackUrl", value=github.attr_callback_url)

        for role in (self.gateway_role, portal_role):
            cdk.Validations.of(role).acknowledge(
                cdk.Acknowledgment(
                    id="AwsSolutions-IAM5",
                    reason="Wildcards name Cordin's own resources by prefix (the gateway "
                    "and portal IDs have random suffixes; user-created secrets have a "
                    "random ARN suffix). The portal's session-binding actions take '*' "
                    "as the AgentCore documentation requires.",
                )
            )
        for secret_ in (self.exchange_secret, self.portal_secret):
            cdk.Validations.of(secret_).acknowledge(
                cdk.Acknowledgment(
                    id="AwsSolutions-SMG4",
                    reason="Cognito client secrets cannot be rotated by Secrets Manager; "
                    "rotating means a new Cognito secret and a re-sync.",
                )
            )
