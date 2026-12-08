"""AgentRepository against DynamoDB Local."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from cordin.repositories.agents import (
    AgentNotFoundError,
    AgentRepository,
    InvalidCursorError,
    RevisionMismatchError,
)
from tests.support.agents import make_spec


def test_create_then_get_round_trips(agent_repo: AgentRepository, tenant_id: str) -> None:
    spec = make_spec(
        model={
            "provider": "bedrock",
            "model_id": "us.amazon.nova-2-lite-v1:0",
            "inference": {"temperature": 0.3, "top_p": 0.9},
        }
    )

    created = agent_repo.create(tenant_id, spec)
    fetched = agent_repo.get(tenant_id, created.id)

    assert fetched == created
    assert fetched.revision == 1
    assert fetched.spec.model.inference.temperature == 0.3  # float survives Decimal storage


def test_get_missing_raises(agent_repo: AgentRepository, tenant_id: str) -> None:
    with pytest.raises(AgentNotFoundError):
        agent_repo.get(tenant_id, "agt_" + "0" * 32)


def test_replace_increments_revision(agent_repo: AgentRepository, tenant_id: str) -> None:
    agent = agent_repo.create(tenant_id, make_spec())

    updated = agent_repo.replace(
        tenant_id, agent.id, make_spec(name="Renamed"), expected_revision=1
    )

    assert updated.revision == 2
    assert updated.spec.name == "Renamed"
    assert updated.created_at == agent.created_at
    assert updated.updated_at > agent.updated_at
    assert agent_repo.get(tenant_id, agent.id) == updated


def test_stale_revision_is_rejected_and_nothing_changes(
    agent_repo: AgentRepository, tenant_id: str
) -> None:
    agent = agent_repo.create(tenant_id, make_spec())
    agent_repo.replace(tenant_id, agent.id, make_spec(name="First"), expected_revision=1)

    with pytest.raises(RevisionMismatchError) as excinfo:
        agent_repo.replace(tenant_id, agent.id, make_spec(name="Second"), expected_revision=1)

    assert excinfo.value.current_revision == 2
    assert agent_repo.get(tenant_id, agent.id).spec.name == "First"


def test_replace_missing_is_not_found(agent_repo: AgentRepository, tenant_id: str) -> None:
    with pytest.raises(AgentNotFoundError):
        agent_repo.replace(tenant_id, "agt_" + "1" * 32, make_spec(), expected_revision=1)


def test_concurrent_writers_exactly_one_wins(agent_repo: AgentRepository, tenant_id: str) -> None:
    """Real race: 8 threads update from the same revision at once."""
    agent = agent_repo.create(tenant_id, make_spec())

    def attempt(i: int) -> str:
        try:
            agent_repo.replace(tenant_id, agent.id, make_spec(name=f"w{i}"), expected_revision=1)
        except RevisionMismatchError:
            return "lost"
        return "won"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(attempt, range(8)))

    assert outcomes.count("won") == 1
    final = agent_repo.get(tenant_id, agent.id)
    assert final.revision == 2
    assert final.spec.name == f"w{outcomes.index('won')}"


def test_delete(agent_repo: AgentRepository, tenant_id: str) -> None:
    agent = agent_repo.create(tenant_id, make_spec())

    agent_repo.delete(tenant_id, agent.id)

    with pytest.raises(AgentNotFoundError):
        agent_repo.get(tenant_id, agent.id)
    with pytest.raises(AgentNotFoundError):
        agent_repo.delete(tenant_id, agent.id)


def test_list_paginates_through_everything(agent_repo: AgentRepository, tenant_id: str) -> None:
    created = {agent_repo.create(tenant_id, make_spec(name=f"a{i}")).id for i in range(7)}

    seen: list[str] = []
    cursor = None
    while True:
        page = agent_repo.list(tenant_id, limit=3, cursor=cursor)
        seen += [a.id for a in page.items]
        if page.next_cursor is None:
            break
        cursor = page.next_cursor

    assert sorted(seen) == sorted(created)
    assert len(seen) == len(set(seen))


@pytest.mark.parametrize("cursor", ["", "not-base64!!", "eyJ4IjogMX0", "eyJhIjoiLi4vLi4ifQ"])
def test_invalid_cursor_is_rejected(
    agent_repo: AgentRepository, tenant_id: str, cursor: str
) -> None:
    with pytest.raises(InvalidCursorError):
        agent_repo.list(tenant_id, limit=5, cursor=cursor)
