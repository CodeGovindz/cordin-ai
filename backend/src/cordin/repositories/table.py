"""The single DynamoDB table and its key layout.

| Entity | PK              | SK               |
|--------|-----------------|------------------|
| Agent  | TENANT#<tenant> | AGENT#<agent_id> |
| Run    | TENANT#<tenant> | RUN#<run_id>     |

Every key is built from the caller's tenant ID, and every read is a GetItem or a Query on
one partition. There are no scans, so a request cannot reach another tenant's items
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
