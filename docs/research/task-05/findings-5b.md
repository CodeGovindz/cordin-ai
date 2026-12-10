# Task 5b live findings: real Cognito sign-in, refresh rotation, revocation

Run 2026-12-10 against `cordin-dev-auth` (pool `cordin-dev`, client `cordin-bff`) with
the backend on `http://localhost:8000` and DynamoDB Local. Raw results:
[live-session-probe.jsonl](live-session-probe.jsonl). Script:
`backend/scripts/live_session_probe.py`.

## Browser sign-up and sign-in

The owner signed up on Managed Login with a real email (verification code from Cognito's
built-in sender), was redirected through `/auth/callback`, and landed on `/v1/me`. The page
showed the Cognito `sub`, the verified email, tenant `u-<sub>` and a session ending seven
days later. The browser held only `__Host-cordin_session` (opaque); no Cognito token was
visible to it.

## Probe results (the probe first ended that session)

| # | Check | Result |
|---|---|---|
| 1 | `REFRESH_TOKEN_AUTH` (user-pool API) refused for this client | **Inconclusive.** Refused, but with "Unable to verify secret hash": the probe sent a placeholder hash, so the flow setting was not what Cognito checked. The probe now sends a correct hash; to be re-run with the next sign-in. |
| 2 | A token-endpoint refresh returns a new refresh token | **Yes.** 200, with new access, ID and refresh tokens. Rotation is on. |
| 3 | The old refresh token after the 30-second grace period | **Refused.** 400 `invalid_grant`. A stolen, already-rotated refresh token is useless. |
| 4 | Revoking the refresh token | **Ends both.** Revoke 200; refresh with it then 400 `invalid_grant`; `userInfo` with the access token issued from it went from 200 to 401. |

Check 4 closes R2a F7: sign-out (which revokes the refresh token) also invalidates the
access token from that session at Cognito, not only in our session table.

## Consequences

- Sign-out is immediate at Cognito for this client's tokens, so a harness call with a
  copied access token after sign-out fails once the harness checks with Cognito. Whether
  the harness's JWT authorizer checks revocation, or only the signature and expiry, is
  not known; it is checked in Task 8 (ADR-0003 open item).
- The version-checked save after refresh matters: the old refresh token stops working 30
  seconds after rotation, so losing the new one would end the session.
