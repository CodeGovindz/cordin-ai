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
"""

from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_cognito as cognito
from constructs import Construct

from cordin_infra.config import StageConfig

GATEWAY_RESOURCE_SERVER = "cordin-gateway"
GATEWAY_SCOPE_NAME = "invoke"
BFF_CLIENT_NAME = "cordin-bff"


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
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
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
            read_attributes=cognito.ClientAttributes().with_standard_attributes(
                email=True, email_verified=True, fullname=True
            ),
            # Sign-up on the managed pages writes these. Nothing else is user-writable.
            write_attributes=cognito.ClientAttributes().with_standard_attributes(
                email=True, fullname=True
            ),
        )
        self.bff_client.node.add_dependency(gateway_server)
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
