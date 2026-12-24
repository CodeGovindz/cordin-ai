# Task 10b runbook: catalog connectors (each member's own GitHub)

Design: [ADR-0004b](../adr/0004b-catalog-connectors-per-user.md). Agents call GitHub as
the member who runs them, with that member's own GitHub account.

## One-time setup (platform owner)

1. Deploy the stacks. The first deploy of `cordin-dev-user-tools` creates the gateway
   and portal:
   ```powershell
   cd infra; npx cdk deploy cordin-dev-auth cordin-dev-agents cordin-dev-user-tools --profile cordin-dev
   ```
2. Put the new gateway's ID (output `UserToolsGatewayId`) in `user_tools_gateway_id`
   in `infra/cordin_infra/config.py`, and deploy `cordin-dev-auth` again. The portal's
   Cognito client needs the portal URL, which is built from that ID (findings F45).
3. Copy the Cognito client secrets to AgentCore and check the portal callback:
   ```powershell
   cd backend; uv run python scripts/sync_client_secrets.py
   ```
4. GitHub:
   1. Register an OAuth App at https://github.com/settings/developers with any
      placeholder callback.
   2. Store its client ID and secret yourself with
      `uv run python scripts/set_github_secret.py`.
   3. Set `github_secret_name` in the stage config and deploy `cordin-dev-user-tools`.
   4. Set the app's callback URL to the stack output `GithubCallbackUrl`.
5. `scripts/auth_env.py --agentcore` now also sets the per-user gateway settings and
   `CORDIN_GITHUB_PROVIDER_ARN`. Without them the catalog routes return `503
   catalog_unavailable`.

## Use it

| Who | Request | Effect |
|---|---|---|
| builder+ | `GET /v1/workspaces/{ws}/catalog` | the catalog, what is on, and `portal_url` |
| owner | `PUT /v1/workspaces/{ws}/catalog/github` | turn GitHub on (creates its gateway target on first use) |
| owner | `DELETE /v1/workspaces/{ws}/catalog/github` | turn it off; `409 connector_in_use` while a live, previous or candidate deployment uses it |
| builder | agent `tools`: `{"catalog": "github", "operations": ["getAuthenticatedUser"]}` | `422 invalid_tools` unless GitHub is on and offers the operations |

Operations (read-only, `read:user`): `getAuthenticatedUser`, `listMyRepositories`,
`listRepositoryIssues`, `getIssue`.

Members connect GitHub:

- **ahead of a chat:** open `portal_url`, sign in the same way as to Cordin, and
  **Connect** GitHub;
- **from a chat:** a run whose member has not connected emits a `consent_required`
  event (in the invoke JSON: `consent_required: [{connector, url}]`). `url` is the
  portal: sign in there and **Connect** GitHub, then run again. The run's own authorize
  link is not passed on, because the portal refuses links it did not start (Task 10c2
  F58).

Agents with GitHub tools cannot run with API keys: `409 user_tools_need_a_member`.

## What exists in AWS

| Resource | Name |
|---|---|
| Gateway (JWT: exchange and portal clients) | `cordin-dev-user-tools-<id>` |
| Policy engine and policy | `cordin_dev_user_tools`, `exchanged_tokens_only` |
| Consent Portal | `https://<gateway id>.consent-portal.bedrock-agentcore.us-east-1.amazonaws.com` |
| Credential providers | `cordin-dev-exchange`, `cordin-dev-portal-idp`, `cordin-dev-github` |
| Secrets | `cordin/dev/cognito/exchange`, `cordin/dev/cognito/portal`, `cordin/dev/github-oauth` |
| Cognito clients | `cordin-exchange`, `cordin-consent-portal` |
| Target per catalog version | `githubv2` (`githubv1` was deleted in Task 10c) |

Idle cost: the three secrets, $1.20 a month.

## Revoking

A member revokes Cordin's access on GitHub under Settings → Applications → Authorized
OAuth Apps. Their GitHub calls then fail with "An internal error occurred", and the
portal still shows them as Connected (Task 10c F57). To use GitHub again they reconnect:
see the [Task 10c2 runbook](task-10c2-reconnect.md).

## Live test

The two members sign in in a browser against a local backend (DynamoDB Local on port
8001, with the table created). Then:

```powershell
uv run python spikes/t10b_consent.py setup     # about 9 minutes
uv run python spikes/t10b_consent.py ask A     # or B; prints the portal URL if consent is needed
uv run python spikes/t10b_consent.py direct    # the BFF token must get 403
uv run python spikes/t10b_consent.py apikey    # must be refused
uv run python spikes/t10b_consent.py teardown  # about 9 minutes
```
