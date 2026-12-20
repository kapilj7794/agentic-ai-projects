"""The HTTP API with a scripted agent. No model calls."""

import json
from datetime import datetime

from fastapi.testclient import TestClient
from test_policy_and_engine import ORDERS_TOOLS, SCENARIOS, ScriptedAgent, act, report

from incident_triage.api import create_app, sign
from incident_triage.store import Store

SECRET, STAFF = "hook-secret", "staff-key"
H = {"X-API-Key": STAFF}


def client(tmp_path, agent=None):
    agent = agent or ScriptedAgent(report(evidence=("L-0101", "D-0110"),
                                          actions=[act("rollback", "orders", change_id="D-0110")]), ORDERS_TOOLS)
    app = create_app(Store(tmp_path / "i.db"), agent, webhook_secret=SECRET, staff_key=STAFF, background=False)
    return TestClient(app)


def post_alerts(c, scenario_id, secret=SECRET, tamper=False):
    body = json.dumps({"alerts": SCENARIOS[scenario_id]["alerts"]}).encode()
    sig = sign(secret, body)
    return c.post("/webhooks/alerts", content=body + (b" " if tamper else b""),
                  headers={"X-Signature": sig, "Content-Type": "application/json"})


def test_webhook_needs_a_valid_signature(tmp_path):
    c = client(tmp_path)
    c.post("/sim/load/S01", headers=H)
    assert post_alerts(c, "S01", secret="wrong").status_code == 401
    assert post_alerts(c, "S01", tamper=True).status_code == 401
    assert post_alerts(c, "S01").status_code == 200


def test_staff_endpoints_need_the_key(tmp_path):
    c = client(tmp_path)
    assert c.get("/incidents").status_code == 401
    assert c.post("/sim/load/S01").status_code == 401
    assert c.get("/incidents", headers=H).status_code == 200


def test_alert_to_approved_fix_over_http(tmp_path):
    c = client(tmp_path)
    c.post("/sim/load/S01", headers=H)
    opened = post_alerts(c, "S01").json()["incidents_opened"]
    inc = c.get(f"/incidents/{opened[0]}", headers=H).json()
    assert inc["severity"] == "SEV1" and inc["verified"] == 1 and len(inc["alerts"]) == 3
    action = c.get("/actions", headers=H).json()[0]
    assert c.post(f"/actions/{action['id']}/approve", json={"person": "U05"}, headers=H).status_code == 403
    done = c.post(f"/actions/{action['id']}/approve", json={"person": "U01"}, headers=H).json()
    assert done["incident_resolved"] is True
    assert c.get(f"/incidents/{opened[0]}", headers=H).json()["status"] == "resolved"
    assert c.get("/metrics", headers=H).json()["resolved"] == 1


def test_ack_and_escalation_over_http(tmp_path):
    c = client(tmp_path, ScriptedAgent(report(evidence=("L-0101",)), ORDERS_TOOLS))
    c.post("/sim/load/S01", headers=H)
    incident = post_alerts(c, "S01").json()["incidents_opened"][0]
    assert c.post("/escalations/run", params={"minutes_later": 6}, headers=H).json() == [{"incident": incident, "paged": "U02"}]
    assert c.post(f"/incidents/{incident}/ack", json={"person": "U02"}, headers=H).status_code == 200
    assert c.post(f"/incidents/{incident}/ack", json={"person": "U09"}, headers=H).status_code == 409


def test_alerts_before_an_environment_is_loaded_are_refused(tmp_path):
    assert post_alerts(client(tmp_path), "S01").status_code == 409
