"""Catalog connectors: per-user OAuth APIs that Cordin defines (Task 10b, ADR-0004b).

A catalog connector acts as the member who runs the agent, with that member's own
account (their GitHub), never a shared one. Cordin owns the OAuth app and the schema;
workspace owners only turn a connector on, and builders pick its operations.

- Each catalog version is one gateway target on the per-user tool gateway, named
  `<id>v<version>` and never changed. A schema change is a new version, so published
  agent versions keep what they pinned (ADR-0005).
- Scopes are the least each operation set needs. The GitHub connector is read-only and
  asks for `read:user` only (owner's choice 1 a): public repositories and issues need
  no scope.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from cordin.domain.connectors import Operation

CATALOG_ID_PATTERN: Final = r"^[a-z][a-z0-9]{1,30}$"
USER_GATEWAY_TOOL_NAME: Final = "user"  # the harness tool entry for the per-user gateway


@dataclass(frozen=True, slots=True)
class CatalogConnector:
    id: str
    name: str  # shown on the Consent Portal too
    description: str
    version: int
    scopes: tuple[str, ...]
    document: Mapping[str, Any]
    operations: tuple[Operation, ...]

    @property
    def target_name(self) -> str:
        return f"{self.id}v{self.version}"

    @property
    def canonical_schema(self) -> str:
        return json.dumps(dict(self.document), sort_keys=True, separators=(",", ":"))

    @property
    def schema_sha256(self) -> str:
        return hashlib.sha256(self.canonical_schema.encode()).hexdigest()

    def operation(self, operation_id: str) -> Operation | None:
        return next((o for o in self.operations if o.operation_id == operation_id), None)


def _repo_params() -> list[dict[str, Any]]:
    return [
        {"name": "owner", "in": "path", "required": True, "schema": {"type": "string"}},
        {"name": "repo", "in": "path", "required": True, "schema": {"type": "string"}},
    ]


_PER_PAGE: Final = {
    "name": "per_page",
    "in": "query",
    "required": False,
    "description": "Results per page, at most 30",
    "schema": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
}


def _ok(schema: dict[str, Any]) -> dict[str, Any]:
    return {"200": {"description": "OK", "content": {"application/json": {"schema": schema}}}}


def _ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


def _props(*names: str, **typed: Any) -> dict[str, Any]:
    props: dict[str, Any] = {n: {"type": "string"} for n in names}
    return {"type": "object", "properties": {**props, **typed}}


# What the model sees of each GitHub response (Task 10c): the tool filter drops every
# field not listed, such as a profile's plan, email and private repository counts.
_SCHEMAS: Final[dict[str, Any]] = {
    "User": _props(
        "login",
        "name",
        "html_url",
        "created_at",
        public_repos={"type": "integer"},
        followers={"type": "integer"},
        following={"type": "integer"},
    ),
    "Repository": _props(
        "name",
        "full_name",
        "description",
        "html_url",
        "language",
        "updated_at",
        private={"type": "boolean"},
        stargazers_count={"type": "integer"},
        open_issues_count={"type": "integer"},
    ),
    "Issue": _props(
        "title",
        "state",
        "html_url",
        "body",
        "created_at",
        "updated_at",
        number={"type": "integer"},
        comments={"type": "integer"},
        user={"type": "object", "properties": {"login": {"type": "string"}}},
        labels={
            "type": "array",
            "items": {"type": "object", "properties": {"name": {"type": "string"}}},
        },
    ),
}

_GITHUB_DOC: Final[dict[str, Any]] = {
    "openapi": "3.0.3",
    "info": {"title": "GitHub", "version": "1"},
    "servers": [{"url": "https://api.github.com"}],
    "components": {"schemas": _SCHEMAS},
    "paths": {
        "/user": {
            "get": {
                "operationId": "getAuthenticatedUser",
                "summary": "The signed-in GitHub user's public profile",
                "responses": _ok(_ref("User")),
            }
        },
        "/user/repos": {
            "get": {
                "operationId": "listMyRepositories",
                "summary": "Repositories of the signed-in GitHub user",
                "responses": _ok({"type": "array", "items": _ref("Repository")}),
                "parameters": [
                    _PER_PAGE,
                    {
                        "name": "sort",
                        "in": "query",
                        "required": False,
                        "schema": {
                            "type": "string",
                            "enum": ["created", "updated", "pushed", "full_name"],
                        },
                    },
                ],
            }
        },
        "/repos/{owner}/{repo}/issues": {
            "get": {
                "operationId": "listRepositoryIssues",
                "summary": "Issues of a repository",
                "responses": _ok({"type": "array", "items": _ref("Issue")}),
                "parameters": [
                    *_repo_params(),
                    {
                        "name": "state",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string", "enum": ["open", "closed", "all"]},
                    },
                    _PER_PAGE,
                ],
            }
        },
        "/repos/{owner}/{repo}/issues/{issue_number}": {
            "get": {
                "operationId": "getIssue",
                "summary": "One issue of a repository",
                "responses": _ok(_ref("Issue")),
                "parameters": [
                    *_repo_params(),
                    {
                        "name": "issue_number",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                    },
                ],
            }
        },
    },
}

GITHUB: Final = CatalogConnector(
    id="github",
    name="GitHub",
    description="Read your GitHub profile, repositories and issues (read-only).",
    # v2 (Task 10c): declared response fields, so results are trimmed. v1 had none.
    version=2,
    scopes=("read:user",),
    document=MappingProxyType(_GITHUB_DOC),
    operations=(
        Operation(
            "getAuthenticatedUser",
            "GET",
            "/user",
            "The signed-in GitHub user's profile",
            has_response_schema=True,
        ),
        Operation(
            "listMyRepositories",
            "GET",
            "/user/repos",
            "Your repositories",
            has_response_schema=True,
        ),
        Operation(
            "listRepositoryIssues",
            "GET",
            "/repos/{owner}/{repo}/issues",
            "Issues of a repo",
            has_response_schema=True,
        ),
        Operation(
            "getIssue",
            "GET",
            "/repos/{owner}/{repo}/issues/{issue_number}",
            "One issue",
            has_response_schema=True,
        ),
    ),
)

CATALOG: Final[Mapping[str, CatalogConnector]] = MappingProxyType({GITHUB.id: GITHUB})


def catalog_for_target(target_name: str) -> CatalogConnector | None:
    return next((c for c in CATALOG.values() if c.target_name == target_name), None)
