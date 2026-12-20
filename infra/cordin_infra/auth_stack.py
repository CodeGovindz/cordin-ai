"""AuthStack: the Cognito user pool behind Cordin's login (ADR-0003).

What is here and why:
- Essentials plan with Managed Login (v2): Cognito's token exchange, which the harness to
  Gateway hop uses, needs both (R2b F10).
- Email is the sign-in name, but the `email` attribute is NOT required. A required
  attribute must be mapped from every federated provider, and mapping Google's email onto
  `email` lets a linked Google sign-in rename the local account (R2c F19). Federated
  emails go to a separate attribute in Task 5c. Cognito cannot change "required" after
  the pool exists, so this is decided here.
- One confidential app client for the backend-for-frontend (BFF): authorization code flow
  only, no password or SRP flows, so only Cognito's login pages ever see passwords.
- The `cordin-gateway/invoke` scope that every login requests (R2b F11).
- Two clients for per-user tools (Task 10b): token exchange (impersonation) for
  harnesses, and the Consent Portal's sign-in.
- Google sign-in (Task 5c). Google's email maps to `custom:google_email`, never onto
  `email`, so a linked Google sign-in cannot rename a local account (R2c F19). Nothing
  maps onto `email` from any provider. Linking is explicit and done by the backend.
"""

from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_cognito as cognito
from constructs import Construct

from cordin_infra.config import REGION, StageConfig

GATEWAY_RESOURCE_SERVER = "cordin-gateway"
GOOGLE_EMAIL_ATTRIBUTE = "google_email"  # custom:google_email
GATEWAY_SCOPE_NAME = "invoke"
BFF_CLIENT_NAME = "cordin-bff"
RUNTIME_RESOURCE_SERVER = "cordin-runtime"
RUNTIME_SCOPE_NAME = "invoke"
INVOKER_CLIENT_NAME = "cordin-invoker"
EXCHANGE_CLIENT_NAME = "cordin-exchange"
PORTAL_CLIENT_NAME = "cordin-consent-portal"


def user_tools_gateway_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-user-tools"


def portal_url(stage: StageConfig) -> str | None:
    """The managed Consent Portal's URL: `https://<gateway ID>.consent-portal.
    bedrock-agentcore.<region>.amazonaws.com`. The AWS blog says the gateway's name, but
    the live portal uses its ID (Task 10b F45). None before the gateway's first deploy."""
    if stage.user_tools_gateway_id is None:
        return None
    return (
        f"https://{stage.user_tools_gateway_id}.consent-portal.bedrock-agentcore."
        f"{REGION}.amazonaws.com"
    )


class AuthStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, stage: StageConfig, **kwargs: Any) -> None:
        super().__init__(scope, cid, termination_protection=stage.protect_user_pool, **kwargs)

        self.user_pool = cognito.UserPool(
            self,
            "UserPool",
            user_pool_name=f"cordin-{stage.name}",
            feature_plan=cognito.FeaturePlan.ESSENTIALS,
            self_sign_up_enabled=True,
            sign_in_aliases=cognito.SignInAliases(email=True, username=False),
            sign_in_case_sensitive=False,
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            keep_original=cognito.KeepOriginalAttrs(email=True),  # unverified changes don't apply
            user_verification=cognito.UserVerificationConfig(
                email_style=cognito.VerificationEmailStyle.CODE
            ),
            standard_attributes=cognito.StandardAttributes(
                email=cognito.StandardAttribute(required=False, mutable=True),
                fullname=cognito.StandardAttribute(required=False, mutable=True),
            ),
            # Mapped from Google at each Google sign-in, so it must be mutable.
            custom_attributes={
                GOOGLE_EMAIL_ATTRIBUTE: cognito.StringAttribute(
                    min_len=3, max_len=256, mutable=True
                )
            },
            password_policy=cognito.PasswordPolicy(
                min_length=12,
                require_lowercase=True,
                require_uppercase=True,
                require_digits=True,
                require_symbols=True,
                temp_password_validity=cdk.Duration.days(3),
            ),
            mfa=cognito.Mfa.OPTIONAL,
            mfa_second_factor=cognito.MfaSecondFactor(otp=True, sms=False),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            # Cognito's built-in sender: free, 50 emails a day. Fine for a demo; SES later.
            email=cognito.UserPoolEmail.with_cognito(),
            deletion_protection=stage.protect_user_pool,
            removal_policy=(
                cdk.RemovalPolicy.RETAIN if stage.protect_user_pool else cdk.RemovalPolicy.DESTROY
            ),
        )

        self.domain = self.user_pool.add_domain(
            "Domain",
            cognito_domain=cognito.CognitoDomainOptions(domain_prefix=stage.domain_prefix),
            managed_login_version=cognito.ManagedLoginVersion.NEWER_MANAGED_LOGIN,
        )

        gateway_scope = cognito.ResourceServerScope(
            scope_name=GATEWAY_SCOPE_NAME,
            scope_description="Call tools through the Cordin tool gateway",
        )
        gateway_server = self.user_pool.add_resource_server(
            "GatewayResourceServer",
            identifier=GATEWAY_RESOURCE_SERVER,
            user_pool_resource_server_name="Cordin tool gateway",
            scopes=[gateway_scope],
        )

        providers = [cognito.UserPoolClientIdentityProvider.COGNITO]
        google: cognito.UserPoolIdentityProviderGoogle | None = None
        if stage.google_secret_name is not None:
            secret = stage.google_secret_name
            google = cognito.UserPoolIdentityProviderGoogle(
                self,
                "Google",
                user_pool=self.user_pool,
                # Dynamic references: CloudFormation reads the secret at deploy time. The
                # client ID is not secret (it appears in every Google sign-in URL); it is
                # kept with the secret so the owner enters both in one place.
                client_id=cdk.SecretValue.secrets_manager(
                    secret, json_field="client_id"
                ).unsafe_unwrap(),
                client_secret_value=cdk.SecretValue.secrets_manager(
                    secret, json_field="client_secret"
                ),
                scopes=["openid", "email", "profile"],
                attribute_mapping=cognito.AttributeMapping(
                    custom={
                        f"custom:{GOOGLE_EMAIL_ATTRIBUTE}": cognito.ProviderAttribute.GOOGLE_EMAIL
                    },
                ),
            )
            providers.append(cognito.UserPoolClientIdentityProvider.GOOGLE)

        self.bff_client = self.user_pool.add_client(
            "BffClient",
            user_pool_client_name=BFF_CLIENT_NAME,
            generate_secret=True,
            # No password, SRP or custom flows: users sign in on Cognito's pages only.
            auth_flows=cognito.AuthFlow(),
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[
                    cognito.OAuthScope.OPENID,
                    cognito.OAuthScope.EMAIL,
                    cognito.OAuthScope.PROFILE,
                    cognito.OAuthScope.resource_server(gateway_server, gateway_scope),
                ],
                callback_urls=list(stage.callback_urls),
                logout_urls=list(stage.logout_urls),
            ),
            supported_identity_providers=providers,
            # Short access tokens; the BFF refreshes them server-side before each call.
            access_token_validity=cdk.Duration.minutes(15),
            id_token_validity=cdk.Duration.minutes(15),
            refresh_token_validity=cdk.Duration.days(7),
            # Each refresh returns a new refresh token; reuse of an old one fails after the
            # grace period, which covers two requests refreshing at the same moment.
            refresh_token_rotation_grace_period=cdk.Duration.seconds(30),
            auth_session_validity=cdk.Duration.minutes(3),
            enable_token_revocation=True,
            prevent_user_existence_errors=True,
            read_attributes=cognito.ClientAttributes()
            .with_standard_attributes(email=True, email_verified=True, fullname=True)
            .with_custom_attributes(GOOGLE_EMAIL_ATTRIBUTE),
            # Sign-up on the managed pages writes email and name. Cognito writes attributes
            # mapped from an IdP only if the client may write them, hence
            # custom:google_email. Users cannot write it themselves: that needs an access
            # token with aws.cognito.signin.user.admin, which this client never requests,
            # or the SignUp API, which needs the client secret.
            write_attributes=cognito.ClientAttributes()
            .with_standard_attributes(email=True, fullname=True)
            .with_custom_attributes(GOOGLE_EMAIL_ATTRIBUTE),
        )
        self.bff_client.node.add_dependency(gateway_server)
        if google is not None:
            # The client may name Google only once the provider exists.
            self.bff_client.node.add_dependency(google)
        # Disable the user-pool sign-in APIs (SRP, password, choice-based) on this client.
        # Cognito has no "none" value: an omitted or empty list means its defaults, which
        # include SRP (probed after the first deploy, 2026-12-09), and
        # ALLOW_REFRESH_TOKEN_AUTH is rejected when refresh token rotation is on. The
        # narrowest accepted value is custom auth alone, which cannot run because the pool
        # has no custom-auth challenge triggers (a test keeps it that way). The BFF
        # refreshes at /oauth2/token with the refresh_token grant.
        bff_cfn = self.bff_client.node.default_child
        if not isinstance(bff_cfn, cognito.CfnUserPoolClient):
            raise TypeError("unexpected construct under the BFF client")
        bff_cfn.explicit_auth_flows = ["ALLOW_CUSTOM_AUTH"]

        # Managed Login shows a sign-in page only for clients that have a style.
        branding = cognito.CfnManagedLoginBranding(
            self,
            "BffBranding",
            user_pool_id=self.user_pool.user_pool_id,
            client_id=self.bff_client.user_pool_client_id,
            use_cognito_provided_values=True,
        )
        branding.node.add_dependency(self.domain)

        base_url = self.domain.base_url()
        cdk.CfnOutput(self, "UserPoolId", value=self.user_pool.user_pool_id)
        cdk.CfnOutput(self, "BffClientId", value=self.bff_client.user_pool_client_id)
        cdk.CfnOutput(self, "AuthBaseUrl", value=base_url)
        cdk.CfnOutput(self, "IssuerUrl", value=self.user_pool.user_pool_provider_url)
        cdk.CfnOutput(self, "GoogleSignIn", value="enabled" if google else "disabled")

        # Machine client for runs started with an API key (Task 8 decision 1, ADR-0007).
        # A key has no user token and harnesses accept only JWTs, so the backend gets a
        # client-credentials token for the `cordin-runtime/invoke` scope. That scope is
        # separate from the gateway one: these tokens carry no user, so they must never
        # be accepted where a user's identity is needed (per-user tools, Task 10).
        runtime_scope = cognito.ResourceServerScope(
            scope_name=RUNTIME_SCOPE_NAME,
            scope_description="Invoke published agents on behalf of a workspace API key",
        )
        runtime_server = self.user_pool.add_resource_server(
            "RuntimeResourceServer",
            identifier=RUNTIME_RESOURCE_SERVER,
            user_pool_resource_server_name="Cordin agent runtime",
            scopes=[runtime_scope],
        )
        self.invoker_client = self.user_pool.add_client(
            "InvokerClient",
            user_pool_client_name=INVOKER_CLIENT_NAME,
            generate_secret=True,
            auth_flows=cognito.AuthFlow(),
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(client_credentials=True),
                scopes=[cognito.OAuthScope.resource_server(runtime_server, runtime_scope)],
            ),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            # Cognito bills each token request; the backend caches one token per hour.
            access_token_validity=cdk.Duration.hours(1),
            enable_token_revocation=True,
            prevent_user_existence_errors=True,
        )
        self.invoker_client.node.add_dependency(runtime_server)
        cdk.CfnOutput(self, "InvokerClientId", value=self.invoker_client.user_pool_client_id)

        # Per-user tools (Task 10b, ADR-0003 decisions 4 and 5).
        # The harness exchanges the member's access token at this client for a token for
        # the same user (RFC 8693 impersonation), and calls the user-tools gateway with
        # it. Cognito requires an OAuth flow next to custom scopes, so client credentials
        # is allowed but unused (R2b F10). The secret lives only in AgentCore Identity's
        # credential provider (scripts/sync_client_secrets.py copies it there).
        self.exchange_client = self.user_pool.add_client(
            "ExchangeClient",
            user_pool_client_name=EXCHANGE_CLIENT_NAME,
            generate_secret=True,
            auth_flows=cognito.AuthFlow(),
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(client_credentials=True),
                scopes=[cognito.OAuthScope.resource_server(gateway_server, gateway_scope)],
            ),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            access_token_validity=cdk.Duration.minutes(15),
            enable_token_revocation=True,
            prevent_user_existence_errors=True,
        )
        self.exchange_client.node.add_dependency(gateway_server)
        exchange_cfn = self.exchange_client.node.default_child
        if not isinstance(exchange_cfn, cognito.CfnUserPoolClient):
            raise TypeError("unexpected construct under the exchange client")
        exchange_cfn.explicit_auth_flows = ["ALLOW_TOKEN_EXCHANGE_IMPERSONATION"]
        cdk.Validations.of(self.exchange_client).acknowledge(
            cdk.Acknowledgment(
                id="CloudFormation-Validate::W3030",
                reason="CDK's bundled schema predates Cognito's token-exchange auth flows. "
                "The live CloudFormation schema takes any string here (checked "
                "2026-12-20) and the Cognito API lists ALLOW_TOKEN_EXCHANGE_IMPERSONATION.",
            )
        )

        # The managed Consent Portal signs users in with this client, then binds each
        # GitHub consent to the signed-in user (gate 5). Its callback is the portal's URL,
        # which AgentCore derives from the gateway's name.
        self.portal_client = self.user_pool.add_client(
            "PortalClient",
            user_pool_client_name=PORTAL_CLIENT_NAME,
            generate_secret=True,
            auth_flows=cognito.AuthFlow(),
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[
                    cognito.OAuthScope.OPENID,
                    cognito.OAuthScope.EMAIL,
                    cognito.OAuthScope.PROFILE,
                ],
                # A placeholder until the gateway exists (Cognito needs one callback).
                callback_urls=[f"{portal_url(stage) or 'https://localhost.invalid'}/callback"],
            ),
            supported_identity_providers=providers,
            access_token_validity=cdk.Duration.minutes(15),
            id_token_validity=cdk.Duration.minutes(15),
            refresh_token_validity=cdk.Duration.hours(8),
            enable_token_revocation=True,
            prevent_user_existence_errors=True,
        )
        if google is not None:
            self.portal_client.node.add_dependency(google)
        portal_cfn = self.portal_client.node.default_child
        if not isinstance(portal_cfn, cognito.CfnUserPoolClient):
            raise TypeError("unexpected construct under the portal client")
        portal_cfn.explicit_auth_flows = ["ALLOW_CUSTOM_AUTH"]  # as the BFF client
        portal_branding = cognito.CfnManagedLoginBranding(
            self,
            "PortalBranding",
            user_pool_id=self.user_pool.user_pool_id,
            client_id=self.portal_client.user_pool_client_id,
            use_cognito_provided_values=True,
        )
        portal_branding.node.add_dependency(self.domain)
        cdk.CfnOutput(self, "ExchangeClientId", value=self.exchange_client.user_pool_client_id)
        cdk.CfnOutput(self, "PortalClientId", value=self.portal_client.user_pool_client_id)

        # Acknowledged security-rule findings (cdk-nag), each with its reason.
        cdk.Validations.of(self.user_pool).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-COG2",
                reason="MFA is optional (TOTP) so the demo can be tried without an "
                "authenticator app. Required MFA is revisited before real tenants.",
            ),
            *(
                cdk.Acknowledgment(
                    id=rule,
                    reason="Threat protection needs the Plus plan ($0.02 per MAU); the "
                    "project budget is under $20 a month. Revisited before real tenants.",
                )
                for rule in ("AwsSolutions-COG3", "AwsSolutions-COG8")
            ),
        )
