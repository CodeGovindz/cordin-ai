"""R2b, second attempt: the harness reaches the JWT Gateway with a token-exchanged token.

Root cause of the first attempt: a harness cannot use AUTHORIZATION_CODE for outbound
auth to a Gateway (API reference, HarnessGatewayOutboundAuth). Here the harness uses
TOKEN_EXCHANGE instead: AgentCore Identity sends the user's inbound Cognito access token
to Cognito's RFC 8693 token exchange and gets back a token for the same user (same
`sub`), issued to our exchange client and bound to the gateway's audience.

Run in order:

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/r2b_obo.py cognito          # resource server, exchange client,
                                                     # BFF scope, Managed Login domain
    uv run python spikes/r2b_obo.py probe-exchange   # direct GetDerivedToken checks
    uv run python spikes/r2b_obo.py wire             # provider, gateway, harness tool
    uv run python spikes/r2b_obo.py test-a           # user A (no gateway scope) via harness
    uv run python spikes/r2b_obo.py harden           # gateway accepts only exchanged tokens
    uv run python spikes/r2b_obo.py harden-with-portal  # exchange + portal clients only
    uv run python spikes/r2b_obo.py unharden         # undo `harden`
    uv run python spikes/r2b_obo.py teardown         # only what this script created

Secrets: the exchange client's secret goes from Cognito to AgentCore Identity inside
this process and is never printed or written. Tokens are never recorded; only decoded,
non-secret claims are.
"""

import argparse
import json
import sys
import time
import uuid
from typing import Any

import botocore.session
from botocore.exceptions import ClientError

from _common import session, single_instance_lock, wait_for
from r2_identity import (
    BFF_CLIENT,
    HARNESS,
    RESULTS,
    ROLE,
    TAGS,
    USERS,
    claims,
    control,
    ensure_user,
    find_client,
    find_harness,
    idp,
    issuer,
    record,
    role_documents,
    sign_in,
)
from r2b_consent import (
    COGNITO_PROVIDER,
    CONSENT_CLIENT,
    IAM_PROPAGATION_SECONDS,
    find_gateway,
    find_provider,
    require_pool,
    token_vault_statements,
)
from r2b_token_probe import PROBE_WORKLOAD

RESOURCE_SERVER = "cordin-gateway"
GATEWAY_SCOPE = f"{RESOURCE_SERVER}/invoke"
EXCHANGE_CLIENT = "cordin-harness-exchange"
OBO_PROVIDER = "cordin-r2-cognito-obo"
MCP_VERSIONS = ["2025-03-26", "2025-11-25"]
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105 (a URN)


# ----------------------------------------------------------------- helpers


def writable(
    service: str, operation: str, current: dict[str, Any], skip: set[str]
) -> dict[str, Any]:
    """Fields of `current` that the update operation accepts. Cognito and AgentCore
    updates replace omitted fields with defaults, so the full configuration is sent."""
    model = botocore.session.get_session().get_service_model(service)
    shape = model.operation_model(operation).input_shape
    members = shape.members if shape is not None else {}
    return {k: v for k, v in current.items() if k in members and k not in skip and v is not None}


def update_client(pool_id: str, client_id: str, **changes: Any) -> None:
    current = idp().describe_user_pool_client(UserPoolId=pool_id, ClientId=client_id)[
        "UserPoolClient"
    ]
    params = writable("cognito-idp", "UpdateUserPoolClient", current, {"UserPoolId", "ClientId"})
    if all(params.get(k) == v for k, v in changes.items()):
        return
    idp().update_user_pool_client(UserPoolId=pool_id, ClientId=client_id, **(params | changes))
    record("client_updated", client=current["ClientName"], changed=sorted(changes))


def summarize_claims(token: str) -> dict[str, Any]:
    c = claims(token)
    keep = ("sub", "client_id", "aud", "scope", "token_use", "act", "username", "iss")
    out = {k: c[k] for k in keep if k in c}
    out["lifetime_seconds"] = c.get("exp", 0) - c.get("iat", 0)
    return out


def client_error(exc: ClientError) -> dict[str, Any]:
    return {"code": exc.response["Error"]["Code"], "message": exc.response["Error"].get("Message")}


# ----------------------------------------------------------------- step 1: cognito


def ensure_resource_server(pool_id: str) -> None:
    try:
        idp().describe_resource_server(UserPoolId=pool_id, Identifier=RESOURCE_SERVER)
        return
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    idp().create_resource_server(
        UserPoolId=pool_id,
        Identifier=RESOURCE_SERVER,
        Name="Cordin tool gateway",
        Scopes=[{"ScopeName": "invoke", "ScopeDescription": "Call tools through the gateway"}],
    )
    record("create_resource_server", identifier=RESOURCE_SERVER, scopes=[GATEWAY_SCOPE])


def ensure_exchange_client(pool_id: str) -> dict[str, Any]:
    if (client := find_client(pool_id, EXCHANGE_CLIENT)) is not None:
        return client
    base: dict[str, Any] = {
        "UserPoolId": pool_id,
        "ClientName": EXCHANGE_CLIENT,
        "GenerateSecret": True,
        # Impersonation only: the issued token acts as the user; no actor token, so no
        # client-credentials (M2M) request is needed.
        "ExplicitAuthFlows": ["ALLOW_TOKEN_EXCHANGE_IMPERSONATION"],
        "AllowedOAuthScopes": [GATEWAY_SCOPE],
        "AllowedOAuthFlowsUserPoolClient": True,
        "AccessTokenValidity": 60,
        "IdTokenValidity": 60,
        "RefreshTokenValidity": 1,
        "TokenValidityUnits": {
            "AccessToken": "minutes",
            "IdToken": "minutes",
            "RefreshToken": "days",
        },
        "PreventUserExistenceErrors": "ENABLED",
        "EnableTokenRevocation": True,
    }
    try:
        client = idp().create_user_pool_client(**base)["UserPoolClient"]
        record("create_client", name=EXCHANGE_CLIENT, oauth_flows=None)
    except ClientError as exc:
        # Recorded either way: whether Cognito needs an OAuth flow next to custom scopes
        # for a client that only does token exchange.
        record("create_client_without_oauth_flow_rejected", **client_error(exc))
        client = idp().create_user_pool_client(**base, AllowedOAuthFlows=["client_credentials"])[
            "UserPoolClient"
        ]
        record("create_client", name=EXCHANGE_CLIENT, oauth_flows=["client_credentials"])
    return dict(client)


def ensure_managed_login(pool_id: str) -> None:
    """Cognito serves token exchange at /oauth2/token only on a Managed Login (v2)
    domain. AgentCore Identity reaches Cognito through that endpoint (discovery doc)."""
    domain = idp().describe_user_pool(UserPoolId=pool_id)["UserPool"]["Domain"]
    desc = idp().describe_user_pool_domain(Domain=domain)["DomainDescription"]
    if desc.get("ManagedLoginVersion") != 2:
        idp().update_user_pool_domain(Domain=domain, UserPoolId=pool_id, ManagedLoginVersion=2)
        start = time.monotonic()
        while (
            idp().describe_user_pool_domain(Domain=domain)["DomainDescription"].get("Status")
            != "ACTIVE"
        ):
            time.sleep(5)
        record("managed_login_v2", seconds=round(time.monotonic() - start, 1))
    # Managed Login shows a sign-in page only for clients with a branding style.
    for name in (BFF_CLIENT, CONSENT_CLIENT):
        client = find_client(pool_id, name)
        if client is None:
            continue
        try:
            idp().describe_managed_login_branding_by_client(
                UserPoolId=pool_id, ClientId=client["ClientId"]
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            idp().create_managed_login_branding(
                UserPoolId=pool_id, ClientId=client["ClientId"], UseCognitoProvidedValues=True
            )
            record("managed_login_branding", client=name)


def cmd_cognito(_: argparse.Namespace) -> None:
    pool_id = require_pool()
    ensure_resource_server(pool_id)
    bff = find_client(pool_id, BFF_CLIENT)
    if bff is None:
        sys.exit("R2a bff client missing")
    scopes = sorted(set(bff.get("AllowedOAuthScopes", [])) | {GATEWAY_SCOPE})
    update_client(pool_id, bff["ClientId"], AllowedOAuthScopes=scopes)
    ensure_exchange_client(pool_id)
    ensure_managed_login(pool_id)


# ----------------------------------------------------------------- step 2: direct probe


def derive(pool_id: str, subject: str, **extra: Any) -> dict[str, Any]:
    client = find_client(pool_id, EXCHANGE_CLIENT)
    if client is None:
        sys.exit("run `cognito` first")
    try:
        resp = idp().get_derived_token(
            ClientId=client["ClientId"],
            ClientSecret=client["ClientSecret"],
            SubjectToken=subject,
            SubjectTokenType="ACCESS_TOKEN",
            **extra,
        )
    except ClientError as exc:
        return {"ok": False, **client_error(exc)}
    token = resp.get("AccessToken") or resp.get("IssuedToken") or ""
    return {
        "ok": True,
        "response_keys": sorted(resp),
        "issued_claims": summarize_claims(token) if token.count(".") == 2 else None,
    }


def cmd_probe_exchange(_: argparse.Namespace) -> None:
    """User A's token comes from the admin API, so it carries only
    `aws.cognito.signin.user.admin` and not the gateway scope."""
    pool_id = require_pool()
    bff = find_client(pool_id, BFF_CLIENT)
    if bff is None:
        sys.exit("bff client missing")
    subject = sign_in(pool_id, bff, USERS[0], ensure_user(pool_id, USERS[0]))["access"]
    record("probe_subject", **summarize_claims(subject))
    record("derive_plain", **derive(pool_id, subject))
    record(
        "derive_gateway_scope",
        **derive(pool_id, subject, Audiences=[RESOURCE_SERVER], Scopes=[GATEWAY_SCOPE]),
    )


# ----------------------------------------------------------------- step 3: wire


def ensure_obo_provider(pool_id: str) -> dict[str, Any]:
    if (existing := find_provider(OBO_PROVIDER)) is not None:
        return existing
    client = find_client(pool_id, EXCHANGE_CLIENT)
    if client is None:
        sys.exit("run `cognito` first")
    control().create_oauth2_credential_provider(
        name=OBO_PROVIDER,
        credentialProviderVendor="CustomOauth2",
        oauth2ProviderConfigInput={
            "customOauth2ProviderConfig": {
                "oauthDiscovery": {
                    "discoveryUrl": f"{issuer(pool_id)}/.well-known/openid-configuration"
                },
                "clientId": client["ClientId"],
                "clientSecret": client["ClientSecret"],  # Cognito -> AgentCore, never printed
                "clientAuthenticationMethod": "CLIENT_SECRET_BASIC",
                "onBehalfOfTokenExchangeConfig": {
                    "grantType": "TOKEN_EXCHANGE",
                    "tokenExchangeGrantTypeConfig": {"actorTokenContent": "NONE"},
                },
            }
        },
        tags=TAGS,
    )
    record("create_provider", name=OBO_PROVIDER, vendor="CustomOauth2", grant="TOKEN_EXCHANGE")
    provider = find_provider(OBO_PROVIDER)
    if provider is None:
        sys.exit("provider not visible after create")
    return provider


def update_gateway(pool_id: str) -> None:
    gateway = find_gateway()
    exchange = find_client(pool_id, EXCHANGE_CLIENT)
    if not (gateway and exchange):
        sys.exit("gateway or exchange client missing")
    params = writable("bedrock-agentcore-control", "UpdateGateway", gateway, {"gatewayIdentifier"})
    jwt = params["authorizerConfiguration"]["customJWTAuthorizer"]
    clients = sorted(set(jwt.get("allowedClients", [])) | {exchange["ClientId"]})
    mcp = (params.get("protocolConfiguration") or {}).get("mcp", {})
    if jwt.get("allowedClients") == clients and mcp.get("supportedVersions") == MCP_VERSIONS:
        return
    jwt["allowedClients"] = clients
    params["protocolConfiguration"] = {"mcp": {**mcp, "supportedVersions": MCP_VERSIONS}}
    cp = control()
    cp.update_gateway(gatewayIdentifier=gateway["gatewayId"], **params)
    status, seconds, final = wait_for(
        lambda: cp.get_gateway(gatewayIdentifier=gateway["gatewayId"]), "update gateway"
    )
    record(
        "gateway_updated",
        status=status,
        seconds=seconds,
        allowed_clients=len(clients),
        mcp_versions=MCP_VERSIONS,
        failure=final.get("statusReasons"),
    )


def set_gateway_jwt(clients: list[str], audience: list[str] | None, kind: str) -> None:
    """Replace the Gateway's allowed clients and audience; everything else is kept."""
    gateway = find_gateway()
    if gateway is None:
        sys.exit("gateway missing")
    params = writable("bedrock-agentcore-control", "UpdateGateway", gateway, {"gatewayIdentifier"})
    jwt = params["authorizerConfiguration"]["customJWTAuthorizer"]
    jwt["allowedClients"] = sorted(clients)
    if audience:
        jwt["allowedAudience"] = audience
    else:
        jwt.pop("allowedAudience", None)
    cp = control()
    cp.update_gateway(gatewayIdentifier=gateway["gatewayId"], **params)
    status, seconds, final = wait_for(
        lambda: cp.get_gateway(gatewayIdentifier=gateway["gatewayId"]), "update gateway"
    )
    record(
        kind,
        status=status,
        seconds=seconds,
        allowed_clients=sorted(clients),
        allowed_audience=audience,
        failure=final.get("statusReasons"),
    )


def cmd_harden(_: argparse.Namespace) -> None:
    """Accept only tokens from the exchange client that are bound to the gateway's
    audience. The user's own access token (BFF client, no `aud`) must now be rejected."""
    pool_id = require_pool()
    exchange = find_client(pool_id, EXCHANGE_CLIENT)
    if exchange is None:
        sys.exit("exchange client missing")
    set_gateway_jwt([exchange["ClientId"]], [RESOURCE_SERVER], "gateway_hardened")


def cmd_harden_with_portal(_: argparse.Namespace) -> None:
    """Variant of `harden`: the exchange client and the Consent Portal's client, no
    audience check (Cognito access tokens from sign-in carry no `aud`). The BFF client,
    whose tokens the backend holds for users, stays excluded."""
    pool_id = require_pool()
    ids = [
        c["ClientId"]
        for n in (CONSENT_CLIENT, EXCHANGE_CLIENT)
        if (c := find_client(pool_id, n)) is not None
    ]
    set_gateway_jwt(ids, None, "gateway_hardened_with_portal")


def cmd_unharden(_: argparse.Namespace) -> None:
    """Undo `harden`: the three clients allowed before, no audience check."""
    pool_id = require_pool()
    ids = [
        c["ClientId"]
        for n in (CONSENT_CLIENT, BFF_CLIENT, EXCHANGE_CLIENT)
        if (c := find_client(pool_id, n))
    ]
    set_gateway_jwt(ids, None, "gateway_unhardened")


def update_harness(obo: dict[str, Any]) -> None:
    gateway, harness = find_gateway(), find_harness()
    cognito = find_provider(COGNITO_PROVIDER)
    if not (gateway and harness and cognito):
        sys.exit("gateway, harness or Cognito provider missing")
    _trust, base = role_documents()
    base["Statement"] += token_vault_statements(f"harness_{HARNESS}-*", [cognito, obo])
    session().client("iam").put_role_policy(
        RoleName=ROLE, PolicyName="harness-execution", PolicyDocument=json.dumps(base)
    )
    record("execution_role_updated", wait_seconds=IAM_PROPAGATION_SECONDS)
    time.sleep(IAM_PROPAGATION_SECONDS)

    cp = control()
    cp.update_harness(
        harnessId=harness["harnessId"],
        tools=[
            {
                "type": "agentcore_gateway",
                "name": "work",
                "config": {
                    "agentCoreGateway": {
                        "gatewayArn": gateway["gatewayArn"],
                        "outboundAuth": {
                            "oauth": {
                                "providerArn": obo["credentialProviderArn"],
                                "scopes": [GATEWAY_SCOPE],
                                "grantType": "TOKEN_EXCHANGE",
                                "customParameters": {
                                    "subject_token_type": ACCESS_TOKEN_TYPE,
                                    "audience": RESOURCE_SERVER,
                                },
                            }
                        },
                    }
                },
            }
        ],
        allowedTools=["@work"],
    )
    status, seconds, final = wait_for(
        lambda: cp.get_harness(harnessId=harness["harnessId"])["harness"], "update harness"
    )
    record(
        "harness_token_exchange_tool",
        status=status,
        seconds=seconds,
        failure=final.get("failureReason"),
    )


def cmd_wire(_: argparse.Namespace) -> None:
    pool_id = require_pool()
    obo = ensure_obo_provider(pool_id)
    update_gateway(pool_id)
    update_harness(obo)


# ----------------------------------------------------------------- step 4: test


def cmd_test_a(_: argparse.Namespace) -> None:
    from r2_bff_login import ask_with_trace

    pool_id = require_pool()
    bff = find_client(pool_id, BFF_CLIENT)
    if bff is None:
        sys.exit("bff client missing")
    token = sign_in(pool_id, bff, USERS[0], ensure_user(pool_id, USERS[0]))["access"]
    trace = ask_with_trace(token, f"r2b-{uuid.uuid4()}", "Who am I on GitHub? Use the GitHub tool.")
    record("obo_user_a_without_gateway_scope", user=USERS[0], **trace)


# ----------------------------------------------------------------- teardown


def cmd_teardown(_: argparse.Namespace) -> None:
    """Removes the provider and exchange client. The resource server, branding and
    domain version go with the pool in `r2_identity.py teardown`."""
    if find_provider(OBO_PROVIDER) is not None:
        control().delete_oauth2_credential_provider(name=OBO_PROVIDER)
        record("delete_provider", name=OBO_PROVIDER)
    pool_id = require_pool()
    if (c := find_client(pool_id, EXCHANGE_CLIENT)) is not None:
        idp().delete_user_pool_client(UserPoolId=pool_id, ClientId=c["ClientId"])
        record("delete_client", name=EXCHANGE_CLIENT)
    # Created by r2b_token_probe.py `token` (root-cause probe for F8).
    try:
        control().delete_workload_identity(name=PROBE_WORKLOAD)
        record("delete_workload_identity", name=PROBE_WORKLOAD)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn in (
        ("cognito", cmd_cognito),
        ("probe-exchange", cmd_probe_exchange),
        ("wire", cmd_wire),
        ("test-a", cmd_test_a),
        ("harden", cmd_harden),
        ("harden-with-portal", cmd_harden_with_portal),
        ("unharden", cmd_unharden),
        ("teardown", cmd_teardown),
    ):
        sub.add_parser(name).set_defaults(fn=fn)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
