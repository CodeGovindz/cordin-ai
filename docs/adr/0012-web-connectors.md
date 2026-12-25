# ADR-0012: Web connectors

- **Status:** Accepted. Extends ADR-0004a (connectors) and ADR-0005 (pins and drift).
  Replaces the `web_fetch` part of ADR-0011.
- **Date:** 2026-12-25
- **Evidence level:** Validated (offline tests; live test,
  `docs/research/task-11/findings-11.md`, F76–F78)
- **Related tasks:** Task 11b

## Context

Agents need to read web pages from sites a team trusts. AgentCore Harness has a built-in
`web_fetch`, but it runs in the runtime VM and follows redirects there. With host rules
in the `before_tool_call` hook, a listed site's redirect still reached an unlisted site
and the runtime's own loopback services (F76). The hook sees only the first URL.

## Decision

1. **The built-in `web_fetch` is not offered.**
2. **A web connector is a workspace connector of kind `web`** with one operation,
   `fetch(url)`, and 1 to 10 exact host names. Only an owner creates or revises it.
3. **Each revision is a Lambda target on the shared tool gateway.** Versions pin it like
   an OpenAPI revision, so Cedar, the kill switch, drift detection, the audit log and the
   20 KB result cap apply unchanged.
4. **Hosts belong to the target.** A Lambda target is told the gateway, target and tool
   name, never the caller. The backend writes the hosts to `cordin-<stage>-web-hosts`
   under the target's never-reused name before it creates the target. They never change,
   and they are removed with the target.
5. **The `cordin-<stage>-web-fetch` Lambda enforces, on the first URL and on every
   redirect:**
   - `https`, port 443, no user info, a host on the list;
   - every resolved address public (NAT64 and Teredo refused, 6to4 unwrapped);
   - the connection goes to the address that was checked, with the host's name for TLS;
   - at most 3 redirects, 15 s in total, 1 MB read;
   - text responses only, returned as visible text of at most 15,000 bytes;
   - no cookies, credentials or trace headers.
6. **The function can do little.** It reads the hosts table and writes its own logs. It
   is not in a VPC. It logs the host, status and size, never paths, queries or pages.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| The built-in `web_fetch` with host rules in the hook | A redirect goes around the rules (F76) |
| The hook follows redirects first, then allows the call | A site can answer the hook and `web_fetch` differently |
| Offer `web_fetch` and document the risk | It reaches services inside the VM that holds the agent role's credentials |
| No web reading | Removes a common need that can be met safely |
| Builders list hosts in the agent spec | The Lambda cannot tell which agent called, and reach is an owner's decision |
| A third-party fetch or search API | Sends every URL to another company and needs a key and a bill |

## Evidence

- Live: `docs/research/task-11/findings-11.md` F76–F78.
- [Gateway Lambda targets](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-add-target-lambda.html).

## Consequences

- Agents can read pages from listed hosts, pinned per version and stopped by the kill
  switch.
- Changing the host list means a new revision and a new published version.
- A listed site can receive data in a URL's path or query. List only sites that may see
  what the agent sees.
- Page text is untrusted input to the model and can carry instructions.
- No JavaScript runs, so pages that render in the browser return little text.
- Subdomains and `www.` variants are separate hosts and must be listed.
- Cordin owns this code: a fix means a redeploy of one stack.
- Cost: one Lambda invocation per fetch and a few bytes of DynamoDB. Nothing idle.

## Open uncertainties

- Whether real sites refuse the `CordinWebFetch/1.0` user agent or Lambda's addresses.
- Sites that compress although asked not to are refused.

## Acceptance test

- `infra/tests/test_web_fetch.py` (URL, address and redirect rules),
  `test_web_fetch_stack.py`, `test_tool_filter.py::test_a_web_connector_result_is_capped_not_withheld`
- `backend/tests/unit/test_web_connectors.py`, the web connector tests in
  `backend/tests/db/test_connectors_api.py`
- Live: `backend/spikes/t11b_web.py`
