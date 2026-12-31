"""Joining the waitlist: stored once, the owner told once, capped, and nothing leaked."""

import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cordin.core.config import Settings
from cordin.repositories.table import PK, SK
from cordin.repositories.waitlist import WaitlistRepository
from tests.support.auth import FakeClock, FakeCognito
from tests.support.dynamodb import TABLE, LocalDynamo

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient

Sent = list[tuple[str, str]]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def sent() -> Sent:
    return []


@pytest.fixture
def waitlist(dynamodb_local: LocalDynamo) -> Iterator[WaitlistRepository]:
    """The list is shared by the whole session, so each test starts and ends empty."""

    def empty() -> None:
        for pk in ("WAITLIST", "WAITLIST#DAYS"):
            found = dynamodb_local.client.query(
                TableName=TABLE,
                KeyConditionExpression="PK = :pk",
                ExpressionAttributeValues={":pk": {"S": pk}},
            )
            for item in found["Items"]:
                dynamodb_local.client.delete_item(TableName=TABLE, Key={PK: item[PK], SK: item[SK]})

    empty()
    yield WaitlistRepository(dynamodb_local.client, TABLE)
    empty()


@pytest.fixture
def app_(
    settings: Settings,
    bedrock_stub: tuple["BedrockRuntimeClient", Any],
    dynamodb_local: LocalDynamo,
    cognito: FakeCognito,
    clock: FakeClock,
    sent: Sent,
    waitlist: WaitlistRepository,
) -> FastAPI:
    from tests.conftest import make_auth_app

    return make_auth_app(
        settings,
        bedrock_stub[0],
        dynamodb_local,
        cognito,
        clock=clock,
        notify_owner=lambda subject, body: sent.append((subject, body)),
    )


@pytest.fixture
def visitor(app_: FastAPI) -> Iterator[TestClient]:
    with TestClient(app_) as client:
        yield client


def join(client: TestClient, email: str = "new@example.com", **more: str) -> Any:
    return client.post("/v1/waitlist", json={"email": email, **more})


def test_joining_needs_no_sign_in_and_tells_the_owner(
    visitor: TestClient, waitlist: WaitlistRepository, sent: Sent
) -> None:
    response = join(visitor, "  New.Person@Example.com ", name="Asha", use="Order\nquestions")
    assert (response.status_code, response.json()) == (202, {"status": "received"})
    assert "set-cookie" not in response.headers
    (entry,) = waitlist.list()
    assert (entry.email, entry.name, entry.use) == (
        "new.person@example.com",
        "Asha",
        "Order questions",
    )
    ((subject, body),) = sent
    assert subject == "Cordin waitlist: new request"
    assert "uv run python scripts/invite.py add new.person@example.com" in body
    assert "Use:   Order questions" in body


def test_the_same_address_twice_changes_nothing_and_answers_alike(
    visitor: TestClient, waitlist: WaitlistRepository, sent: Sent
) -> None:
    first = join(visitor, name="Asha")
    again = join(visitor, "NEW@example.com", name="Someone else")
    assert (again.status_code, again.json()) == (first.status_code, first.json())
    assert [e.name for e in waitlist.list()] == ["Asha"]
    assert len(sent) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"email": "no-at-sign"},
        {"email": "a@b"},
        {"email": "two@@example.com"},
        {"email": "x@example.com; rm -rf /"},
        {"email": "$(whoami)@example.com"},
        {"email": "a@example.com", "name": "n" * 81},
        {"email": "a@example.com", "use": "u" * 501},
        {"email": "a@example.com", "name": "bell\x07"},
        {"email": "a@example.com", "role": "owner"},
        {},
    ],
)
def test_bad_requests_store_and_send_nothing(
    body: dict[str, str], visitor: TestClient, waitlist: WaitlistRepository, sent: Sent
) -> None:
    assert visitor.post("/v1/waitlist", json=body).status_code == 422
    assert waitlist.list() == []
    assert sent == []


def test_a_day_has_a_cap_that_resets(
    app_: FastAPI,
    visitor: TestClient,
    dynamodb_local: LocalDynamo,
    clock: FakeClock,
    sent: Sent,
    waitlist: WaitlistRepository,
) -> None:
    app_.state.waitlist = WaitlistRepository(dynamodb_local.client, TABLE, daily_cap=2)
    assert [join(visitor, f"{n}@example.com").status_code for n in range(3)] == [202, 202, 429]
    # At the cap, a listed and an unlisted address get the same answer.
    listed, unlisted = join(visitor, "0@example.com"), join(visitor, "9@example.com")
    assert listed.status_code == unlisted.status_code == 429
    assert listed.json()["error"]["code"] == "waitlist_full"
    assert len(waitlist.list()) == len(sent) == 2
    clock.advance(timedelta(hours=24))
    assert join(visitor, f"{uuid.uuid4().hex}@example.com").status_code == 202


def test_a_failed_email_still_keeps_the_entry(
    app_: FastAPI, visitor: TestClient, waitlist: WaitlistRepository
) -> None:
    def broken(subject: str, body: str) -> None:
        raise RuntimeError("SNS is down")

    app_.state.notify_owner = broken
    assert join(visitor).status_code == 202
    assert len(waitlist.list()) == 1


def test_the_owner_can_remove_an_entry(visitor: TestClient, waitlist: WaitlistRepository) -> None:
    join(visitor)
    assert waitlist.remove("new@example.com") is True
    assert waitlist.remove("new@example.com") is False
    assert waitlist.list() == []
