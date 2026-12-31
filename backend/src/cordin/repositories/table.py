"""The single DynamoDB table and its key layout.

| Entity | PK              | SK               |
|--------|-----------------|------------------|
| Agent  | TENANT#<tenant> | AGENT#<agent_id> |
| Run    | TENANT#<tenant> | RUN#<run_id>     |
| Workspace           | TENANT#<ws>                | WORKSPACE |
| Member (by workspace) | TENANT#<ws>              | MEMBER#<sub> |
| Member (by user)    | USER#<sub>                 | MEMBER#<ws> |
| User's default workspace | USER#<sub>            | PROFILE |
| Invite (by workspace) | TENANT#<ws>              | INVITE#<invite_id> |
| Invite (by invitee) | INVITEE#<sha256 of email>  | INVITE#<ws>#<invite_id> |
| Session (signed in) | SESSION#<sha256 of cookie> | SESSION |
| Login in progress   | LOGIN#<sha256 of state>    | LOGIN   |
| Usage, platform month  | PLATFORM#<platform id>  | USAGE#<yyyy-mm> |
| Usage, user month      | USER#<sub>              | USAGE#<yyyy-mm> |
| Usage, workspace month | TENANT#<ws>             | USAGE#<yyyy-mm> |
| Workspace budget       | TENANT#<ws>             | BUDGET |
| Run starts in a minute | USER#<sub>              | RATE#<epoch minute> |
| Audit entry            | AUDIT#<ws>              | <ISO time>#<sequence>#<random> |
| Agent version          | TENANT#<ws>#AGENT#<agent> | VERSION#<6-digit number> |
| Deployment             | TENANT#<ws>#AGENT#<agent> | DEPLOYMENT#<deployment_id> |
| Routing pointer        | TENANT#<ws>#AGENT#<agent> | POINTER |
| Agent's AWS resources  | TENANT#<ws>#AGENT#<agent> | HARNESS |
| Publish worker job     | JOBS                    | JOB#<job_id> |
| Waitlist entry         | WAITLIST                  | EMAIL#<email> |
| Waitlist sign-ups a day | WAITLIST#DAYS            | DAY#<yyyy-mm-dd> |
| API key (by key ID)    | APIKEY#<key_id>         | APIKEY |
| API key (by workspace) | TENANT#<ws>             | APIKEY#<key_id> |
| Connector              | TENANT#<ws>             | CONNECTOR#<connector_id> |
| Connector count        | TENANT#<ws>             | CONNECTORS |
| Connector revision     | TENANT#<ws>#CONNECTOR#<id> | REV#<6-digit number> |
| Version pinning it     | TENANT#<ws>#CONNECTOR#<id> | PIN#<agent_id>#<6-digit version> |
| Knowledge document     | TENANT#<ws>#CONNECTOR#<id> | DOC#<file name> |
| Knowledge bytes stored | TENANT#<ws>             | KNOWLEDGE |
| Test cases             | TENANT#<ws>#AGENT#<agent> | CASES |
| Evaluation             | TENANT#<ws>#AGENT#<agent> | EVAL#<deployment_id> |
| Deployment run counts  | TENANT#<ws>#AGENT#<agent> | STATS#<deployment_id> |
| Run, listed by agent   | TENANT#<ws>#RUNS#<agent>    | <ISO start time>#<run_id> |
| Run's text (30 days)   | TENANT#<ws>#RUNTEXT#<agent> | RUN#<run_id> |
| Conversation           | TENANT#<ws>#CHATS#<principal> | CHAT#<conversation_id> |
| Its exchanges          | TENANT#<ws>#CHAT#<conversation_id> | TRANSCRIPT |
| Catalog connector on   | TENANT#<ws>             | CATALOG#<catalog_id> |
| Version pinning it     | TENANT#<ws>#CATALOG#<catalog_id> | PIN#<agent_id>#<6-digit version> |

Every tenant-owned key is built from the caller's tenant ID, and every read is a GetItem
or a Query on one partition. Sign-in records are looked up only by the hash of a secret
random value the caller holds. There are no scans, so a request cannot reach another tenant's items
through this layer. Production creates the table with CDK (Task 15) using the same
definition as `create_table` below.
"""

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

PK: Final = "PK"
SK: Final = "SK"


def tenant_pk(tenant_id: str) -> str:
    return f"TENANT#{tenant_id}"


def agent_sk(agent_id: str) -> str:
    return f"AGENT#{agent_id}"


AGENT_SK_PREFIX: Final = "AGENT#"


def run_sk(run_id: str) -> str:
    return f"RUN#{run_id}"


WORKSPACE_SK: Final = "WORKSPACE"
PROFILE_SK: Final = "PROFILE"
MEMBER_SK_PREFIX: Final = "MEMBER#"
INVITE_SK_PREFIX: Final = "INVITE#"


def user_pk(user_sub: str) -> str:
    return f"USER#{user_sub}"


def member_sk(id_: str) -> str:
    return f"{MEMBER_SK_PREFIX}{id_}"


def invite_sk(invite_id: str) -> str:
    return f"{INVITE_SK_PREFIX}{invite_id}"


def invitee_pk(email_hash: str) -> str:
    return f"INVITEE#{email_hash}"


# Sign-in records are keyed by a SHA-256 of the browser's random value, never the value
# itself, so a copy of the table cannot be turned back into working cookies.
SESSION_SK: Final = "SESSION"
LOGIN_SK: Final = "LOGIN"
# DynamoDB deletes items some time after this epoch-seconds attribute passes (enabled on
# the deployed table). Code never relies on it: every read checks expiry itself.
TTL_ATTRIBUTE: Final = "expires_at_epoch"


BUDGET_SK: Final = "BUDGET"
POINTER_SK: Final = "POINTER"
HARNESS_SK: Final = "HARNESS"
JOBS_PK: Final = "JOBS"
JOB_SK_PREFIX: Final = "JOB#"


def job_sk(job_id: str) -> str:
    return f"{JOB_SK_PREFIX}{job_id}"


VERSION_SK_PREFIX: Final = "VERSION#"
DEPLOYMENT_SK_PREFIX: Final = "DEPLOYMENT#"


APIKEY_SK: Final = "APIKEY"
CONNECTOR_SK_PREFIX: Final = "CONNECTOR#"
CONNECTOR_COUNT_SK: Final = "CONNECTORS"
REVISION_SK_PREFIX: Final = "REV#"


def connector_sk(connector_id: str) -> str:
    return f"{CONNECTOR_SK_PREFIX}{connector_id}"


def connector_revisions_pk(workspace_id: str, connector_id: str) -> str:
    return f"TENANT#{workspace_id}#CONNECTOR#{connector_id}"


def revision_sk(number: int) -> str:
    return f"{REVISION_SK_PREFIX}{number:06d}"


CATALOG_SK_PREFIX: Final = "CATALOG#"


def catalog_sk(catalog_id: str) -> str:
    return f"{CATALOG_SK_PREFIX}{catalog_id}"


def catalog_pins_pk(workspace_id: str, catalog_id: str) -> str:
    return f"TENANT#{workspace_id}#CATALOG#{catalog_id}"


CASES_SK: Final = "CASES"
EVALUATION_SK_PREFIX: Final = "EVAL#"
STATS_SK_PREFIX: Final = "STATS#"


def evaluation_sk(deployment_id: str) -> str:
    return f"{EVALUATION_SK_PREFIX}{deployment_id}"


def stats_sk(deployment_id: str) -> str:
    return f"{STATS_SK_PREFIX}{deployment_id}"


def runs_by_agent_pk(workspace_id: str, agent_id: str) -> str:
    return f"TENANT#{workspace_id}#RUNS#{agent_id}"


def runs_by_agent_sk(started_at: str, run_id: str) -> str:
    return f"{started_at}#{run_id}"


def run_text_pk(workspace_id: str, agent_id: str) -> str:
    return f"TENANT#{workspace_id}#RUNTEXT#{agent_id}"


CHAT_SK_PREFIX: Final = "CHAT#"
TRANSCRIPT_SK: Final = "TRANSCRIPT"


def chats_pk(workspace_id: str, principal: str) -> str:
    return f"TENANT#{workspace_id}#CHATS#{principal}"


def chat_pk(workspace_id: str, conversation_id: str) -> str:
    return f"TENANT#{workspace_id}#CHAT#{conversation_id}"


def chat_sk(conversation_id: str) -> str:
    return f"{CHAT_SK_PREFIX}{conversation_id}"


DOCUMENT_SK_PREFIX: Final = "DOC#"
KNOWLEDGE_BYTES_SK: Final = "KNOWLEDGE"


def document_sk(name: str) -> str:
    return f"{DOCUMENT_SK_PREFIX}{name}"


PIN_SK_PREFIX: Final = "PIN#"


def pin_sk(agent_id: str, version: int) -> str:
    return f"{PIN_SK_PREFIX}{agent_id}#{version:06d}"


APIKEY_SK_PREFIX: Final = "APIKEY#"


def apikey_pk(key_id: str) -> str:
    return f"APIKEY#{key_id}"


def apikey_listing_sk(key_id: str) -> str:
    return f"{APIKEY_SK_PREFIX}{key_id}"


def audit_pk(workspace_id: str) -> str:
    return f"AUDIT#{workspace_id}"


def agent_life_pk(workspace_id: str, agent_id: str) -> str:
    """Versions, deployments and the routing pointer of one agent. A separate partition,
    so the agent list (`TENANT#<ws>`, `AGENT#...`) never sees them."""
    return f"TENANT#{workspace_id}#AGENT#{agent_id}"


def version_sk(number: int) -> str:
    return f"{VERSION_SK_PREFIX}{number:06d}"


def deployment_sk(deployment_id: str) -> str:
    return f"{DEPLOYMENT_SK_PREFIX}{deployment_id}"


def platform_pk(platform_id: str) -> str:
    return f"PLATFORM#{platform_id}"


def usage_sk(month: str) -> str:
    return f"USAGE#{month}"


WAITLIST_PK: Final = "WAITLIST"
WAITLIST_DAYS_PK: Final = "WAITLIST#DAYS"
WAITLIST_SK_PREFIX: Final = "EMAIL#"


def waitlist_sk(email: str) -> str:
    return f"{WAITLIST_SK_PREFIX}{email}"


def waitlist_day_sk(day: str) -> str:
    return f"DAY#{day}"


def rate_sk(epoch_minute: int) -> str:
    return f"RATE#{epoch_minute}"


def session_pk(session_hash: str) -> str:
    return f"SESSION#{session_hash}"


def login_pk(state_hash: str) -> str:
    return f"LOGIN#{state_hash}"


def create_table(client: "DynamoDBClient", table_name: str) -> None:
    """Create the table if missing (local development and tests)."""
    existing = client.list_tables()["TableNames"]
    if table_name in existing:
        return
    client.create_table(
        TableName=table_name,
        AttributeDefinitions=[
            {"AttributeName": PK, "AttributeType": "S"},
            {"AttributeName": SK, "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": PK, "KeyType": "HASH"},
            {"AttributeName": SK, "KeyType": "RANGE"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    client.get_waiter("table_exists").wait(TableName=table_name)
