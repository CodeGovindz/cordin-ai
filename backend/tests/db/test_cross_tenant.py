"""Cross-tenant security suite (plan: starts in Task 5, grows with every resource type).

Workspace A holds one of every resource. An outsider, signed in with their own workspace,
calls every `/v1` route aimed at A's resources: through the `X-Workspace-Id` header,
through A's path, and with A's IDs inside their own workspace. Nothing of A's may come
back, and nothing of A's may change.

`test_every_v1_route_is_covered` fails when a route is added without a case here, so
the suite has to grow with the API.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from httpx2 import Response

from cordin.api.security import WORKSPACE_HEADER
from cordin.domain.runs import Run, RunKind, RunStatus, new_run_id
from cordin.repositories.runs import RunRepository
from tests.db.test_workspaces_api import invite_and_join
from tests.support.agents import spec_payload
from tests.support.auth import FakeCognito, SignedIn, sign_in
from tests.support.dynamodb import TABLE, LocalDynamo
from tests.support.tools import connector_payload, openapi_doc


@dataclass
class Victim:
    owner: SignedIn
    member: SignedIn
    workspace_id: str
    agent_id: str
    run_id: str
    invite_id: str
    deployment_id: str
    key_id: str
    connector_id: str

    @property
    def secrets(self) -> list[str]:
        return [
            self.agent_id,
            self.run_id,
            self.invite_id,
            self.deployment_id,
            self.key_id,
            self.connector_id,
            self.member.sub,
            "Acme secret",
            "sk-test-not-a-real-key",
        ]


@pytest.fixture
def victim(auth_app: FastAPI, cognito: FakeCognito, dynamodb_local: LocalDynamo) -> Victim:
    owner = sign_in(auth_app, cognito)
    ws = owner.client.post("/v1/workspaces", json={"name": "Acme secret"}).json()["id"]
    owner.client.headers[WORKSPACE_HEADER] = ws
    agent = owner.client.post("/v1/agents", json=spec_payload(name="Acme secret agent")).json()
    run = Run(
        id=new_run_id(),
        tenant_id=ws,
        agent_id=agent["id"],
        agent_revision=1,
        kind=RunKind.TEST_CHAT,
        runner="local",
        status=RunStatus.RUNNING,
        started_at=datetime.now(UTC),
    )
    RunRepository(dynamodb_local.client, TABLE).create(run)
    member = invite_and_join(owner, auth_app, cognito, "builder", workspace=ws)
    invite = owner.client.post(
        f"/v1/workspaces/{ws}/invites", json={"email": "pending@example.com", "role": "viewer"}
    ).json()
    created = owner.client.post(f"/v1/agents/{agent['id']}/versions", headers={"If-Match": '"1"'})
    assert created.status_code == 201, created.text
    published = owner.client.post(f"/v1/agents/{agent['id']}/deployments", json={"version": 1})
    assert published.json()["state"] == "live", published.text
    key = owner.client.post(
        f"/v1/workspaces/{ws}/api-keys",
        json={"name": "Acme secret key", "agent_ids": [agent["id"]]},
    )
    assert key.status_code == 201, key.text
    connector = owner.client.post(
        f"/v1/workspaces/{ws}/connectors", json=connector_payload(name="Acme secret API")
    )
    assert connector.status_code == 201, connector.text
    github = owner.client.put(f"/v1/workspaces/{ws}/catalog/github")
    assert github.status_code == 200, github.text
    return Victim(
        owner,
        member,
        ws,
        agent["id"],
        run.id,
        invite["id"],
        published.json()["id"],
        key.json()["id"],
        connector.json()["id"],
    )


@pytest.fixture
def outsider(auth_app: FastAPI, cognito: FakeCognito) -> TestClient:
    return sign_in(auth_app, cognito).client


Attack = Callable[[TestClient, Victim], list[Response]]


def both_ways(
    method: str, path: str, *, headers: dict[str, str] | None = None, **kwargs: object
) -> Attack:
    """Aimed at A through the header, and with A's IDs inside the outsider's workspace."""

    def attack(c: TestClient, v: Victim) -> list[Response]:
        url = path.format(agent=v.agent_id, run=v.run_id, deployment=v.deployment_id)
        extra = headers or {}
        return [
            c.request(method, url, headers={**extra, WORKSPACE_HEADER: v.workspace_id}, **kwargs),  # type: ignore[arg-type]
            c.request(method, url, headers=extra, **kwargs),  # type: ignore[arg-type]
        ]

    return attack


def via_path(method: str, path: str, **kwargs: object) -> Attack:
    def attack(c: TestClient, v: Victim) -> list[Response]:
        url = path.format(
            ws=v.workspace_id,
            member=v.member.sub,
            invite=v.invite_id,
            key=v.key_id,
            connector=v.connector_id,
        )
        return [c.request(method, url, **kwargs)]  # type: ignore[arg-type]

    return attack


def connector_in_own_workspace(method: str, suffix: str = "", **kwargs: object) -> Attack:
    """A's connector ID, inside the outsider's own workspace."""

    def attack(c: TestClient, v: Victim) -> list[Response]:
        own_ws = c.get("/v1/me").json()["default_workspace_id"]
        url = f"/v1/workspaces/{own_ws}/connectors/{v.connector_id}{suffix}"
        return [c.request(method, url, **kwargs)]  # type: ignore[arg-type]

    return attack


def both(*attacks: Attack) -> Attack:
    def attack(c: TestClient, v: Victim) -> list[Response]:
        return [r for a in attacks for r in a(c, v)]

    return attack


def attach_victims_connector(c: TestClient, v: Victim) -> list[Response]:
    """An agent in the outsider's own workspace that lists A's connector, and one that
    uses GitHub, which only A's workspace turned on."""
    attempts = []
    for tools in (
        [{"connector_id": v.connector_id, "operations": ["getAnything"]}],
        [{"catalog": "github", "operations": ["getAuthenticatedUser"]}],
    ):
        attempts.append(c.post("/v1/agents", json={**spec_payload(), "tools": tools}))
    return attempts


def accept_victims_invite(c: TestClient, v: Victim) -> list[Response]:
    return [c.post(f"/v1/me/invites/{v.invite_id}/accept")]


def invoke_with_own_key(c: TestClient, v: Victim) -> list[Response]:
    """The outsider's session, then a valid key from the outsider's own workspace."""
    url = f"/v1/agents/{v.agent_id}/invoke"
    attempts = both_ways("POST", url, json={"message": "x"})(c, v)
    own_ws = c.get("/v1/me").json()["default_workspace_id"]
    own_agent = c.post("/v1/agents", json=spec_payload()).json()["id"]
    key = c.post(
        f"/v1/workspaces/{own_ws}/api-keys", json={"name": "mine", "agent_ids": [own_agent]}
    ).json()["key"]
    with TestClient(c.app) as bare:  # no session cookie: the key alone
        auth = {"Authorization": f"Bearer {key}"}
        attempts.append(bare.post(url, json={"message": "x"}, headers=auth))
        attempts.append(
            bare.post(
                url,
                json={"message": "x"},
                headers={**auth, WORKSPACE_HEADER: v.workspace_id},
            )
        )
    return attempts


ATTACKS: dict[tuple[str, str], Attack] = {
    ("GET", "/v1/agents"): both_ways("GET", "/v1/agents"),
    ("POST", "/v1/agents"): both_ways("POST", "/v1/agents", json=spec_payload()),
    ("GET", "/v1/agents/{agent_id}"): both_ways("GET", "/v1/agents/{agent}"),
    ("PUT", "/v1/agents/{agent_id}"): both_ways(
        "PUT", "/v1/agents/{agent}", json=spec_payload(name="pwned"), headers={"If-Match": '"1"'}
    ),
    ("DELETE", "/v1/agents/{agent_id}"): both_ways("DELETE", "/v1/agents/{agent}"),
    ("POST", "/v1/agents/{agent_id}/test-chat"): both_ways(
        "POST", "/v1/agents/{agent}/test-chat", json={"message": "x"}
    ),
    ("GET", "/v1/runs/{run_id}"): both_ways("GET", "/v1/runs/{run}"),
    ("GET", "/v1/runs/{run_id}/transcript"): both_ways("GET", "/v1/runs/{run}/transcript"),
    ("GET", "/v1/agents/{agent_id}/runs"): both_ways("GET", "/v1/agents/{agent}/runs"),
    ("GET", "/v1/workspaces/{workspace_id}"): via_path("GET", "/v1/workspaces/{ws}"),
    ("GET", "/v1/workspaces/{workspace_id}/members"): via_path(
        "GET", "/v1/workspaces/{ws}/members"
    ),
    ("PATCH", "/v1/workspaces/{workspace_id}/members/{user_id}"): via_path(
        "PATCH", "/v1/workspaces/{ws}/members/{member}", json={"role": "owner"}
    ),
    ("DELETE", "/v1/workspaces/{workspace_id}/members/{user_id}"): via_path(
        "DELETE", "/v1/workspaces/{ws}/members/{member}"
    ),
    ("POST", "/v1/workspaces/{workspace_id}/invites"): via_path(
        "POST", "/v1/workspaces/{ws}/invites", json={"email": "me@example.com", "role": "owner"}
    ),
    ("GET", "/v1/workspaces/{workspace_id}/invites"): via_path(
        "GET", "/v1/workspaces/{ws}/invites"
    ),
    ("DELETE", "/v1/workspaces/{workspace_id}/invites/{invite_id}"): via_path(
        "DELETE", "/v1/workspaces/{ws}/invites/{invite}"
    ),
    ("POST", "/v1/me/invites/{invite_id}/accept"): accept_victims_invite,
    ("GET", "/v1/workspaces/{workspace_id}/usage"): via_path("GET", "/v1/workspaces/{ws}/usage"),
    ("PUT", "/v1/workspaces/{workspace_id}/settings"): via_path(
        "PUT", "/v1/workspaces/{ws}/settings", json={"require_approval": True}
    ),
    ("GET", "/v1/workspaces/{workspace_id}/audit"): via_path("GET", "/v1/workspaces/{ws}/audit"),
    ("POST", "/v1/agents/{agent_id}/versions"): both_ways(
        "POST", "/v1/agents/{agent}/versions", headers={"If-Match": '"1"'}
    ),
    ("GET", "/v1/agents/{agent_id}/versions"): both_ways("GET", "/v1/agents/{agent}/versions"),
    ("GET", "/v1/agents/{agent_id}/versions/{number}"): both_ways(
        "GET", "/v1/agents/{agent}/versions/1"
    ),
    ("POST", "/v1/agents/{agent_id}/deployments"): both_ways(
        "POST", "/v1/agents/{agent}/deployments", json={"version": 1}
    ),
    ("GET", "/v1/agents/{agent_id}/deployments"): both_ways(
        "GET", "/v1/agents/{agent}/deployments"
    ),
    ("GET", "/v1/agents/{agent_id}/deployments/{deployment_id}"): both_ways(
        "GET", "/v1/agents/{agent}/deployments/{deployment}"
    ),
    ("POST", "/v1/agents/{agent_id}/deployments/{deployment_id}/approve"): both_ways(
        "POST", "/v1/agents/{agent}/deployments/{deployment}/approve"
    ),
    ("POST", "/v1/agents/{agent_id}/deployments/{deployment_id}/reject"): both_ways(
        "POST", "/v1/agents/{agent}/deployments/{deployment}/reject", json={}
    ),
    ("POST", "/v1/agents/{agent_id}/rollback"): both_ways("POST", "/v1/agents/{agent}/rollback"),
    ("POST", "/v1/agents/{agent_id}/invoke"): invoke_with_own_key,
    ("POST", "/v1/workspaces/{workspace_id}/api-keys"): via_path(
        "POST", "/v1/workspaces/{ws}/api-keys", json={"name": "x", "agent_ids": ["agt_" + "0" * 32]}
    ),
    ("GET", "/v1/workspaces/{workspace_id}/api-keys"): via_path(
        "GET", "/v1/workspaces/{ws}/api-keys"
    ),
    ("DELETE", "/v1/workspaces/{workspace_id}/api-keys/{key_id}"): via_path(
        "DELETE", "/v1/workspaces/{ws}/api-keys/{key}"
    ),
    ("PUT", "/v1/workspaces/{workspace_id}/budget"): via_path(
        "PUT", "/v1/workspaces/{ws}/budget", json={"monthly_micro_usd": 0}
    ),
    ("GET", "/v1/agents/{agent_id}/drift"): both_ways("GET", "/v1/agents/{agent}/drift"),
    ("GET", "/v1/agents/{agent_id}/test-cases"): both_ways("GET", "/v1/agents/{agent}/test-cases"),
    ("PUT", "/v1/agents/{agent_id}/test-cases"): both_ways(
        "PUT", "/v1/agents/{agent}/test-cases", json={"cases": []}
    ),
    ("POST", "/v1/agents/{agent_id}/deployments/{deployment_id}/override"): both_ways(
        "POST", "/v1/agents/{agent}/deployments/{deployment}/override", json={"reason": "x"}
    ),
    ("GET", "/v1/agents/{agent_id}/deployments/{deployment_id}/report"): both_ways(
        "GET", "/v1/agents/{agent}/deployments/{deployment}/report"
    ),
    ("POST", "/v1/agents/{agent_id}/deployments/{deployment_id}/test-chat"): both_ways(
        "POST", "/v1/agents/{agent}/deployments/{deployment}/test-chat", json={"message": "x"}
    ),
    ("POST", "/v1/workspaces/{workspace_id}/connectors"): both(
        via_path("POST", "/v1/workspaces/{ws}/connectors", json=connector_payload()),
        attach_victims_connector,
    ),
    ("GET", "/v1/workspaces/{workspace_id}/connectors"): via_path(
        "GET", "/v1/workspaces/{ws}/connectors"
    ),
    ("GET", "/v1/workspaces/{workspace_id}/connectors/{connector_id}"): both(
        via_path("GET", "/v1/workspaces/{ws}/connectors/{connector}"),
        connector_in_own_workspace("GET"),
    ),
    ("POST", "/v1/workspaces/{workspace_id}/connectors/{connector_id}/revisions"): both(
        via_path(
            "POST",
            "/v1/workspaces/{ws}/connectors/{connector}/revisions",
            json={"openapi": openapi_doc(["pwned"])},
        ),
        connector_in_own_workspace("POST", "/revisions", json={"openapi": openapi_doc(["pwned"])}),
    ),
    ("PUT", "/v1/workspaces/{workspace_id}/connectors/{connector_id}/key"): both(
        via_path(
            "PUT", "/v1/workspaces/{ws}/connectors/{connector}/key", json={"api_key": "stolen"}
        ),
        connector_in_own_workspace("PUT", "/key", json={"api_key": "stolen"}),
    ),
    ("DELETE", "/v1/workspaces/{workspace_id}/connectors/{connector_id}"): both(
        via_path("DELETE", "/v1/workspaces/{ws}/connectors/{connector}"),
        connector_in_own_workspace("DELETE"),
    ),
    ("PUT", "/v1/workspaces/{workspace_id}/connectors/{connector_id}/block"): both(
        via_path("PUT", "/v1/workspaces/{ws}/connectors/{connector}/block", json={}),
        connector_in_own_workspace("PUT", "/block", json={}),
    ),
    ("GET", "/v1/workspaces/{workspace_id}/connectors/{connector_id}/documents"): both(
        via_path("GET", "/v1/workspaces/{ws}/connectors/{connector}/documents"),
        connector_in_own_workspace("GET", "/documents"),
    ),
    ("PUT", "/v1/workspaces/{workspace_id}/connectors/{connector_id}/documents/{name}"): both(
        via_path(
            "PUT",
            "/v1/workspaces/{ws}/connectors/{connector}/documents/pwned.txt",
            content=b"pwned",
        ),
        connector_in_own_workspace("PUT", "/documents/pwned.txt", content=b"pwned"),
    ),
    ("DELETE", "/v1/workspaces/{workspace_id}/connectors/{connector_id}/documents/{name}"): both(
        via_path("DELETE", "/v1/workspaces/{ws}/connectors/{connector}/documents/pwned.txt"),
        connector_in_own_workspace("DELETE", "/documents/pwned.txt"),
    ),
    ("POST", "/v1/agents/{agent_id}/conversations"): both_ways(
        "POST", "/v1/agents/{agent}/conversations"
    ),
    ("GET", "/v1/agents/{agent_id}/conversations"): both_ways(
        "GET", "/v1/agents/{agent}/conversations"
    ),
    ("GET", "/v1/agents/{agent_id}/conversations/{conversation_id}"): both_ways(
        "GET", "/v1/agents/{agent}/conversations/cnv_00000000000000000000000000000000"
    ),
    ("DELETE", "/v1/agents/{agent_id}/conversations/{conversation_id}"): both_ways(
        "DELETE", "/v1/agents/{agent}/conversations/cnv_00000000000000000000000000000000"
    ),
    ("GET", "/v1/agents/{agent_id}/memory"): both_ways("GET", "/v1/agents/{agent}/memory"),
    ("DELETE", "/v1/agents/{agent_id}/memory"): both_ways("DELETE", "/v1/agents/{agent}/memory"),
    ("DELETE", "/v1/agents/{agent_id}/memory/{record_id}"): both_ways(
        "DELETE", "/v1/agents/{agent}/memory/mem-1"
    ),
    ("DELETE", "/v1/workspaces/{workspace_id}/connectors/{connector_id}/block"): both(
        via_path("DELETE", "/v1/workspaces/{ws}/connectors/{connector}/block"),
        connector_in_own_workspace("DELETE", "/block"),
    ),
    ("GET", "/v1/workspaces/{workspace_id}/catalog"): via_path(
        "GET", "/v1/workspaces/{ws}/catalog"
    ),
    ("PUT", "/v1/workspaces/{workspace_id}/catalog/{catalog_id}"): via_path(
        "PUT", "/v1/workspaces/{ws}/catalog/github"
    ),
    ("DELETE", "/v1/workspaces/{workspace_id}/catalog/{catalog_id}"): via_path(
        "DELETE", "/v1/workspaces/{ws}/catalog/github"
    ),
}

# Routes that act only on the caller's own account, with no tenant-owned input.
OWN_ACCOUNT_ONLY = {
    ("GET", "/v1/me"),
    ("GET", "/v1/me/identities"),
    ("POST", "/v1/me/identities/google"),
    ("DELETE", "/v1/me/identities/google"),
    ("GET", "/v1/me/invites"),
    ("POST", "/v1/me/connections/{catalog_id}/reconnect"),  # the caller's own account
    ("GET", "/v1/workspaces"),
    ("POST", "/v1/workspaces"),
}


# Routes anyone may call: no sign-in, and nothing tenant-owned in or out.
PUBLIC = {("POST", "/v1/waitlist")}


def test_every_v1_route_is_covered(auth_app: FastAPI) -> None:
    # FastAPI 0.165 nests included routers, so app.routes does not list them flat; the
    # OpenAPI document does. (Hidden routes would escape this check: none is under /v1,
    # and test_no_hidden_v1_routes keeps it so.)
    paths = auth_app.openapi()["paths"]
    routes = {
        (method.upper(), path)
        for path, operations in paths.items()
        if path.startswith("/v1")
        for method in operations
    }
    missing = routes - set(ATTACKS) - OWN_ACCOUNT_ONLY - PUBLIC
    stale = (set(ATTACKS) | OWN_ACCOUNT_ONLY | PUBLIC) - routes
    assert not missing, f"add a cross-tenant case for: {sorted(missing)}"
    assert not stale, f"remove cases for routes that no longer exist: {sorted(stale)}"


def _all_routes(
    routes: Any, prefix: str = "", shown: bool = True
) -> Iterator[tuple[str, str, bool]]:
    """(method, path, in OpenAPI) for every route, through FastAPI 0.165's included
    routers (`original_router` and `include_context` are its internals; the test below
    fails if this walk stops finding the routes OpenAPI lists)."""
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            ctx = route.include_context
            yield from _all_routes(
                inner.routes, prefix + ctx.prefix, shown and ctx.include_in_schema
            )
        elif isinstance(route, APIRoute):
            for method in route.methods or ():
                yield method, prefix + route.path, shown and route.include_in_schema


def test_no_hidden_v1_routes(auth_app: FastAPI) -> None:
    """A route hidden from OpenAPI would escape the coverage check above (Task 10d: walks
    the routes instead of searching source lines, which missed split decorators)."""
    found = list(_all_routes(auth_app.router.routes))
    hidden = sorted((m, p) for m, p, shown in found if p.startswith("/v1") and not shown)
    assert not hidden, f"hidden /v1 routes: {hidden}"
    walked = {(m, p) for m, p, _ in found if p.startswith("/v1")}
    listed = {
        (method.upper(), path)
        for path, operations in auth_app.openapi()["paths"].items()
        if path.startswith("/v1")
        for method in operations
    }
    assert walked == listed


@pytest.mark.parametrize("route", sorted(ATTACKS), ids=lambda r: f"{r[0]} {r[1]}")
def test_outsider_gets_nothing_of_another_workspace(
    route: tuple[str, str], victim: Victim, outsider: TestClient
) -> None:
    for resp in ATTACKS[route](outsider, victim):
        body = resp.text
        for secret in victim.secrets:
            assert secret not in body, f"{route} leaked {secret!r}: {resp.status_code} {body[:200]}"
        if resp.status_code < 300:
            # Only acting in the outsider's own workspace may succeed (e.g. listing it).
            assert resp.request.headers.get(WORKSPACE_HEADER) is None, (route, resp.status_code)
        else:
            assert resp.status_code in (404, 422), (route, resp.status_code, body[:200])


def test_nothing_of_the_victim_changed(victim: Victim, outsider: TestClient) -> None:
    for attack in ATTACKS.values():
        attack(outsider, victim)
    owner = victim.owner.client

    agent = owner.get(f"/v1/agents/{victim.agent_id}")
    assert (agent.status_code, agent.json()["revision"]) == (200, 1)
    assert owner.get(f"/v1/runs/{victim.run_id}").status_code == 200
    members = owner.get(f"/v1/workspaces/{victim.workspace_id}/members").json()["items"]
    assert {(m["user_id"], m["role"]) for m in members} == {
        (victim.owner.sub, "owner"),
        (victim.member.sub, "builder"),
    }
    invites = owner.get(f"/v1/workspaces/{victim.workspace_id}/invites").json()["items"]
    assert [i["id"] for i in invites] == [victim.invite_id]
    usage = owner.get(f"/v1/workspaces/{victim.workspace_id}/usage").json()
    assert usage["workspace"]["budget_micro_usd"] == 1_000_000
    published = owner.get(f"/v1/agents/{victim.agent_id}/deployments").json()
    assert (published["live"], published["previous"], published["candidate"]) == (
        victim.deployment_id,
        None,
        None,
    )
    versions = owner.get(f"/v1/agents/{victim.agent_id}/versions").json()["items"]
    assert [v["number"] for v in versions] == [1]
    detail = owner.get(f"/v1/workspaces/{victim.workspace_id}").json()
    assert detail["require_approval"] is False
    keys = owner.get(f"/v1/workspaces/{victim.workspace_id}/api-keys").json()["items"]
    assert [(k["id"], k["status"]) for k in keys] == [(victim.key_id, "active")]
    connector = owner.get(
        f"/v1/workspaces/{victim.workspace_id}/connectors/{victim.connector_id}"
    ).json()
    assert (connector["current_revision"], connector["deleting"]) == (1, False)
    assert (connector["blocked_all"], connector["blocked_operations"]) == (False, [])
    assert [r["number"] for r in connector["revisions"]] == [1]
    app: FastAPI = owner.app  # type: ignore[assignment]
    tools = app.state.connectors._backend  # the FakeTools behind this app
    assert tools.keys[(victim.workspace_id, victim.connector_id)].startswith("sk-test-")
    catalog = owner.get(f"/v1/workspaces/{victim.workspace_id}/catalog").json()["items"]
    assert [(c["id"], c["enabled"]) for c in catalog] == [("github", True)]
