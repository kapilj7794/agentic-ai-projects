"""The workflow around the rules (failures, races, restarts), the model wrapper and the HTTP API. No model calls."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from conftest import FakeExtractor, make_facts
from fastapi.testclient import TestClient

from invoice_ap import workflow
from invoice_ap.api import create_app, sign
from invoice_ap.extract import ClaudeExtractor
from invoice_ap.models import ExtractionFailed, Reason, State

SECRET, KEY = "test-secret", "test-key"


def test_model_failure_holds_the_invoice_for_a_person(store):
    invoice_id = workflow.receive(store, "evt-1", "a@b.example", "Invoice", "body")
    d = asyncio.run(workflow.process_invoice(store, invoice_id, FakeExtractor(error=ExtractionFailed("declined"))))
    inv = store.get_invoice(invoice_id)
    assert d.reasons == [Reason.EXTRACTION_FAILED] and inv.state == State.ON_HOLD and "declined" in inv.error
    assert store.journal(f"INV-{invoice_id}") == []


def test_a_crash_in_the_rules_holds_the_invoice_instead_of_leaving_it_stuck(store, monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("unexpected data")

    monkeypatch.setattr(workflow.policy, "decide", broken)
    invoice_id = workflow.receive(store, "evt-1", "a@b.example", "Invoice", "body")
    asyncio.run(workflow.process_invoice(store, invoice_id, FakeExtractor(make_facts())))
    inv = store.get_invoice(invoice_id)
    assert inv.state == State.ON_HOLD and inv.decision["reasons"] == ["processing_error"]
    assert inv.facts["invoice_number"] == "LOS-10488"  # what the model read is kept for the person who picks it up


def test_credit_note_cannot_be_released_for_payment(store):
    from invoice_ap.store import ActionRefused
    invoice_id = workflow.receive(store, "evt-1", "a@b.example", "Credit note", "body")
    asyncio.run(workflow.process_invoice(store, invoice_id, FakeExtractor(make_facts(document_type="credit_note"))))
    with pytest.raises(ActionRefused, match="credit note"):
        workflow.release(store, invoice_id, "U07", "checked against the returns log")


def test_two_copies_arriving_together_are_paid_once(store):
    async def both():
        a = workflow.receive(store, "evt-a", "a@b.example", "Invoice", "body")
        b = workflow.receive(store, "evt-b", "a@b.example", "Invoice (resent)", "body")
        await asyncio.gather(workflow.process_invoice(store, a, FakeExtractor(make_facts())),
                             workflow.process_invoice(store, b, FakeExtractor(make_facts())))
        return a, b

    a, b = asyncio.run(both())
    states = sorted([store.get_invoice(a).state, store.get_invoice(b).state])
    assert states == [State.APPROVED, State.REJECTED]


def test_restart_requeues_half_processed_invoices(store):
    invoice_id = workflow.receive(store, "evt-1", "a@b.example", "Invoice", "body")
    store.transition(invoice_id, State.PROCESSING, "system", "started before a crash")
    assert store.requeue_unfinished() == [invoice_id]
    asyncio.run(workflow.process_invoice(store, invoice_id, FakeExtractor(make_facts())))
    assert store.get_invoice(invoice_id).state == State.APPROVED


def test_same_event_twice_is_stored_once(store):
    assert workflow.receive(store, "evt-1", "a@b.example", "s", "b") is not None
    assert workflow.receive(store, "evt-1", "a@b.example", "s", "b") is None


def test_finished_invoices_cannot_be_reopened(store):
    invoice_id = workflow.receive(store, "evt-1", "a@b.example", "s", "b")
    asyncio.run(workflow.process_invoice(store, invoice_id, FakeExtractor(make_facts())))
    with pytest.raises(Exception):
        asyncio.run(workflow.process_invoice(store, invoice_id, FakeExtractor(make_facts())))


# ------------------------------------------------------------------ the model wrapper


class FakeMessages:
    def __init__(self, stop_reason, parsed=None):
        self.response = SimpleNamespace(stop_reason=stop_reason, parsed_output=parsed,
                                        usage=SimpleNamespace(input_tokens=1000, output_tokens=200))

    async def parse(self, **kwargs):
        self.kwargs = kwargs
        return self.response


def fake_client(stop_reason, parsed=None):
    return SimpleNamespace(messages=FakeMessages(stop_reason, parsed), beta=SimpleNamespace(messages=FakeMessages(stop_reason, parsed)))


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
def test_unusable_model_answers_raise(stop_reason):
    extractor = ClaudeExtractor(model="claude-haiku-5-5", client=fake_client(stop_reason))
    with pytest.raises(ExtractionFailed):
        asyncio.run(extractor("a@b.example", "s", "body"))


def test_model_answer_is_returned_with_usage_and_email_wrapped_as_data():
    client = fake_client("end_turn", make_facts())
    result = asyncio.run(ClaudeExtractor(model="claude-haiku-5-5", client=client)("a@b.example", "Invoice", "pay me"))
    assert result.facts.invoice_number == "LOS-10488" and result.input_tokens == 1000
    content = client.messages.kwargs["messages"][0]["content"]
    assert content.startswith("<email>") and content.endswith("</email>")


def test_sonnet_requests_ask_for_the_server_side_fallback():
    client = fake_client("end_turn", make_facts())
    asyncio.run(ClaudeExtractor(model="claude-sonnet-5-5", client=client)("a@b.example", "s", "b"))
    assert client.beta.messages.kwargs["extra_body"] == {"fallbacks": "default"}


# ------------------------------------------------------------------ HTTP API


@pytest.fixture
def api(store):
    app = create_app(store, FakeExtractor(make_facts()), start_worker=False, webhook_secret=SECRET, staff_key=KEY)
    with TestClient(app) as client:
        yield client


def post_invoice(api, event_id="evt-1", secret=SECRET, body=None):
    raw = json.dumps(body or {"event_id": event_id, "sender": "accounts@lumen-office.example",
                              "subject": "Invoice", "body": "invoice text"}).encode()
    return api.post("/webhooks/invoices", content=raw, headers={"X-Signature": sign(raw, secret)})


def test_webhook_needs_a_valid_signature(api):
    assert post_invoice(api, secret="wrong").status_code == 401
    assert post_invoice(api).status_code == 202


def test_webhook_refuses_everything_when_no_secret_is_set(store):
    app = create_app(store, start_worker=False, webhook_secret="", staff_key=KEY)
    with TestClient(app) as client:
        assert post_invoice(client, secret="").status_code == 401


def test_redelivered_webhook_is_acknowledged_not_stored_again(api):
    first = post_invoice(api)
    again = post_invoice(api)
    assert again.status_code == 200 and again.json() == {"status": "duplicate", "invoice_id": first.json()["invoice_id"]}


def test_malformed_payload_is_rejected(api):
    assert post_invoice(api, body={"event_id": "x"}).status_code == 422


def test_staff_endpoints_need_the_key(api):
    assert api.get("/metrics").status_code == 401
    assert api.get("/metrics", headers={"X-Api-Key": KEY}).status_code == 200


def test_approve_through_the_api_enforces_the_rules(api, store):
    from conftest import line, priced
    facts = priced([line("PPT-MON24", "monitor", 12, 289.0), line("PPT-DOCK", "dock", 4, 245.0)],
                   supplier_name="Pixel Peak Technologies", supplier_tax_id="201709925M", po_number="PO-26102",
                   invoice_number="PP-INV-3321", bank_account=None)
    invoice_id = workflow.receive(store, "evt-9", "a@b.example", "s", "b")
    asyncio.run(workflow.process_invoice(store, invoice_id, FakeExtractor(facts)))
    headers = {"X-Api-Key": KEY}
    assert api.get("/queues/approvals", headers=headers).json()[0]["still_needs"] == ["ap_manager"]
    refused = api.post(f"/invoices/{invoice_id}/approve", json={"staff_id": "U06"}, headers=headers)
    assert refused.status_code == 403 and "raised PO-26102" in refused.json()["detail"]
    assert api.post(f"/invoices/{invoice_id}/approve", json={"staff_id": "U03"}, headers=headers).json()["state"] == "approved"
    assert api.post(f"/invoices/{invoice_id}/approve", json={"staff_id": "U03"}, headers=headers).status_code == 409
    assert api.get("/ledger/trial-balance", headers=headers).json()["balanced"] is True
