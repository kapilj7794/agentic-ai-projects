"""Reading memory back by purpose and time, erasure, and the HTTP API. No model calls."""

from datetime import datetime

import pytest
from conftest import FakeReader, conv, ingest, mem, sig
from fastapi.testclient import TestClient

from memory_graph import governance
from memory_graph.api import create_app
from memory_graph.store import ConsentRequired, NotFound


def build_history(store):
    """Daniel at Sentosa Outdoor Gear: a fault, a competitor, a colleague's role, then the fault fixed."""
    c1 = conv("T1", "C301", "2026-10-27T09:30:00",
              ("customer", "The scanners keep disconnecting. Management is evaluating Shopify POS. "
                           "Grace Lim handles contracts."))
    ingest(store, c1, memories=[
        mem("open_issue", "scanners disconnecting", "scanners keep disconnecting", about="company"),
        mem("considering_competitor", "Shopify POS", "evaluating Shopify POS", about="company"),
        mem("responsible_for", "contracts", "Grace Lim handles contracts", about="Grace Lim")])
    issue = store.active_facts("A3", "open_issue", as_of=c1.at)[0]
    c2 = conv("T2", "C301", "2026-11-23T11:00:00", ("customer", "The scanners have been stable since the update."))
    from memory_graph.models import Ended
    ingest(store, c2, ended=[Ended(memory_id=issue["id"], turn=1, quote="scanners have been stable")])


def predicates(pack, part="account"):
    return {(f["predicate"], f["value"]) for f in pack[part]["facts"]}


def test_support_does_not_see_sales_signals_but_account_management_does(store):
    build_history(store)
    support = store.recall("C301", "support")
    assert ("considering_competitor", "Shopify POS") not in predicates(support)
    assert "sales_signal" in support["left_out"]
    assert ("considering_competitor", "Shopify POS") in predicates(store.recall("C301", "account_management"))


def test_recall_follows_the_graph_to_colleagues_with_their_quotes(store):
    build_history(store)
    pack = store.recall("C301", "support")
    grace = next(c for c in pack["colleagues"] if c["name"] == "Grace Lim")
    contracts = next(f for f in grace["facts"] if f["predicate"] == "responsible_for")
    assert contracts["source"] == "colleague"
    assert contracts["evidence"][0]["quote"] == "Grace Lim handles contracts"
    assert ("plan_tier", "Enterprise") in predicates(pack)


def test_recall_can_look_back_in_time(store):
    build_history(store)
    now = store.recall("C301", "support")
    then = store.recall("C301", "support", datetime(2026, 11, 1))
    assert ("open_issue", "scanners disconnecting") not in predicates(now)
    assert ("open_issue", "scanners disconnecting") in predicates(then)
    before = store.recall("C301", "support", datetime(2026, 10, 1))
    assert not any(f["predicate"] == "open_issue" for f in before["account"]["facts"])


def test_marketing_needs_consent_and_sees_only_preferences_and_usage(store):
    with pytest.raises(ConsentRequired):
        store.recall("C102", "marketing")
    c = conv("T1", "C201", "2026-10-20T11:00:00", ("customer", "WhatsApp me. Delivery time slots would be great."))
    ingest(store, c, memories=[mem("preferred_channel", "WhatsApp", "WhatsApp me"),
                               mem("feature_request", "delivery time slots", "Delivery time slots", about="company")])
    pack = store.recall("C201", "marketing")
    assert ("preferred_channel", "WhatsApp") in predicates(pack, "contact")
    assert pack["account"]["facts"] == [] and pack["colleagues"] == []


def test_facts_expire(store):
    c = conv("T1", "C101", "2026-10-01T10:00:00", ("customer", "The kitchen display freezes."))
    ingest(store, c, memories=[mem("open_issue", "kitchen display freezes", "kitchen display freezes", about="company")])
    assert store.recall("C101", "support", datetime(2026, 11, 29))["account"]["facts"][-1]["predicate"] == "open_issue"
    assert all(f["predicate"] != "open_issue" for f in store.recall("C101", "support", datetime(2026, 12, 1))["account"]["facts"])


def test_erasure_leaves_no_trace_of_the_person_but_keeps_the_company(store):
    c1 = conv("T1", "C501", "2026-11-02T14:00:00",
              ("customer", "Call me after 3pm. The booking page shows the wrong time zone for our Bali retreat."))
    ingest(store, c1, memories=[mem("contact_hours", "after 3pm", "Call me after 3pm"),
                                mem("open_issue", "wrong time zone on booking page", "wrong time zone for our Bali retreat",
                                    about="company")])
    c2 = conv("T2", "C501", "2026-12-07T09:00:00", ("customer", "Please delete all my personal data."))
    ingest(store, c2, signals=[sig("asks_to_forget", "delete all my personal data")])
    request = store.erasure_requests()[0]
    out = governance.decide_erasure(store, request["id"], True, "DPO-1", datetime(2026, 12, 8))
    assert out["status"] == "done" and out["facts_deleted"] == 3 and out["conversations_deleted"] == 2
    with pytest.raises(NotFound):
        store.recall("C501", "support")
    everything = str([store.q(f"SELECT * FROM {t}") for t in
                      ("entities", "facts", "evidence", "conversations", "decisions", "holds", "erasure_requests")]).lower()
    for trace in ("siew ping", "c501", "3pm", "bali", "time zone"):
        assert trace not in everything
    assert store.entity("A5") and store.active_facts("A5", "plan_tier")
    assert store.one("SELECT COUNT(*) AS n FROM tombstones")["n"] == 1


def test_erasure_keeps_facts_that_other_people_also_stated(store):
    say = "The receipt printer prints blank receipts."
    ingest(store, conv("T1", "C301", "2026-11-01T10:00:00", ("customer", say)),
           memories=[mem("open_issue", "printer prints blank receipts", "printer prints blank receipts", about="company")])
    ingest(store, conv("T2", "C302", "2026-11-02T10:00:00", ("customer", say)),
           memories=[mem("open_issue", "printer prints blank receipts", "printer prints blank receipts", about="company")])
    store.forget("C301", "DPO-1", datetime(2026, 11, 3))
    store.db.commit()
    issue = store.active_facts("A3", "open_issue", as_of=datetime(2026, 11, 3))
    assert len(issue) == 1 and [e["conversation_id"] for e in store.evidence_for(issue[0]["id"])] == ["T2"]


def test_people_mentioned_only_by_the_erased_person_go_with_them(store):
    c = conv("T1", "C101", "2026-11-30T10:00:00", ("customer", "Farid Ismail is our new outlet manager."))
    ingest(store, c, memories=[mem("role", "outlet manager", "new outlet manager", about="Farid Ismail")])
    store.forget("C101", "DPO-1", datetime(2026, 12, 1))
    store.db.commit()
    assert [p["name"] for p in store.people_in("A1")] == ["Arjun Nair"]


# ---- HTTP API ----

SERVICE, STAFF = "svc-test-key", "staff-test-key"


@pytest.fixture
def api(store):
    reader = FakeReader(memories=[mem("role", "Head of IT and Digital", "now Head of IT and Digital")])
    app = create_app(store, reader, service_key=SERVICE, staff_key=STAFF, clock=lambda: datetime(2026, 12, 1))
    return TestClient(app)


BODY = {"id": "W1", "contact_id": "C301", "channel": "chat", "at": "2026-11-23T11:00:00",
        "turns": [{"speaker": "customer", "text": "I'm now Head of IT and Digital."}]}


def test_every_endpoint_needs_the_right_key(api):
    assert api.post("/conversations", json=BODY).status_code == 401
    assert api.post("/conversations", json=BODY, headers={"X-API-Key": STAFF}).status_code == 401
    assert api.get("/holds", headers={"X-API-Key": SERVICE}).status_code == 401
    assert api.get("/metrics", headers={"X-API-Key": STAFF}).status_code == 200


def test_endpoints_refuse_everything_when_no_key_is_configured(store):
    client = TestClient(create_app(store, FakeReader(), service_key="", staff_key=""))
    assert client.post("/conversations", json=BODY, headers={"X-API-Key": ""}).status_code == 401
    assert client.get("/holds", headers={"X-API-Key": ""}).status_code == 401


def test_ingest_hold_review_and_recall_over_http(api):
    r = api.post("/conversations", json=BODY, headers={"X-API-Key": SERVICE}).json()
    assert r["decisions"][0]["action"] == "held"
    holds = api.get("/holds", headers={"X-API-Key": STAFF}).json()
    assert [h["subject_name"] for h in holds] == ["Daniel Koh"]
    settled = api.post(f"/holds/{holds[0]['id']}/approve", json={"reviewer": "U01"}, headers={"X-API-Key": STAFF})
    assert settled.json()["action"] == "superseded"
    assert api.post(f"/holds/{holds[0]['id']}/approve", json={"reviewer": "U01"},
                    headers={"X-API-Key": STAFF}).status_code == 409
    pack = api.get("/contacts/C301/memory", params={"purpose": "support", "as_of": "2026-12-02T00:00:00"},
                   headers={"X-API-Key": SERVICE}).json()
    assert ("role", "Head of IT and Digital") in {(f["predicate"], f["value"]) for f in pack["contact"]["facts"]}


def test_recall_errors_over_http(api):
    h = {"X-API-Key": SERVICE}
    assert api.get("/contacts/C999/memory", headers=h).status_code == 404
    assert api.get("/contacts/C102/memory", params={"purpose": "marketing"}, headers=h).status_code == 403
    assert api.get("/contacts/C101/memory", params={"purpose": "gossip"}, headers=h).status_code == 422


def test_unknown_contact_is_refused(api):
    assert api.post("/conversations", json={**BODY, "contact_id": "C999"}, headers={"X-API-Key": SERVICE}).status_code == 404


def test_erasure_over_http(api, store):
    ingest(store, conv("T9", "C501", "2026-12-07T09:00:00", ("customer", "Delete my data please.")),
           signals=[sig("asks_to_forget", "Delete my data please")])
    h = {"X-API-Key": STAFF}
    req = api.get("/erasure-requests", headers=h).json()[0]
    done = api.post(f"/erasure-requests/{req['id']}/approve", json={"reviewer": "DPO-1"}, headers=h).json()
    assert done["status"] == "done"
    assert api.get("/contacts/C501/memory", headers={"X-API-Key": SERVICE}).status_code == 404
    assert api.get("/metrics", headers=h).json()["people_erased"] == 1
