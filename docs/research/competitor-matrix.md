# Competitor matrix (R5)

Cordin next to Workato, n8n and Microsoft Copilot Studio on publishing, versioning,
approvals, credentials, multi-tenancy and run history.

**Read this first**

- Checked 2026-12-29. The vendors' columns come from their own documentation. Nothing about
  them was tried in their products.
- **"Not stated" means the pages read did not say.** It does not mean the product lacks it.
- Many features below need a paid plan or are in preview, and all three change quickly.
  Check the linked page before repeating a claim.
- Products compared: Workato Agent Studio ("genies"), n8n agents (and workflows where the
  docs speak only of them), and Copilot Studio's Microsoft Copilot harness, with the
  standard harness where noted. The Customer Conversation harness was not read.
- Cordin's column comes from its code and live tests.

## Summary

| | Cordin | Workato | n8n | Copilot Studio |
|---|---|---|---|---|
| Draft and published kept apart | Yes | Not stated for genies | Yes | Yes |
| Tests that can block going live | Yes, when the agent has test cases | Not stated | Not stated for agents | Through a custom pipeline gate; no built-in one found |
| Rollback | One step back, or publish any older version again | Skill restore; deployment rollback | Restore from publish history | Redeploy through pipelines; CLI restore (preview) |
| Approval before going live | Optional, by another owner | Deployment review (private beta) | Workflow reviews (Enterprise, preview) | Pipeline approvals; catalogue approval |
| End user's own account for tools | GitHub only | Yes, OAuth 2.0 | Enterprise, preview | Yes, on some channels |
| Run content kept | 30 days, if the agent records runs | 90 days | Sessions; retention not stated | 28 days in Monitor |

## 1. Publishing

- **Cordin.** A draft becomes an immutable version. Publishing builds a deployment with its
  own AgentCore harness (about 4 minutes), runs the version's test cases, then moves a
  pointer. Called over the API, by members or API keys, as JSON or a stream. No chat
  channels, no MCP endpoint, no web UI. A failed test case holds the version until an owner
  overrides with a recorded reason. An agent with no test cases is not gated.
- **Workato.** Genies are started or stopped; the pages read
  [did not describe a draft and published pair](https://docs.workato.com/en/agentic/agent-studio/faqs.md).
  Called from Slack, Teams, Workato GO, a
  [REST API](https://docs.workato.com/en/agentic/agent-studio/chat-interface/headless-api.md),
  recipes or [MCP](https://docs.workato.com/en/agentic/agent-studio/chat-interface/chat-interface.md).
  [Test mode](https://docs.workato.com/en/agentic/agent-studio/test-genie.md) is manual and
  acts on live systems. A required test before going live was not stated.
- **n8n.** Agents have a
  [draft and a published version](https://docs.n8n.io/build/build-and-manage-agents.md), and
  only the published one runs in production. Reached through n8n Chat, channels including an
  [API channel](https://docs.n8n.io/build/build-and-manage-agents/api.md) (preview),
  schedules and workflows. A required evaluation before publishing was not stated.
- **Copilot Studio.** Publishing
  [creates a live version of the draft](https://learn.microsoft.com/en-us/microsoft-copilot-studio/agents-experience/publication-fundamentals-publish-channels).
  Many channels and an SDK; MCP and A2A are
  [in preview](https://learn.microsoft.com/en-us/microsoft-copilot-studio/agents-experience/publication-channels-overview).
  Evaluations are optional; a deployment can be gated with
  [a custom pipeline and the Copilot Agent Kit](https://learn.microsoft.com/en-us/microsoft-copilot-studio/guidance/kit-agent-review-pipeline).

## 2. Versioning and rollback

- **Cordin.** Numbered immutable versions that pin connector revisions. Rollback moves the
  pointer to the previous deployment without a build (11.6 s measured, Task 9). Any older
  version can be published again. Connector keys and budgets are not versioned.
- **Workato.** [Skills have a version history](https://docs.workato.com/en/agentic/skills/version-management.md);
  restoring one affects every genie that uses it at its next call. Environments offer
  [rollback to a previous deployment](https://docs.workato.com/en/features/environments.md)
  on some plans. A version list for a whole genie was not stated.
- **n8n.** Every publish of an agent
  [adds to a history that can be restored](https://docs.n8n.io/build/build-and-manage-agents.md).
  [Workflow history](https://docs.n8n.io/build/manage-workflows/view-change-history.md) beyond
  24 hours depends on the plan.
- **Copilot Studio.** [Each publish makes a new version](https://learn.microsoft.com/en-us/microsoft-copilot-studio/agents-experience/publication-fundamentals-publish-channels).
  Going back is done by
  [redeploying an older solution through pipelines](https://learn.microsoft.com/en-us/power-platform/alm/redeploy-past-solution-versions)
  or [with the CLI](https://learn.microsoft.com/en-us/copilot/managed-runtime/developer/agents/cli/deploy)
  (preview). Some settings are
  [not part of a solution](https://learn.microsoft.com/en-us/microsoft-copilot-studio/guidance/alm).

## 3. Approval before going live

Approving an agent's actions while it runs is a different feature and is not compared here.

- **Cordin.** A workspace setting, off by default. When on, an owner other than the
  publisher must approve, and self-approval is refused.
- **Workato.** A workspace can
  [require review of deployments](https://docs.workato.com/en/features/environments/reviews-approvals.md)
  (private beta); one approval is enough. Whether an author may approve their own was not
  stated.
- **n8n.** [Workflow reviews](https://docs.n8n.io/build/manage-workflows/workflow-reviews.md)
  (Enterprise, preview) can be mandatory, but instance and project admins can approve their
  own. They do not cover credentials or variables. An approval step for publishing an agent
  was not stated; [project admins and editors publish](https://docs.n8n.io/build/build-and-manage-agents.md).
- **Copilot Studio.** Pipelines can hold
  [delegated deployments until approved](https://learn.microsoft.com/en-us/power-platform/alm/delegated-deployments-setup),
  and target environments need
  [premium licensing](https://learn.microsoft.com/en-us/power-platform/alm/pipelines). With the
  standard harness, adding an agent to the organisation's catalogue needs
  [admin approval](https://learn.microsoft.com/en-us/microsoft-copilot-studio/publication-add-bot-to-microsoft-teams).
  A rule that the approver differs from the author was not stated.

## 4. Credentials for tools

- **Cordin.** A shared API key per connector, in Secrets Manager. The member's own account
  for one catalog connector, GitHub (read-only); such agents cannot be called with an API
  key or have test cases.
- **Workato.** A shared connection or
  [the end user's own](https://docs.workato.com/en/agentic/agent-studio/verified-user-access.md),
  chosen per skill action. The second needs OAuth 2.0 authorization code, and does not work
  when the genie is called over MCP or as a recipe task.
- **n8n.** Agent tools use
  [the credentials attached to them](https://docs.n8n.io/build/build-and-manage-agents.md).
  [Per-user credentials](https://docs.n8n.io/administer/manage-credentials/end-user-credentials.md)
  (Enterprise, preview, OAuth only) are described for workflows; standalone agents are not
  mentioned.
- **Copilot Studio.** The author's credentials or
  [the user's own](https://learn.microsoft.com/en-us/microsoft-copilot-studio/configure-enduser-authentication),
  per tool, with a connect prompt in the chat. Some channels do not support the second.

## 5. Multi-tenancy and access

- **Cordin.** Workspaces with owner, builder and viewer roles, in one AWS account, with a
  cross-tenant test suite over every `/v1` route. Sign-up is by invitation on the hosted
  API. No development, test and production environments.
- **Workato.** [Environments](https://docs.workato.com/en/features/environments.md) and
  projects with separate roles; skills and genies can be
  [shared across projects](https://docs.workato.com/en/agentic/agent-studio/faqs.md).
  Embedded partners get
  [a workspace per customer](https://docs.workato.com/en/oem/workspace-structure.md).
- **n8n.** [Projects separate access](https://docs.n8n.io/administer/manage-users-and-access/organize-work-in-projects.md);
  [environments are separate instances](https://docs.n8n.io/administer/environments.md). The
  [community licence limits offering n8n to clients](https://docs.n8n.io/n8n-community-license/community-license/license-faq.md).
- **Copilot Studio.** [Power Platform environments](https://learn.microsoft.com/en-us/power-platform/admin/environments-overview)
  within a Microsoft Entra tenant;
  [cross-tenant use](https://learn.microsoft.com/en-us/microsoft-copilot-studio/multi-tenant-overview)
  is a preview with limits. Separating customers inside one tenant was not stated.

## 6. Run history and audit

- **Cordin.** A run records who, which version, status, tokens, estimated cost and why it
  stopped, for 90 days. An agent that records runs also keeps the message, answer and
  shortened tool calls for 30 days, readable only by the person who ran it. Governance
  changes go to an audit log, written in the same transaction, kept 400 days. No export or
  log streaming.
- **Workato.** [Conversations](https://docs.workato.com/en/agentic/agent-studio/conversations.md)
  show each action's inputs and outputs;
  [content is purged after 90 days](https://docs.workato.com/en/agentic/agent-studio/data.md).
  An [activity audit log](https://docs.workato.com/en/features/activity-audit-log.md) keeps
  one year on some plans; no genie events were found in its
  [event reference](https://docs.workato.com/en/features/activity-audit-log-reference.md).
- **n8n.** Agent [sessions](https://docs.n8n.io/build/build-and-manage-agents.md) keep
  messages and tools used; their retention was not stated.
  [Log streaming](https://docs.n8n.io/administer/observe-and-log/stream-logs-to-external-systems.md)
  is Enterprise.
- **Copilot Studio.** [Monitor](https://learn.microsoft.com/en-us/microsoft-copilot-studio/agents-experience/analytics-overview)
  shows transcripts and tool calls for 28 days;
  [Dataverse transcripts](https://learn.microsoft.com/en-us/microsoft-copilot-studio/analytics-transcripts-powerapps)
  default to 30. Maker actions appear in
  [Microsoft Purview](https://learn.microsoft.com/en-us/microsoft-copilot-studio/security-and-governance).
  Microsoft's pages disagree on
  [whether these agents write Dataverse transcripts](https://learn.microsoft.com/en-us/microsoft-copilot-studio/admin-transcript-controls).

## What this means for Cordin

**Behind all three:** no web UI or visual builder, no chat channels, very few connectors, one
per-user connector, no environments, and no export or log streaming of run history.

**Where it holds up:** a test gate, approval by a second owner and rollback are parts of one
publish flow (the gate needs test cases; the approval is a setting). In the pages read, the
others offer parts of this on higher plans, in preview, or through tools you assemble.
That is a statement about documentation read on one day, not a test of their products. It
also leaves out what they do far better, such as connectors and channels.

**Gap worth closing first,** because a user would feel it: a second per-user connector.
