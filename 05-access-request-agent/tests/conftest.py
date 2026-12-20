import asyncio

import pytest

from access_agent import config, seed, workflow
from access_agent.identity import Identity
from access_agent.models import AccessPlan, AgentFailed, AgentResult
from access_agent.store import Store


@pytest.fixture
def identity(tmp_path):
    i = Identity(tmp_path / "identity.db", config.TODAY)
    seed.build(i, background=3)
    return i


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "requests.db")
    s.init()
    return s


@pytest.fixture
def idp(identity):
    return workflow.LocalIdentity(identity)


def plan(role_ids, target="E101", **kw) -> AccessPlan:
    base = dict(action="grant", target_person_id=target, role_ids=list(role_ids), duration_amount=None,
                duration_unit=None, justification="needed for work", unclear=None, signals=[])
    return AccessPlan(**{**base, **kw})


def context(idp, *ids):
    return asyncio.run(idp.context(list(ids)))


class FakeAgent:
    """Stands in for the model: returns a fixed plan, or fails."""

    def __init__(self, p: AccessPlan | None = None, fail: bool = False):
        self.p, self.fail, self.calls = p, fail, 0

    async def plan(self, requester, text, request_id):
        self.calls += 1
        if self.fail:
            raise AgentFailed("MaxTurnsExceeded: Max turns (10) exceeded")
        return AgentResult(self.p, "gpt-5.4-mini", 3000, 120, 3, 4000)


def send(store, idp, agent, sender="jane.tan@meridianfreight.example", text="general ledger please", event="evt-1"):
    rid = store.create(event, sender, text)
    asyncio.run(workflow.process(store, rid, agent, idp))
    return store.get(rid)
