"""Webhook security, duplicate deliveries and staff-only endpoints."""

import json

import pytest
from fastapi.testclient import TestClient

from refund_ops.api import create_app, sign

SECRET = "test-webhook-secret"
STAFF = {"X-Api-Key": "test-staff-key"}


@pytest.fixture
def client(store):
    app = create_app(store, start_worker=False, webhook_secret=SECRET, staff_key=STAFF["X-Api-Key"])
    return TestClient(app)


def post(client, payload, secret=SECRET):
    body = json.dumps(payload).encode()
    return client.post("/webhooks/tickets", content=body, headers={"X-Signature": sign(body, secret)})


EVENT = {"event_id": "evt-1", "from_email": "aisha.rahman@example.com", "subject": "s", "body": "kettle cracked"}


def test_valid_webhook_is_accepted(client, store):
    r = post(client, EVENT)
    assert r.status_code == 202 and r.json()["status"] == "accepted"
    assert store.get_ticket(r.json()["ticket_id"]).state == "received"


def test_bad_signature_is_rejected_and_nothing_stored(client, store):
    assert post(client, EVENT, secret="wrong").status_code == 401
    assert store.tickets() == []


def test_no_secret_configured_rejects_everything(store):
    client = TestClient(create_app(store, start_worker=False, webhook_secret="", staff_key="k"))
    assert post(client, EVENT, secret="").status_code == 401


def test_redelivered_event_creates_one_ticket(client, store):
    assert post(client, EVENT).status_code == 202
    second = post(client, EVENT)
    assert second.status_code == 200 and second.json()["status"] == "duplicate"
    assert len(store.tickets()) == 1


def test_malformed_payload_is_a_client_error(client):
    assert post(client, {"event_id": "evt-2"}).status_code == 422


@pytest.mark.parametrize("path", ["/reviews", "/metrics", "/tickets/1"])
def test_staff_endpoints_need_the_key(client, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-Api-Key": "nope"}).status_code == 401


def test_metrics_with_key(client):
    post(client, EVENT)
    r = client.get("/metrics", headers=STAFF)
    assert r.status_code == 200 and r.json()["tickets_by_state"] == {"received": 1}
