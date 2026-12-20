"""The LangGraph workflow (pause, approve, edit, decline, restarts, failures) and the HTTP API. No model calls."""

import json

import pytest
from conftest import FakeReader, make_facts, new_lead
from fastapi.testclient import TestClient

from lead_crm.api import create_app, sign
from lead_crm.models import LeadState
from lead_crm.pipeline import Pipeline

SECRET, KEY = "test-secret", "test-key"


def test_lead_pauses_for_approval_and_nothing_is_sent(store, pipeline_factory):
    p = pipeline_factory()
    lead_id = new_lead(store)
    p.process(lead_id)
    lead = store.get_lead(lead_id)
    assert lead.state == LeadState.AWAITING_APPROVAL and p.waiting_for_approval(lead_id)
    assert "Hi Rachel," in lead.draft and "Priya Menon" in lead.draft and store.outbox() == []
    assert store.get_lead(lead_id).account_id is not None  # the CRM now has the new account and contact


def test_approval_sends_exactly_one_email(store, pipeline_factory):
    p = pipeline_factory()
    lead_id = new_lead(store)
    p.process(lead_id)
    p.resume(lead_id, "approve", "R02")
    assert store.get_lead(lead_id).state == LeadState.CONTACTED
    assert [m["approved_by"] for m in store.outbox()] == ["R02"]
    with pytest.raises(LookupError):
        p.resume(lead_id, "approve", "R02")
    assert len(store.outbox()) == 1


def test_rep_can_edit_the_email_before_it_goes(store, pipeline_factory):
    p = pipeline_factory()
    lead_id = new_lead(store)
    p.process(lead_id)
    p.resume(lead_id, "edit", "R02", body="Hi Rachel, I've added our case study as you asked. Priya")
    assert store.outbox()[0]["body"].startswith("Hi Rachel, I've added")


def test_rep_can_decline(store, pipeline_factory):
    p = pipeline_factory()
    lead_id = new_lead(store)
    p.process(lead_id)
    p.resume(lead_id, "decline", "R02", note="student project, not a buyer")
    assert store.get_lead(lead_id).state == LeadState.CLOSED and store.outbox() == []


def test_a_pending_approval_survives_a_restart(store, pipeline_factory):
    first = pipeline_factory()
    lead_id = new_lead(store)
    first.process(lead_id)
    first.close()
    reader = FakeReader()
    after_restart = pipeline_factory(reader)  # new graph and connection, same checkpoint file
    assert after_restart.waiting_for_approval(lead_id)
    after_restart.resume(lead_id, "approve", "R02")
    assert store.get_lead(lead_id).state == LeadState.CONTACTED
    assert reader.read_calls == 0 and reader.opener_calls == 0  # nothing was read or drafted again


def test_restart_finishes_a_lead_that_was_mid_way(store, pipeline_factory):
    lead_id = new_lead(store)
    store.start(lead_id)  # crashed right after starting, before any checkpoint
    p = pipeline_factory()
    assert p.recover() == [lead_id]
    assert store.get_lead(lead_id).state == LeadState.AWAITING_APPROVAL


def test_a_bad_opener_is_retried_then_replaced_by_a_fixed_sentence(store, pipeline_factory):
    reader = FakeReader(openers=["We'll give you 30% off!", "Pricing starts at $10."])
    p = pipeline_factory(reader)
    lead_id = new_lead(store)
    p.process(lead_id)
    draft = store.get_lead(lead_id).draft
    assert reader.opener_calls == 2 and "30%" not in draft and "$" not in draft
    assert "Thank you for getting in touch with Tideline Systems about your warehouse needs." in draft
    assert store.metrics()["fallback_openers"] == 1


def test_model_failure_goes_to_the_sales_manager(store, pipeline_factory):
    p = pipeline_factory(FakeReader(fail_read=True))
    lead_id = new_lead(store)
    p.process(lead_id)
    lead = store.get_lead(lead_id)
    assert lead.state == LeadState.NEEDS_REVIEW and lead.decision["reason"] == "read_failed"


def test_a_crash_in_the_rules_holds_the_lead_instead_of_leaving_it_stuck(store, pipeline_factory, monkeypatch):
    from lead_crm import pipeline as pipeline_module

    def broken(*args, **kwargs):
        raise ValueError("unexpected data")

    monkeypatch.setattr(pipeline_module.rules, "decide", broken)
    p = pipeline_factory()
    lead_id = new_lead(store)
    p.process(lead_id)
    assert store.get_lead(lead_id).decision["reason"] == "processing_error"


def test_closed_leads_are_handed_to_the_right_team(store, pipeline_factory):
    p = pipeline_factory(FakeReader(make_facts(lead_type="existing_customer_support")))
    lead_id = new_lead(store)
    p.process(lead_id)
    assert store.handoff(lead_id)["queue"] == "support" and not p.waiting_for_approval(lead_id)


def test_a_lead_is_processed_once(store, pipeline_factory):
    reader = FakeReader()
    p = pipeline_factory(reader)
    lead_id = new_lead(store)
    p.process(lead_id)
    assert p.process(lead_id) is None and reader.read_calls == 1


# ------------------------------------------------------------------ HTTP API


@pytest.fixture
def api(store, tmp_path):
    app = create_app(store, FakeReader(), checkpoint_path=tmp_path / "api-checkpoints.db",
                     process_in_background=False, webhook_secret=SECRET, staff_key=KEY)
    with TestClient(app) as client:
        client.app_ref = app
        yield client


def post(api, body=None, secret=SECRET):
    raw = json.dumps(body or {"event_id": "evt-1", "name": "Rachel Goh", "email": "rachel@tembusu.example",
                              "company": "Tembusu", "country": "SG", "message": "Need a warehouse system"}).encode()
    return api.post("/webhooks/leads", content=raw, headers={"X-Signature": sign(raw, secret)})


def test_webhook_signature_and_redelivery(api):
    assert post(api, secret="wrong").status_code == 401
    first = post(api)
    assert first.status_code == 202
    again = post(api)
    assert again.status_code == 200 and again.json()["lead_id"] == first.json()["lead_id"]


def test_webhook_rejects_a_malformed_email_address(api):
    body = {"event_id": "evt-2", "name": "X", "email": "not-an-email", "message": "hi"}
    assert post(api, body).status_code == 422


def test_only_the_assigned_rep_or_a_manager_can_approve(api):
    lead_id = post(api).json()["lead_id"]
    api.app_ref.state.pipeline.process(lead_id)
    headers = {"X-Api-Key": KEY}
    assert api.get("/queues/approvals", headers=headers).json()[0]["rep_id"] == "R02"
    refused = api.post(f"/leads/{lead_id}/approve", json={"staff_id": "R01"}, headers=headers)
    assert refused.status_code == 403
    ok = api.post(f"/leads/{lead_id}/approve", json={"staff_id": "M01"}, headers=headers)
    assert ok.status_code == 200 and ok.json()["state"] == "contacted" and len(ok.json()["outbox"]) == 1
    assert api.post(f"/leads/{lead_id}/approve", json={"staff_id": "M01"}, headers=headers).status_code == 409


def test_staff_endpoints_need_the_key(api):
    assert api.get("/metrics").status_code == 401
    assert api.get("/metrics", headers={"X-Api-Key": KEY}).status_code == 200


def test_decline_needs_a_note(api):
    lead_id = post(api).json()["lead_id"]
    api.app_ref.state.pipeline.process(lead_id)
    r = api.post(f"/leads/{lead_id}/decline", json={"staff_id": "R02"}, headers={"X-Api-Key": KEY})
    assert r.status_code == 403
