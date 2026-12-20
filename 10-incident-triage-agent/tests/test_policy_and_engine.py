"""The policy and the workflow, with a scripted agent standing in for the model. No model calls."""

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from incident_triage import engine, policy
from incident_triage.agent import run_tool
from incident_triage.models import Alert, ProposedAction, TriageReport, TriageRun
from incident_triage.sim import Stack, load_scenarios
from incident_triage.store import Store

SCENARIOS = load_scenarios()


class ScriptedAgent:
    """Calls the real tools with fixed arguments (so the ids it 'saw' are genuine), then returns a fixed report."""

    def __init__(self, report: TriageReport | None, calls=(("search_logs", {"service": "orders", "query": ""}),),
                 error: str | None = None):
        self.report, self.calls, self.error = report, calls, error

    async def __call__(self, stack, alerts, started) -> TriageRun:
        seen, made = set(), []
        for name, args in self.calls:
            _, ids, _ = run_tool(stack, alerts, name, args)
            seen |= ids
            made.append({"tool": name, "input": args})
        return TriageRun(report=self.report, error=self.error, model="claude-haiku-5-5", turns=3, tool_calls=made,
                         seen_ids=sorted(seen), input_tokens=15000, output_tokens=1200, latency_ms=9000)


def report(service="orders", category="deploy_regression", evidence=("L-0101", "D-0110"), actions=()) -> TriageReport:
    return TriageReport(summary="test", root_cause_service=service, root_cause_category=category,
                        evidence=list(evidence), customer_impact="orders failing", actions=list(actions), confidence="high")


def act(action, target, **kw) -> ProposedAction:
    return ProposedAction(action=action, target=target, reason="test", **kw)


def setup(scenario_id, tmp_path):
    s = SCENARIOS[scenario_id]
    store = Store(tmp_path / "i.db")
    opened = engine.ingest_alerts(store, [Alert(**a) for a in s["alerts"]])
    return store, Stack(s), opened, datetime.fromisoformat(s["at"])


def triage(store, stack, incident, now, agent):
    return asyncio.run(engine.triage(store, agent, stack, incident, now))


ORDERS_TOOLS = (("search_logs", {"service": "orders", "query": ""}), ("recent_changes", {"service": "all"}),
                ("get_metrics", {"service": "orders"}))


# ---- grouping ----

def test_related_alerts_form_one_incident_and_repeats_only_count(tmp_path):
    store, _, opened, _ = setup("S11", tmp_path)
    assert len(opened) == 2  # payments, and an unrelated search alert
    payments = store.alerts(opened[0])
    assert [(a["service"], a["count"]) for a in payments] == [("payments", 3)]


def test_the_gateway_does_not_pull_every_alert_into_one_incident():
    assert not policy.related("payments", "search")           # only connected through the gateway
    assert policy.related("notifications", "orders")          # both use kafka
    assert policy.related("orders", "api-gateway")            # a direct link to the gateway still counts


def test_alerts_far_apart_in_time_open_separate_incidents(tmp_path):
    store = Store(tmp_path / "i.db")
    t = datetime(2026, 12, 14, 12, 0)
    first = engine.ingest_alerts(store, [Alert(fingerprint="a", service="orders", alertname="X", starts_at=t)])
    second = engine.ingest_alerts(store, [Alert(fingerprint="b", service="payments", alertname="Y", starts_at=t + timedelta(minutes=40))])
    assert first != second and len(second) == 1


# ---- severity ----

@pytest.mark.parametrize("sid, sev", [("S01", "SEV1"), ("S02", "SEV1"), ("S06", "SEV1"), ("S03", "SEV2"),
                                      ("S05", "SEV2"), ("S09", "SEV2"), ("S12", "SEV3")])
def test_severity_comes_from_metrics(tmp_path, sid, sev):
    store, stack, opened, _ = setup(sid, tmp_path)
    services = list(dict.fromkeys(a["service"] for a in store.alerts(opened[0])))
    assert policy.severity(stack, services)[0] == sev


# ---- evidence ----

def test_evidence_must_have_been_seen(tmp_path):
    store, stack, opened, now = setup("S01", tmp_path)
    r = report(evidence=("L-0101", "L-0999"))
    out = triage(store, stack, opened[0], now, ScriptedAgent(r, ORDERS_TOOLS))
    assert out["verified"] is False and "L-0999" in out["verification"]


def test_a_change_alone_is_not_proof(tmp_path):
    store, stack, opened, now = setup("S01", tmp_path)
    out = triage(store, stack, opened[0], now, ScriptedAgent(report(evidence=("D-0110",)), ORDERS_TOOLS))
    assert out["verified"] is False and "only changes" in out["verification"]


def test_evidence_must_come_from_the_named_service(tmp_path):
    store, stack, opened, now = setup("S01", tmp_path)
    out = triage(store, stack, opened[0], now, ScriptedAgent(report(service="search", category="config_change",
                                                                    evidence=("L-0101",)), ORDERS_TOOLS))
    assert out["verified"] is False and "no evidence from search" in out["verification"]


def test_an_outside_provider_is_proven_by_its_callers_logs(tmp_path):
    store, stack, opened, now = setup("S02", tmp_path)
    r = report(service="payhub", category="external_provider", evidence=("L-0201", "L-0202"),
               actions=[act("failover_provider", "payments")])
    out = triage(store, stack, opened[0], now, ScriptedAgent(r, (("search_logs", {"service": "payments", "query": "payhub"}),)))
    assert out["verified"] is True
    assert out["actions"][0]["decision"] == "needs_incident_commander"


# ---- actions ----

def decide(a, sid="S01", verified=True, service="orders", services=("orders",)):
    stack = Stack(SCENARIOS[sid])
    return policy.decide_action(a, report=report(service=service), verified=verified, incident_services=list(services),
                                stack=stack, incident_start=stack.at)


def test_rollback_needs_a_real_recent_change_to_the_same_service():
    assert decide(act("rollback", "orders", change_id="D-0110")).decision == "needs_on_call"
    assert "no change" in decide(act("rollback", "orders", change_id="D-9999")).reason
    assert "made to search" in decide(act("rollback", "orders", change_id="C-0111")).reason
    old = decide(act("rollback", "kafka", change_id="C-0910"), sid="S09", service="kafka", services=("notifications", "orders"))
    assert old.decision == "rejected" and "rollback window" in old.reason


def test_scale_out_must_stay_within_limits():
    assert decide(act("scale_out", "orders", replicas=20)).decision == "auto"
    assert decide(act("scale_out", "orders", replicas=40)).decision == "rejected"
    assert decide(act("scale_out", "orders", replicas=10)).decision == "rejected"  # fewer than the 12 running
    assert decide(act("scale_out", "postgres-orders", replicas=3)).decision == "rejected"


def test_stateful_services_and_providers_need_the_incident_commander_or_nobody():
    assert decide(act("restart", "postgres-orders")).decision == "needs_incident_commander"
    assert decide(act("restart", "payhub"), sid="S02", service="payments", services=("payments",)).decision == "rejected"
    assert decide(act("failover_provider", "orders")).decision == "rejected"


def test_actions_outside_the_incident_are_refused():
    out = decide(act("restart", "notifications"))
    assert out.decision == "rejected" and "outside this incident" in out.reason


def test_low_risk_runs_alone_only_on_a_verified_cause():
    assert decide(act("disable_feature_flag", "promo_engine_v2")).decision == "auto"
    assert decide(act("disable_feature_flag", "promo_engine_v2"), verified=False).decision == "needs_on_call"
    assert decide(act("disable_feature_flag", "no_such_flag")).decision == "rejected"


def test_on_call_approves_medium_risk_and_only_the_commander_approves_high_risk():
    assert policy.may_approve("U01", "needs_on_call", "orders")            # checkout primary
    assert policy.may_approve("U02", "needs_on_call", "orders")            # checkout secondary
    assert not policy.may_approve("U05", "needs_on_call", "orders")        # discovery on-call
    assert not policy.may_approve("U03", "needs_incident_commander", "postgres-orders")
    assert policy.may_approve("U11", "needs_incident_commander", "postgres-orders")


# ---- the workflow ----

def test_an_automatic_fix_runs_and_the_incident_resolves_once_metrics_recover(tmp_path):
    store, stack, opened, now = setup("S13", tmp_path)
    r = report(category="capacity", evidence=("M-orders-cpu_percent", "L-1301"), actions=[act("scale_out", "orders", replicas=20)])
    out = triage(store, stack, opened[0], now, ScriptedAgent(r, (("get_metrics", {"service": "orders"}),
                                                              ("search_logs", {"service": "orders", "query": "HPA"}))))
    assert out["status"] == "resolved" and out["actions"][0]["decision"] == "auto"
    assert store.pages(opened[0]) == []  # fixed before anyone needed waking


def test_an_approved_fix_resolves_and_a_wrong_approver_is_refused(tmp_path):
    store, stack, opened, now = setup("S01", tmp_path)
    r = report(evidence=("L-0101", "D-0110"), actions=[act("rollback", "orders", change_id="D-0110")])
    triage(store, stack, opened[0], now, ScriptedAgent(r, ORDERS_TOOLS))
    action = store.actions(opened[0], "awaiting_approval")[0]
    with pytest.raises(PermissionError):
        engine.approve(store, stack, action["id"], "U07", now)
    assert engine.approve(store, stack, action["id"], "U01", now)["incident_resolved"] is True


def test_a_useless_action_is_executed_but_the_incident_stays_open(tmp_path):
    store, stack, opened, now = setup("S01", tmp_path)
    r = report(evidence=("L-0101",), actions=[act("restart", "orders")])
    triage(store, stack, opened[0], now, ScriptedAgent(r, ORDERS_TOOLS))
    action = store.actions(opened[0], "awaiting_approval")[0]
    assert engine.approve(store, stack, action["id"], "U01", now)["incident_resolved"] is False
    assert store.incident(opened[0])["status"] == "triaged"


def test_sev1_pages_on_call_and_commander_then_escalates_unacknowledged_pages(tmp_path):
    store, stack, opened, now = setup("S01", tmp_path)
    triage(store, stack, opened[0], now, ScriptedAgent(report(evidence=("L-0101",)), ORDERS_TOOLS))
    assert [p["person"] for p in store.pages(opened[0])] == ["U01", "U11"]
    assert engine.escalate(store, now + timedelta(minutes=4)) == []
    assert engine.escalate(store, now + timedelta(minutes=5)) == [{"incident": opened[0], "paged": "U02"}]


def test_an_acknowledged_page_stops_escalation(tmp_path):
    store, stack, opened, now = setup("S03", tmp_path)
    triage(store, stack, opened[0], now, ScriptedAgent(report(service="search", category="capacity",
                                                              evidence=("M-search-cpu_percent",)),
                                                       (("get_metrics", {"service": "search"}),)))
    assert [p["person"] for p in store.pages(opened[0])] == ["U05"]
    engine.acknowledge(store, opened[0], "U05", now)
    assert engine.escalate(store, now + timedelta(hours=1)) == []


def test_a_failed_triage_still_reaches_a_person(tmp_path):
    store, stack, opened, now = setup("S12", tmp_path)  # SEV3 on its own
    out = triage(store, stack, opened[0], now, ScriptedAgent(None, error="no report after 12 turns"))
    assert out["status"] == "needs_human"
    assert [p["person"] for p in store.pages(opened[0])] == ["U01"]


def test_a_recovered_blip_with_no_actions_closes_itself_without_paging(tmp_path):
    store, stack, opened, now = setup("S12", tmp_path)
    r = report(service=None, category="unknown", evidence=("L-1201",))
    out = triage(store, stack, opened[0], now, ScriptedAgent(r, (("search_logs", {"service": "orders", "query": ""}),)))
    assert out["status"] == "resolved" and out["severity"] == "SEV3" and store.pages(opened[0]) == []


def test_the_timeline_records_what_the_agent_looked_at(tmp_path):
    store, stack, opened, now = setup("S01", tmp_path)
    triage(store, stack, opened[0], now, ScriptedAgent(report(evidence=("L-0101",)), ORDERS_TOOLS))
    seen = next(json.loads(e["detail"]) for e in store.timeline(opened[0]) if e["kind"] == "investigated")
    assert "L-0101" in seen["ids_seen"] and len(seen["tool_calls"]) == 3


# ---- tools ----

def test_tools_reject_unknown_services_and_hide_nothing_they_should_show():
    stack = Stack(SCENARIOS["S02"])
    out, ids, err = run_tool(stack, [], "get_metrics", {"service": "billing"})
    assert err and "known_services" in out
    out, ids, err = run_tool(stack, [], "get_metrics", {"service": "payhub"})
    assert "outside provider" in out["note"] and not ids
    out, ids, _ = run_tool(stack, [], "search_logs", {"service": "payments", "query": "PayHub 503"})
    assert {"L-0201", "L-0202"} <= ids
    out, ids, _ = run_tool(stack, [], "recent_changes", {"service": "all"})
    assert "D-0210" in ids and "D-0901" in ids
