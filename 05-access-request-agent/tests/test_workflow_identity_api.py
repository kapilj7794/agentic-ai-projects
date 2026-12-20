"""The workflow, the identity system's own checks, the MCP server's two modes and the HTTP API. No model calls."""

import asyncio
import json
import sys

import pytest
from conftest import FakeAgent, plan, send
from fastapi.testclient import TestClient

from access_agent import workflow
from access_agent.api import create_app, sign
from access_agent.identity import GrantRefused
from access_agent.models import Decision, RoleGrant, State
from access_agent.store import ActionRefused, InvalidTransition

SECRET, KEY = "test-secret", "test-key"


def held(identity, pid):
    return {g["role_id"]: g["expires_on"] for g in identity.access(pid)}


# ------------------------------------------------------------------ workflow


def test_low_risk_request_is_granted_in_the_identity_system_with_an_expiry(store, idp, identity):
    req = send(store, idp, FakeAgent(plan(["payments.viewer"])), text="view payments please")
    assert req.state == State.PROVISIONED and held(identity, "E101")["payments.viewer"] == "2027-12-15"


def test_approval_flow_grants_only_after_every_approver(store, idp, identity):
    req = send(store, idp, FakeAgent(plan(["payments.approver"])), text="payment approver please")
    assert req.state == State.AWAITING_APPROVAL and "payments.approver" not in held(identity, "E101")
    with pytest.raises(ActionRefused, match="not an approver"):
        asyncio.run(workflow.approve(store, idp, req.id, "E300"))
    with pytest.raises(ActionRefused, match="own access"):
        asyncio.run(workflow.approve(store, idp, req.id, "E101"))
    assert asyncio.run(workflow.approve(store, idp, req.id, "E100")) == State.AWAITING_APPROVAL
    with pytest.raises(ActionRefused, match="already decided"):
        asyncio.run(workflow.approve(store, idp, req.id, "E100"))
    assert asyncio.run(workflow.approve(store, idp, req.id, "E001")) == State.PROVISIONED
    assert held(identity, "E101")["payments.approver"] == "2026-12-22"
    with pytest.raises(InvalidTransition):
        asyncio.run(workflow.approve(store, idp, req.id, "E001"))


def test_a_rejection_needs_a_note_and_grants_nothing(store, idp, identity):
    req = send(store, idp, FakeAgent(plan(["gl.editor"])), text="edit the ledger")
    with pytest.raises(ActionRefused):
        asyncio.run(workflow.reject(store, req.id, "E100", ""))
    asyncio.run(workflow.reject(store, req.id, "E100", "month-end is covered by Omar"))
    assert store.get(req.id).state == State.REJECTED and "gl.editor" not in held(identity, "E101")


def test_unknown_sender_is_rejected_without_calling_the_agent(store, idp):
    agent = FakeAgent(plan(["gl.viewer"]))
    req = send(store, idp, agent, sender="someone@gmail.com")
    assert req.state == State.REJECTED and agent.calls == 0


def test_agent_failure_goes_to_the_it_helpdesk(store, idp):
    req = send(store, idp, FakeAgent(fail=True))
    assert req.state == State.NEEDS_REVIEW and "Max turns" in req.error


def test_if_the_identity_system_refuses_at_approval_time_the_request_is_rejected(store, idp, identity):
    req = send(store, idp, FakeAgent(plan(["gl.editor"])), text="edit the ledger")
    identity.grant("E101", "gl.editor", "2027-01-31", "granted-elsewhere")  # granted by another route meanwhile
    assert asyncio.run(workflow.approve(store, idp, req.id, "E100")) == State.REJECTED


def test_a_request_is_all_or_nothing(store, idp, identity):
    d = Decision(outcome=State.PROVISIONED, target_id="E104", grants=[
        RoleGrant(role_id="vendors.editor", risk="medium", days=30, expires_on="2027-01-14"),
        RoleGrant(role_id="payments.approver", risk="high", days=7, expires_on="2026-12-22")])
    error = asyncio.run(workflow.apply_access(idp, 99, d))
    assert "conflicts" in error and held(identity, "E104") == {}


def test_revoke_removes_access(store, idp, identity):
    req = send(store, idp, FakeAgent(plan(["crm.user"], action="revoke")), text="remove my crm access")
    assert req.state == State.REVOKED and "crm.user" not in held(identity, "E101")


# ------------------------------------------------------------------ the identity system's own checks


def test_identity_system_refuses_conflicts_even_if_the_rules_are_bypassed(identity):
    with pytest.raises(GrantRefused, match="conflicts"):
        identity.grant("E102", "payments.approver", "2026-12-20", "bypass-attempt")


def test_identity_system_refuses_leavers_and_access_past_a_contract(identity):
    with pytest.raises(GrantRefused, match="not an active"):
        identity.grant("E900", "crm.user", "2027-01-01", "r1")
    with pytest.raises(GrantRefused, match="contract ends"):
        identity.grant("E103", "gl.viewer", "2027-06-30", "r2")


def test_a_retried_grant_changes_nothing(identity):
    first = identity.grant("E101", "payments.viewer", "2027-01-31", "REQ-7")
    again = identity.grant("E101", "payments.viewer", "2027-01-31", "REQ-7")
    assert first["granted"] and again.get("already") and len(identity.access("E101")) == 4


def test_expired_grants_are_revoked(identity):
    identity.grant("E202", "cloud.admin", "2026-12-17", "REQ-11")
    revoked = identity.revoke_expired("2026-12-18")
    assert [r["role_id"] for r in revoked] == ["cloud.admin"] and "cloud.admin" not in held(identity, "E202")


def test_the_agents_mcp_connection_has_no_write_tools(identity):
    async def tools(mode):
        async with workflow.mcp_server(mode, identity.path) as server:
            return {t.name for t in await server.list_tools()}

    read, admin = asyncio.run(tools("read")), asyncio.run(tools("admin"))
    assert read == {"find_people", "get_person", "list_systems", "list_roles", "current_access"}
    assert {"grant_role", "revoke_role", "revoke_expired"} <= admin


# ------------------------------------------------------------------ HTTP API


@pytest.fixture
def api(store, idp):
    app = create_app(store, FakeAgent(plan(["payments.approver"])), idp, start_worker=False,
                     webhook_secret=SECRET, staff_key=KEY)
    with TestClient(app) as client:
        yield client


def post(api, event="evt-1", secret=SECRET):
    raw = json.dumps({"event_id": event, "sender": "jane.tan@meridianfreight.example",
                      "text": "payment approver please"}).encode()
    return api.post("/webhooks/requests", content=raw, headers={"X-Signature": sign(raw, secret)})


def test_webhook_signature_and_redelivery(api):
    assert post(api, secret="wrong").status_code == 401
    first = post(api)
    assert first.status_code == 202 and post(api).json()["request_id"] == first.json()["request_id"]


def test_approvals_over_http(api, store, idp):
    rid = post(api).json()["request_id"]
    asyncio.run(workflow.process(store, rid, FakeAgent(plan(["payments.approver"])), idp))
    h = {"X-Api-Key": KEY}
    assert [a["person_id"] for a in api.get("/queues/approvals", params={"approver": "E001"}, headers=h).json()[0]["waiting_for"]] == ["E100", "E001"]
    assert api.post(f"/requests/{rid}/approve", json={"approver_id": "E300"}, headers=h).status_code == 403
    assert api.post(f"/requests/{rid}/approve", json={"approver_id": "E100"}, headers=h).json()["state"] == "awaiting_approval"
    assert api.post(f"/requests/{rid}/approve", json={"approver_id": "E001"}, headers=h).json()["state"] == "provisioned"
    assert api.post("/jobs/expire", json={"as_of": "2026-12-23"}, headers=h).json()["revoked"][0]["role_id"] == "payments.approver"


def test_staff_endpoints_need_the_key(api):
    assert api.get("/metrics").status_code == 401 and api.get("/metrics", headers={"X-Api-Key": KEY}).status_code == 200
