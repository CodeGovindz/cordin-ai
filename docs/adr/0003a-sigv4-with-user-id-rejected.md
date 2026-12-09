# ADR-0003a: Do not invoke harnesses with SigV4 and a user-ID header

- **Status:** Accepted (rejection)
- **Date:** 2026-12-09
- **Evidence level:** Documented (desk review), plus R2a experiment 10
- **Related tasks:** R2, Task 8

## Context

AgentCore offers a second way to run an agent for a user. The caller signs the request
with IAM (SigV4) and names the user in the `X-Amzn-Bedrock-AgentCore-Runtime-User-Id`
header. botocore exposes this as `runtimeUserId` on both `InvokeHarness` and
`InvokeAgentRuntime`. The harness then gets per-user credentials through
`GetWorkloadAccessTokenForUserId`. It would let the backend call harnesses with its IAM
role instead of holding user tokens.

## Decision

Cordin does not use it. Harnesses use JWT inbound auth (ADR-0003), and a JWT harness
rejects SigV4 calls outright (R2a experiment 10). That inbound-auth setting is what closes
the header path for harnesses. The IAM service reference lists
`InvokeAgentRuntimeForUser` and `InvokeAgentRuntimeWithWebSocketStreamForUser` only for
runtime resources, and lists no "for user" action for harnesses. The backend's IAM policy
still denies both actions on `runtime/*`, as a guard if Cordin ever adds plain runtimes.
The compiler refuses any harness configuration without a JWT authorizer.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| SigV4 + user-ID header | AWS treats the value as an opaque string and does not check it against any sign-in. Any bug or injection in our backend that sets the wrong ID acts as another user, and nothing at AWS notices. With JWT inbound auth, AWS checks issuer, signature, expiry and client, and pins sessions (R2a F1, F2). |
| Same, for the Gateway hop | The token-exchange chain (ADR-0003, R2b F9) needs an inbound user JWT as the subject token. The user-ID path has none, so the Gateway could not verify who the user is. |

## Evidence

- [Runtime inbound and outbound auth](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-oauth.html).
  AWS says the header "does not verify the userId against an authenticated end-user
  identity". It recommends JWT bearer auth for production when an identity provider
  exists, and documents the `InvokeAgentRuntimeForUser` deny.
- A runtime accepts either SigV4 or JWT inbound auth, not both (same page). R2a experiment
  10: a JWT harness rejects SigV4 calls with 403.
- [Service Authorization Reference for AgentCore](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonbedrockagentcore.html):
  `InvokeHarness` maps to `InvokeHarness` and `InvokeAgentRuntime`. The "ForUser" actions
  list only `runtime` and `runtime-endpoint` resources.

## Consequences

The backend must hold and refresh user tokens server-side (the BFF does). Background jobs
that run agents without a signed-in user need their own design, which is out of v1.

## Open uncertainties

Scheduled or unattended runs, if ever in scope, would need either a stored refresh token
or this header path with strict IAM scoping. Decided when workflows (Phase 3) are planned.

## Acceptance test

- `tests/unit/test_compiler.py::test_harness_without_jwt_authorizer_is_rejected` (Task 6)
- `tests/unit/test_iam_policies.py::test_backend_policy_denies_invoke_for_user` (Task 8,
  IAM policy simulator)
