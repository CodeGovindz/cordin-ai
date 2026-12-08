"""Property-based tenant isolation: for any mix of tenants and agents, every operation
sees only the caller's own agents. Grows with each new resource type (plan, Task 5)."""

import uuid

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cordin.repositories.agents import AgentNotFoundError, AgentRepository
from tests.support.agents import make_spec

ownership = st.lists(st.integers(min_value=0, max_value=2), min_size=1, max_size=12)


@settings(
    max_examples=25,
    deadline=None,  # DynamoDB Local round-trips vary in latency
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(owners=ownership, page_size=st.integers(min_value=1, max_value=5))
def test_tenants_only_ever_see_their_own_agents(
    agent_repo: AgentRepository, owners: list[int], page_size: int
) -> None:
    # Fresh tenant IDs per example: examples share one in-memory database.
    tenants = [f"p-{uuid.uuid4().hex[:16]}" for _ in range(3)]
    owned: dict[str, set[str]] = {t: set() for t in tenants}
    for index in owners:
        agent = agent_repo.create(tenants[index], make_spec())
        owned[tenants[index]].add(agent.id)

    for tenant in tenants:
        listed: set[str] = set()
        cursor = None
        while True:
            page = agent_repo.list(tenant, limit=page_size, cursor=cursor)
            assert all(a.tenant_id == tenant for a in page.items)
            listed |= {a.id for a in page.items}
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        assert listed == owned[tenant]

        for other in tenants:
            if other == tenant:
                continue
            for agent_id in owned[other]:
                with pytest.raises(AgentNotFoundError):
                    agent_repo.get(tenant, agent_id)
                with pytest.raises(AgentNotFoundError):
                    agent_repo.replace(tenant, agent_id, make_spec(), expected_revision=1)
                with pytest.raises(AgentNotFoundError):
                    agent_repo.delete(tenant, agent_id)

    # Cross-tenant attempts above changed nothing.
    for tenant, ids in owned.items():
        for agent_id in ids:
            assert agent_repo.get(tenant, agent_id).revision == 1


def test_cursor_from_another_tenant_never_reveals_their_agents(
    agent_repo: AgentRepository,
) -> None:
    a, b = f"p-{uuid.uuid4().hex[:16]}", f"p-{uuid.uuid4().hex[:16]}"
    for _ in range(4):
        agent_repo.create(a, make_spec())
    b_ids = {agent_repo.create(b, make_spec()).id for _ in range(4)}
    a_cursor = agent_repo.list(a, limit=1).next_cursor
    assert a_cursor is not None

    page = agent_repo.list(b, limit=10, cursor=a_cursor)

    assert {x.id for x in page.items} <= b_ids
