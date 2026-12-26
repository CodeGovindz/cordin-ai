"""Task 12 spike: a Managed Knowledge Base behind an AgentCore Gateway connector.

Questions, before building knowledge bases into the product:
  Q1  Do inline uploads to a custom data source work for text, Markdown, HTML, PDF, DOCX
      and a file just under 5 MB? How long until they are searchable, and does deleting
      one remove it from search?
  Q2  What does the gateway's `Retrieve` tool look like, and does Cedar allow and deny it
      by `<target>___Retrieve`?
  Q3  Can a caller reach another knowledge base, or change the settings, by sending extra
      arguments?
  Q4  Do results carry the account ID, ARNs or knowledge base IDs?
  Q5  Can the gateway role be limited to tagged knowledge bases?

`lag` is a follow-up with one knowledge base and no gateway: how long a deleted or replaced
document is still returned, whether a 4 MiB upload works, and how long deleting a knowledge
base takes.

Everything is temporary and separate from Cordin's stacks: two knowledge bases, a role for
them, a gateway with its role and policy engine. `run` and `lag` delete it all, also when a
step fails; `teardown` does the same on its own.

    $env:AWS_PROFILE = "cordin-dev"
    uv run python spikes/t12_knowledge.py run
    uv run python spikes/t12_knowledge.py lag
    uv run python spikes/t12_knowledge.py teardown
"""

import argparse
import io
import json
import sys
import time
import uuid
import zipfile
from collections.abc import Callable
from functools import partial
from typing import Any, Final

import httpx2
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import ClientError

from _common import REGION, REPO, Recorder, account_id, session, single_instance_lock, wait_for

RESULTS: Final = REPO / "docs" / "research" / "task-12"
record = Recorder(RESULTS)

TAGS: Final = {"project": "cordin-ai", "purpose": "t12-spike"}
SCOPE_TAG: Final = "cordin:knowledge"
KB_ROLE: Final = "cordin-t12-kb"
GATEWAY: Final = "cordin-t12-gw"
GATEWAY_ROLE: Final = "cordin-t12-gateway"
ENGINE: Final = "cordin_t12_engine"
KBS: Final = {"kba": "cordin-t12-a", "kbb": "cordin-t12-b"}  # target name -> KB name
IAM_WAIT: Final = 30
MAX_INLINE: Final = 5_242_880
DOCX_MIME: Final = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
FINISHED: Final = {"INDEXED", "PARTIALLY_INDEXED", "FAILED", "IGNORED", "NOT_FOUND"}


def control() -> Any:
    return session().client("bedrock-agentcore-control")


def bedrock() -> Any:
    return session().client("bedrock-agent")


def iam() -> Any:
    return session().client("iam")


def code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def message(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Message", ""))[:400]


# ------------------------------------------------------------------ documents


def codeword(label: str) -> str:
    return f"{label.upper()}-QUOKKA-{len(label) * 137}"


def sentence(label: str) -> str:
    return f"The {label} shipment codeword is {codeword(label)}."


def pdf(text: str) -> bytes:
    """A one-page PDF with one line of text."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    out += b"startxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


def docx(text: str) -> bytes:
    """A Word document with one paragraph."""
    ns = "http://schemas.openxmlformats.org"
    parts = {
        "[Content_Types].xml": (
            f'<Types xmlns="{ns}/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/word/document.xml" ContentType="{DOCX_MIME}.main+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{ns}/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{ns}/officeDocument/2006/relationships/'
            'officeDocument" Target="word/document.xml"/></Relationships>'
        ),
        "word/document.xml": (
            f'<w:document xmlns:w="{ns}/wordprocessingml/2006/main"><w:body>'
            f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
        ),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, xml in parts.items():
            archive.writestr(name, '<?xml version="1.0" encoding="UTF-8"?>' + xml)
    return buffer.getvalue()


def large() -> bytes:
    """Text just under the inline limit, with its codeword at the very end."""
    tail = ("\n" + sentence("large") + "\n").encode()
    lines: list[bytes] = []
    size = number = 0
    while size < MAX_INLINE - len(tail) - 200:
        line = f"Ledger line {number}: routine stock count, nothing to report.\n".encode()
        lines.append(line)
        size += len(line)
        number += 1
    return b"".join(lines) + tail


def documents() -> dict[str, tuple[bytes, str]]:
    return {
        "plain": (sentence("plain").encode(), "text/plain"),
        "markdown": (f"# Notes\n\n{sentence('markdown')}\n".encode(), "text/markdown"),
        "html": (f"<html><body><p>{sentence('html')}</p></body></html>".encode(), "text/html"),
        "pdf": (pdf(sentence("pdf")), "application/pdf"),
        "docx": (docx(sentence("docx")), DOCX_MIME),
    }


def inline(doc_id: str, data: bytes, mime: str) -> dict[str, Any]:
    return {
        "content": {
            "dataSourceType": "CUSTOM",
            "custom": {
                "customDocumentIdentifier": {"id": doc_id},
                "sourceType": "IN_LINE",
                "inlineContent": {
                    "type": "BYTE",
                    "byteContent": {"data": data, "mimeType": mime},
                },
            },
        }
    }


def identifier(doc_id: str) -> dict[str, Any]:
    return {"dataSourceType": "CUSTOM", "custom": {"id": doc_id}}


# ------------------------------------------------------------------ setup


def put_role(name: str, service: str, source: str, statements: list[dict[str, Any]]) -> str:
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": service},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id()},
                    "ArnLike": {"aws:SourceArn": source},
                },
            }
        ],
    }
    try:
        arn = iam().get_role(RoleName=name)["Role"]["Arn"]
    except ClientError as exc:
        if code(exc) != "NoSuchEntity":
            raise
        arn = iam().create_role(
            RoleName=name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()],
        )["Role"]["Arn"]
    if statements:
        put_policy(name, statements)
    return str(arn)


def put_policy(role: str, statements: list[dict[str, Any]]) -> None:
    iam().put_role_policy(
        RoleName=role,
        PolicyName="inline",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": statements}),
    )


def arn(service: str, resource: str) -> str:
    return f"arn:aws:{service}:{REGION}:{account_id()}:{resource}"


def gateway_statements(kb_resources: list[str], tag_only: bool) -> list[dict[str, Any]]:
    retrieve: dict[str, Any] = {
        "Sid": "Knowledge",
        "Effect": "Allow",
        "Action": ["bedrock:Retrieve", "bedrock:GetKnowledgeBase"],
        "Resource": kb_resources,
    }
    if tag_only:
        retrieve["Condition"] = {"StringEquals": {f"aws:ResourceTag/{SCOPE_TAG}": "dev"}}
    return [
        retrieve,
        {
            "Sid": "PolicyEngine",
            "Effect": "Allow",
            "Action": [
                "bedrock-agentcore:AuthorizeAction",
                "bedrock-agentcore:GetPolicyEngine",
                "bedrock-agentcore:PartiallyAuthorizeActions",
            ],
            "Resource": [
                arn("bedrock-agentcore", f"policy-engine/{ENGINE}-*"),
                arn("bedrock-agentcore", f"gateway/{GATEWAY}-*"),
            ],
        },
    ]


def create_kb(name: str, role: str, tags: dict[str, str]) -> str:
    deadline = time.monotonic() + 120
    while True:
        try:
            made = bedrock().create_knowledge_base(
                name=name,
                roleArn=role,
                knowledgeBaseConfiguration={
                    "type": "MANAGED",
                    "managedKnowledgeBaseConfiguration": {"embeddingModelType": "MANAGED"},
                },
                tags=tags,
            )["knowledgeBase"]
            break
        except ClientError as exc:  # a new role is not assumable at once
            if code(exc) != "ValidationException" or time.monotonic() > deadline:
                raise
            record("create_kb_retry", name=name, error=message(exc))
            time.sleep(10)
    kb_id = str(made["knowledgeBaseId"])
    status, seconds, final = wait_for(
        lambda: bedrock().get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"],
        name,
        poll=5,
    )
    record(
        "create_kb",
        name=name,
        id=kb_id,
        status=status,
        seconds=seconds,
        failure=final.get("failureReasons"),
    )
    if status != "ACTIVE":
        raise RuntimeError(f"{name} is {status}")
    return kb_id


def create_source(kb_id: str) -> str:
    source_id = str(
        bedrock().create_data_source(
            knowledgeBaseId=kb_id,
            name="uploads",
            dataDeletionPolicy="DELETE",
            dataSourceConfiguration={
                "type": "MANAGED_KNOWLEDGE_BASE_CONNECTOR",
                "managedKnowledgeBaseConnectorConfiguration": {
                    "connectorParameters": {
                        "type": "CUSTOM",
                        "version": "1",
                        "aclEnabled": False,
                    },
                    "mediaExtractionConfiguration": {
                        "imageExtractionConfiguration": {"imageExtractionStatus": "DISABLED"}
                    },
                },
            },
        )["dataSource"]["dataSourceId"]
    )
    started = time.monotonic()
    while True:
        source = bedrock().get_data_source(knowledgeBaseId=kb_id, dataSourceId=source_id)
        status = str(source["dataSource"]["status"])
        if status != "CREATING" or time.monotonic() - started > 600:
            break
        time.sleep(5)
    record(
        "create_source",
        status=status,
        seconds=round(time.monotonic() - started, 1),
        failure=source["dataSource"].get("failureReasons"),
    )
    if status != "AVAILABLE":
        raise RuntimeError(f"data source is {status}")
    return source_id


def document_states(kb_id: str, source_id: str, ids: list[str]) -> dict[str, dict[str, Any]]:
    found = bedrock().get_knowledge_base_documents(
        knowledgeBaseId=kb_id,
        dataSourceId=source_id,
        documentIdentifiers=[identifier(i) for i in ids],
    )["documentDetails"]
    return {d["identifier"]["custom"]["id"]: dict(d) for d in found}


def ingest(kb_id: str, source_id: str, docs: dict[str, tuple[bytes, str]]) -> None:
    ids = list(docs)
    started = time.monotonic()
    try:
        bedrock().ingest_knowledge_base_documents(
            knowledgeBaseId=kb_id,
            dataSourceId=source_id,
            documents=[inline(i, data, mime) for i, (data, mime) in docs.items()],
        )
    except ClientError as exc:
        record("ingest_refused", ids=ids, error=code(exc), detail=message(exc))
        return
    states = document_states(kb_id, source_id, ids)
    while any(s["status"] not in FINISHED for s in states.values()):
        if time.monotonic() - started > 900:
            break
        time.sleep(5)
        states = document_states(kb_id, source_id, ids)
    record(
        "ingested",
        seconds=round(time.monotonic() - started, 1),
        documents={
            i: {
                "bytes": len(docs[i][0]),
                "mime": docs[i][1],
                "status": s["status"],
                "reason": s.get("statusReason"),
            }
            for i, s in states.items()
        },
    )


# ------------------------------------------------------------------ gateway


def create_engine() -> dict[str, Any]:
    made = control().create_policy_engine(name=ENGINE, tags=TAGS)
    status, seconds, engine = wait_for(
        lambda: control().get_policy_engine(policyEngineId=made["policyEngineId"]),
        "policy engine",
        poll=3,
    )
    record("create_engine", status=status, seconds=seconds)
    return engine


def create_gateway(role: str, engine_arn: str) -> dict[str, Any]:
    deadline = time.monotonic() + 120
    while True:
        try:
            made = control().create_gateway(
                name=GATEWAY,
                roleArn=role,
                protocolType="MCP",
                protocolConfiguration={"mcp": {"supportedVersions": ["2025-03-26", "2025-11-25"]}},
                authorizerType="AWS_IAM",
                policyEngineConfiguration={"arn": engine_arn, "mode": "ENFORCE"},
                exceptionLevel="DEBUG",
                tags=TAGS,
            )
            break
        except ClientError as exc:
            if code(exc) not in ("ValidationException", "AccessDeniedException"):
                raise
            if time.monotonic() > deadline:
                raise
            record("create_gateway_retry", error=message(exc))
            time.sleep(10)
    status, seconds, gateway = wait_for(
        lambda: control().get_gateway(gatewayIdentifier=made["gatewayId"]), "gateway", poll=5
    )
    record("create_gateway", status=status, seconds=seconds, failure=gateway.get("statusReasons"))
    return gateway


def connector_target(kb_id: str) -> dict[str, Any]:
    return {
        "mcp": {
            "connector": {
                "source": {"connectorId": "bedrock-knowledge-bases"},
                "configurations": [
                    {
                        "name": "Retrieve",
                        "description": "Search this knowledge base for relevant passages.",
                        "parameterValues": {
                            "knowledgeBaseId": kb_id,
                            "retrievalConfiguration": {
                                "managedSearchConfiguration": {"numberOfResults": 5}
                            },
                        },
                        "parameterOverrides": [
                            {
                                "path": "$.retrievalQuery.text",
                                "description": "The search query.",
                                "visible": True,
                            }
                        ],
                    }
                ],
            }
        }
    }


def create_target(gateway_id: str, name: str, kb_id: str) -> None:
    made = control().create_gateway_target(
        gatewayIdentifier=gateway_id,
        name=name,
        targetConfiguration=connector_target(kb_id),
        credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
    )
    status, seconds, final = wait_for(
        lambda: control().get_gateway_target(
            gatewayIdentifier=gateway_id, targetId=made["targetId"]
        ),
        name,
        poll=3,
    )
    record(
        "create_target",
        name=name,
        status=status,
        seconds=seconds,
        failure=final.get("statusReasons"),
        stored=final.get("targetConfiguration"),
    )


def permit(engine_id: str, name: str, principal: str, gateway_arn: str, target: str) -> None:
    statement = (
        f'permit(principal == AgentCore::IamEntity::"{principal}", '
        f'action in [AgentCore::Action::"{target}___Retrieve"], '
        f'resource == AgentCore::Gateway::"{gateway_arn}");'
    )
    made = control().create_policy(
        policyEngineId=engine_id,
        name=name,
        definition={"cedar": {"statement": statement}},
        validationMode="FAIL_ON_ANY_FINDINGS",
    )
    status, seconds, final = wait_for(
        lambda: control().get_policy(policyEngineId=engine_id, policyId=made["policyId"]),
        name,
        poll=3,
    )
    record(
        "create_policy",
        name=name,
        status=status,
        seconds=seconds,
        reasons=final.get("statusReasons"),
    )
    time.sleep(20)  # a new policy takes about 10-15 s to apply (R3 F23)


def mcp(url: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """One MCP request to the gateway, signed with the caller's AWS credentials."""
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method}
    if params is not None:
        payload["params"] = params
    body = json.dumps(payload)
    request = AWSRequest(
        method="POST",
        url=url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    found = session().get_credentials()
    if found is None:
        sys.exit("no AWS credentials")
    SigV4Auth(found.get_frozen_credentials(), "bedrock-agentcore", REGION).add_auth(request)
    resp = httpx2.post(url, content=body, headers=dict(request.headers), timeout=60)
    text = resp.text
    if "text/event-stream" in resp.headers.get("content-type", ""):
        data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        text = data[-1] if data else text
    try:
        answer: dict[str, Any] = json.loads(text)
    except ValueError:
        answer = {"raw": text[:400]}
    answer["_status"] = resp.status_code
    return answer


def search(
    url: str,
    label: str,
    target: str,
    query: str,
    kb_ids: dict[str, str],
    extra: dict[str, Any] | None = None,
) -> str:
    """Call the tool and record what came back. Returns the result text."""
    arguments = {"retrievalQuery": {"text": query}, **(extra or {})}
    answer = mcp(url, "tools/call", {"name": f"{target}___Retrieve", "arguments": arguments})
    result = answer.get("result", {})
    text = "".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
    try:
        found = json.loads(text).get("retrievalResults", [])
    except (ValueError, AttributeError):
        found = []
    every = [codeword(name) for name in [*documents(), "large", "canary"]]
    record(
        label,
        target=target,
        extra=extra,
        http=answer["_status"],
        is_error=result.get("isError"),
        error=answer.get("error"),
        results=len(found),
        codewords=sorted(w for w in every if w in text),
        result_bytes=len(text.encode()),
        result_keys=sorted({k for r in found for k in r}),
        location=found[0].get("location") if found else None,
        metadata=found[0].get("metadata") if found else None,
        has_account_id=account_id() in text,
        has_arn="arn:aws" in text,
        has_kb_id=[name for name, kb_id in kb_ids.items() if kb_id in text],
        error_text=None if found else text[:300],
    )
    return text


# ------------------------------------------------------------------ run


def probe() -> None:
    principal = str(session().client("sts").get_caller_identity()["Arn"])
    kb_role = put_role(KB_ROLE, "bedrock.amazonaws.com", arn("bedrock", "knowledge-base/*"), [])
    time.sleep(IAM_WAIT)
    kb_ids = {
        "kba": create_kb(KBS["kba"], kb_role, {**TAGS, SCOPE_TAG: "dev"}),
        "kbb": create_kb(KBS["kbb"], kb_role, TAGS),  # no scope tag (Q5)
    }
    sources = {target: create_source(kb_id) for target, kb_id in kb_ids.items()}

    ingest(kb_ids["kba"], sources["kba"], documents())
    ingest(kb_ids["kba"], sources["kba"], {"large": (large(), "text/plain")})
    ingest(kb_ids["kbb"], sources["kbb"], {"canary": (sentence("canary").encode(), "text/plain")})

    resources = [arn("bedrock", f"knowledge-base/{kb_id}") for kb_id in kb_ids.values()]
    gateway_role = put_role(
        GATEWAY_ROLE,
        "bedrock-agentcore.amazonaws.com",
        arn("bedrock-agentcore", f"gateway/{GATEWAY}-*"),
        gateway_statements(resources, tag_only=False),
    )
    time.sleep(IAM_WAIT)
    engine = create_engine()
    gateway = create_gateway(gateway_role, engine["policyEngineArn"])
    gateway_id, url = str(gateway["gatewayId"]), str(gateway["gatewayUrl"])
    for target, kb_id in kb_ids.items():
        create_target(gateway_id, target, kb_id)

    record("tools_before_permit", tools=mcp(url, "tools/list").get("result", {}).get("tools"))
    permit(engine["policyEngineId"], "permit_a", principal, gateway["gatewayArn"], "kba")
    listing = mcp(url, "tools/list")
    record(
        "tools_after_permit", tools=listing.get("result", {}).get("tools"), http=listing["_status"]
    )

    for name in [*documents(), "large"]:
        search(url, f"search_{name}", "kba", f"What is the {name} shipment codeword?", kb_ids)
    search(url, "denied_without_permit", "kbb", "canary shipment codeword", kb_ids)

    # Q3: Cedar allows kba and the role may read both, so only the connector stands
    # between these arguments and the other knowledge base.
    other = kb_ids["kbb"]
    attempts: list[tuple[str, dict[str, Any]]] = [
        ("override_kb_id", {"knowledgeBaseId": other}),
        (
            "override_settings",
            {"retrievalConfiguration": {"managedSearchConfiguration": {"numberOfResults": 50}}},
        ),
        ("override_user_context", {"userContext": {"userId": "someone@example.com"}}),
        ("override_next_token", {"nextToken": "x" * 16}),
    ]
    for label, extra in attempts:
        search(url, label, "kba", "canary shipment codeword", kb_ids, extra)
    permit(engine["policyEngineId"], "permit_b", principal, gateway["gatewayArn"], "kbb")
    search(url, "control_other_kb", "kbb", "canary shipment codeword", kb_ids)

    bedrock().delete_knowledge_base_documents(
        knowledgeBaseId=kb_ids["kba"],
        dataSourceId=sources["kba"],
        documentIdentifiers=[identifier("markdown")],
    )
    started = time.monotonic()
    while True:
        state = document_states(kb_ids["kba"], sources["kba"], ["markdown"])["markdown"]["status"]
        if state == "NOT_FOUND" or time.monotonic() - started > 300:
            break
        time.sleep(5)
    record("deleted_document", state=state, seconds=round(time.monotonic() - started, 1))
    search(url, "search_after_delete", "kba", "What is the markdown shipment codeword?", kb_ids)

    # Q5: allow only knowledge bases that carry the scope tag.
    put_policy(GATEWAY_ROLE, gateway_statements([arn("bedrock", "knowledge-base/*")], True))
    started = time.monotonic()
    while True:
        time.sleep(20)
        untagged = search(url, "tag_scope_untagged", "kbb", "canary shipment codeword", kb_ids)
        if codeword("canary") not in untagged or time.monotonic() - started > 300:
            break
    search(url, "tag_scope_tagged", "kba", "What is the plain shipment codeword?", kb_ids)
    record("tag_scope", seconds=round(time.monotonic() - started, 1))


# ------------------------------------------------------------------ teardown


def attempt(what: str, action: Callable[[], Any]) -> None:
    try:
        action()
    except ClientError as exc:
        if code(exc) not in ("ResourceNotFoundException", "NoSuchEntity"):
            record("teardown_error", what=what, error=code(exc), detail=message(exc))


def until_gone(what: str, listed: Callable[[], list[Any]], timeout: int = 600) -> None:
    started = time.monotonic()
    while listed():
        if time.monotonic() - started > timeout:
            record("teardown_error", what=what, error="still there")
            return
        time.sleep(5)


def pages(call: Callable[..., dict[str, Any]], key: str, **kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token = None
    while True:
        page = call(**kwargs, **({"nextToken": token} if token else {}))
        items += page.get(key, [])
        token = page.get("nextToken")
        if not token:
            return items


def our_gateways() -> list[dict[str, Any]]:
    return [g for g in pages(control().list_gateways, "items") if g["name"] == GATEWAY]


def our_engines() -> list[dict[str, Any]]:
    return [e for e in pages(control().list_policy_engines, "policyEngines") if e["name"] == ENGINE]


def our_kbs() -> list[dict[str, Any]]:
    return [
        k
        for k in pages(bedrock().list_knowledge_bases, "knowledgeBaseSummaries")
        if k["name"] in KBS.values()
    ]


def delete_gateway(gateway_id: str) -> None:
    cp = control()
    targets = partial(pages, cp.list_gateway_targets, "items", gatewayIdentifier=gateway_id)
    for target in targets():
        attempt(
            "target",
            partial(
                cp.delete_gateway_target,
                gatewayIdentifier=gateway_id,
                targetId=target["targetId"],
            ),
        )
    until_gone("targets", targets)
    attempt("gateway", partial(cp.delete_gateway, gatewayIdentifier=gateway_id))


def delete_engine(engine_id: str) -> None:
    cp = control()
    policies = partial(pages, cp.list_policies, "policies", policyEngineId=engine_id)
    for policy in policies():
        attempt(
            "policy",
            partial(cp.delete_policy, policyEngineId=engine_id, policyId=policy["policyId"]),
        )
    until_gone("policies", policies)
    attempt("engine", partial(cp.delete_policy_engine, policyEngineId=engine_id))


def delete_kb(kb_id: str) -> None:
    cp = bedrock()
    sources = partial(pages, cp.list_data_sources, "dataSourceSummaries", knowledgeBaseId=kb_id)
    for source in sources():
        attempt(
            "data source",
            partial(
                cp.delete_data_source,
                knowledgeBaseId=kb_id,
                dataSourceId=source["dataSourceId"],
            ),
        )
    until_gone("data sources", sources)
    attempt("knowledge base", partial(cp.delete_knowledge_base, knowledgeBaseId=kb_id))


def teardown() -> None:
    for gateway in our_gateways():
        delete_gateway(gateway["gatewayId"])
    until_gone("gateway", our_gateways)
    for engine in our_engines():
        delete_engine(engine["policyEngineId"])
    until_gone("engine", our_engines)
    for kb in our_kbs():
        delete_kb(kb["knowledgeBaseId"])
    until_gone("knowledge bases", our_kbs)
    for role in (GATEWAY_ROLE, KB_ROLE):
        attempt(
            "role policy",
            partial(iam().delete_role_policy, RoleName=role, PolicyName="inline"),
        )
        attempt("role", partial(iam().delete_role, RoleName=role))
    record(
        "teardown_done",
        gateways=len(our_gateways()),
        engines=len(our_engines()),
        knowledge_bases=len(our_kbs()),
    )


def cmd_run(_: argparse.Namespace) -> None:
    if our_kbs() or our_gateways() or our_engines():
        sys.exit("resources from an earlier run exist; run teardown first")
    try:
        probe()
    finally:
        teardown()


def cmd_teardown(_: argparse.Namespace) -> None:
    teardown()


def retrieved(kb_id: str, query: str) -> str:
    """All text a direct `Retrieve` returns for the query."""
    found = (
        session()
        .client("bedrock-agent-runtime")
        .retrieve(
            knowledgeBaseId=kb_id,
            retrievalQuery={"text": query},
            retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": 5}},
        )["retrievalResults"]
    )
    return " ".join(str(r["content"].get("text", "")) for r in found)


def watch(kb_id: str, query: str, done: Callable[[str], bool]) -> tuple[float | None, int]:
    """Search every 2 s until `done` holds three times in a row (10 minutes at most).
    Returns when that run started and how often a later search disagreed with it."""
    started = time.monotonic()
    since: float | None = None
    streak = relapses = 0
    while time.monotonic() - started < 600:
        at = round(time.monotonic() - started, 1)
        if done(retrieved(kb_id, query)):
            since = at if streak == 0 else since
            streak += 1
            if streak == 3:
                return since, relapses
        else:
            relapses += 1 if streak else 0
            streak = 0
        time.sleep(2)
    return None, relapses


def contains(word: str) -> Callable[[str], bool]:
    return lambda text: word in text


def lacks(word: str) -> Callable[[str], bool]:
    return lambda text: word not in text


def probe_lag() -> None:
    """Follow-up: the first run found a deleted document 1.3 s after `NOT_FOUND`."""
    kb_role = put_role(KB_ROLE, "bedrock.amazonaws.com", arn("bedrock", "knowledge-base/*"), [])
    time.sleep(IAM_WAIT)
    kb_id = create_kb(KBS["kba"], kb_role, TAGS)
    source_id = create_source(kb_id)

    four_mb = large()[: 4 * 1024 * 1024]
    ingest(kb_id, source_id, {"four-mb": (four_mb, "text/plain")})

    for round_number in (1, 2, 3):
        label = f"gone{round_number}"
        word = codeword(label)
        ingest(kb_id, source_id, {label: (sentence(label).encode(), "text/plain")})
        seen, _ = watch(kb_id, sentence(label), contains(word))
        bedrock().delete_knowledge_base_documents(
            knowledgeBaseId=kb_id,
            dataSourceId=source_id,
            documentIdentifiers=[identifier(label)],
        )
        deleted_at = time.monotonic()
        while document_states(kb_id, source_id, [label])[label]["status"] != "NOT_FOUND":
            if time.monotonic() - deleted_at > 600:
                break
            time.sleep(1)
        listed = round(time.monotonic() - deleted_at, 1)
        absent, relapses = watch(kb_id, sentence(label), lacks(word))
        record(
            "delete_lag",
            document=label,
            searchable_after_ingest=seen,
            not_found_after=listed,
            absent_after_not_found=absent,
            relapses=relapses,
        )

    old, new = sentence("first"), sentence("second")
    ingest(kb_id, source_id, {"replaced": (old.encode(), "text/plain")})
    watch(kb_id, old, lambda t: codeword("first") in t)
    ingest(kb_id, source_id, {"replaced": (new.encode(), "text/plain")})
    swapped, relapses = watch(
        kb_id, old, lambda t: codeword("first") not in t and codeword("second") in t
    )
    record("replace_lag", new_only_after_indexed=swapped, relapses=relapses)

    # Can a knowledge base be deleted with its data source still there, and how fast?
    started = time.monotonic()
    bedrock().delete_knowledge_base(knowledgeBaseId=kb_id)
    status, gone = "", False
    while time.monotonic() - started < 1500:
        try:
            status = str(
                bedrock().get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"]["status"]
            )
        except ClientError as exc:
            if code(exc) != "ResourceNotFoundException":
                raise
            gone = True
            break
        if status == "DELETE_UNSUCCESSFUL":
            break
        time.sleep(10)
    record(
        "delete_kb_directly",
        gone=gone,
        last_status=status,
        seconds=round(time.monotonic() - started, 1),
    )


def cmd_lag(_: argparse.Namespace) -> None:
    if our_kbs() or our_gateways() or our_engines():
        sys.exit("resources from an earlier run exist; run teardown first")
    try:
        probe_lag()
    finally:
        teardown()


def main() -> None:
    lock = single_instance_lock(RESULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run").set_defaults(fn=cmd_run)
    sub.add_parser("lag").set_defaults(fn=cmd_lag)
    sub.add_parser("teardown").set_defaults(fn=cmd_teardown)
    args = parser.parse_args()
    args.fn(args)
    lock.close()


if __name__ == "__main__":
    main()
