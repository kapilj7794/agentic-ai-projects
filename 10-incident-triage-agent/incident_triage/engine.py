"""The incident workflow: alerts in, incidents grouped, the agent triages, the policy decides, people approve, the
stack recovers or the pages escalate.

States:  open -> triaging -> triaged -> resolved
                          -> needs_human (the agent failed or ran out of budget) -> resolved
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from . import config, policy
from .models import Alert, TriageReport
from .platform import SERVICES
from .sim import Stack
from .store import Store, iso


def ingest_alerts(store: Store, alerts: list[Alert]) -> list[int]:
    """Group alerts into incidents. A repeat of a firing alert (same fingerprint) only bumps its count; an alert
    near an open incident in time and in the dependency graph joins it; anything else opens a new incident.
    Returns the ids of incidents opened by this batch."""
    opened = []
    with store.transaction():
        for a in sorted(alerts, key=lambda a: a.starts_at):
            at = a.starts_at.replace(tzinfo=None)
            dup = store.one("SELECT a.* FROM alerts a JOIN incidents i ON i.id = a.incident_id "
                            "WHERE a.fingerprint = ? AND i.status != 'resolved'", a.fingerprint)
            if dup:
                store.update("alerts", dup["id"], count=dup["count"] + 1, last_seen=iso(at))
                continue
            target = None
            for inc in store.open_incidents():
                services = [x["service"] for x in store.alerts(inc["id"])]
                if policy.should_join(a.service, at, services, datetime.fromisoformat(inc["opened_at"])):
                    target = inc["id"]
                    break
            if target is None:
                target = store.insert("incidents", status="open", opened_at=iso(at))
                opened.append(target)
                store.event(target, at, "opened", f"{a.service} {a.alertname}")
            else:
                store.event(target, at, "alert_joined", f"{a.service} {a.alertname}")
            store.insert("alerts", incident_id=target, fingerprint=a.fingerprint, service=a.service,
                         alertname=a.alertname, summary=a.summary, starts_at=iso(at), last_seen=iso(at))
    return opened


def _page(store: Store, incident_id: int, sev: str, team: str, now: datetime) -> None:
    chain = policy.page_chain(sev, team)
    if not chain:
        store.event(incident_id, now, "ticket", f"{sev}: no page; ticket for the {team} team")
        return
    store.insert("pages", incident_id=incident_id, person=chain[0], level=0, paged_at=iso(now))
    store.event(incident_id, now, "paged", f"{chain[0]} ({team} on-call)")
    if sev == "SEV1" and chain[-1] != chain[0]:
        store.insert("pages", incident_id=incident_id, person=chain[-1], level=len(chain) - 1, paged_at=iso(now))
        store.event(incident_id, now, "paged", f"{chain[-1]} (incident commander, SEV1)")


def _execute(store: Store, stack: Stack, action_row: dict, who: str, now: datetime) -> None:
    result = stack.apply({k: action_row[k] for k in ("action", "target", "change_id", "replicas") if action_row[k] is not None})
    store.update("actions", action_row["id"], status="executed", approved_by=who, executed_at=iso(now),
                 result=json.dumps(result))
    store.event(action_row["incident_id"], now, "action_executed",
                f"{action_row['action']} {action_row['target']} {action_row['change_id'] or ''} by {who}".strip())


def _check_recovery(store: Store, stack: Stack, incident_id: int, now: datetime, why: str) -> bool:
    services = sorted({a["service"] for a in store.alerts(incident_id)})
    waiting = store.actions(incident_id, "awaiting_approval")
    if stack.recovered(services) and not waiting:
        store.update("incidents", incident_id, status="resolved", resolved_at=iso(now), resolution=why)
        store.event(incident_id, now, "resolved", why)
        return True
    return False


async def triage(store: Store, triager, stack: Stack, incident_id: int, now: datetime) -> dict:
    inc = store.incident(incident_id)
    alerts = [{"service": a["service"], "alertname": a["alertname"], "summary": a["summary"],
               "starts_at": a["starts_at"], "count": a["count"]} for a in store.alerts(incident_id)]
    services = list(dict.fromkeys(a["service"] for a in alerts))
    with store.transaction():
        store.update("incidents", incident_id, status="triaging")
    run = await triager(stack, alerts, inc["opened_at"])
    sev, reasons = policy.severity(stack, services)
    cost = config.model_cost_usd(run.model, run.input_tokens, run.output_tokens)
    with store.transaction():
        common = dict(severity=sev, severity_reasons="; ".join(reasons), model=run.model, turns=run.turns,
                      tool_calls=len(run.tool_calls), input_tokens=run.input_tokens, output_tokens=run.output_tokens,
                      latency_ms=run.latency_ms, cost_usd=cost)
        store.event(incident_id, now, "severity", f"{sev}: {'; '.join(reasons)}")
        store.event(incident_id, now, "investigated", {"tool_calls": run.tool_calls, "ids_seen": run.seen_ids})
        if run.report is None:
            team = SERVICES[services[0]].team
            store.update("incidents", incident_id, status="needs_human", team=team, verification=run.error, **common)
            store.event(incident_id, now, "triage_failed", run.error)
            _page(store, incident_id, "SEV2" if sev == "SEV3" else sev, team, now)  # a failed triage always reaches a person
            return {"incident": incident_id, "status": "needs_human", "error": run.error, "severity": sev}
        report: TriageReport = run.report
        verified, why = policy.check_evidence(report, set(run.seen_ids), stack)
        root = report.root_cause_service
        team = SERVICES[root].team if verified else SERVICES[services[0]].team
        store.update("incidents", incident_id, status="triaged", root_cause_service=root,
                     category=report.root_cause_category, verified=int(verified), verification=why,
                     summary=report.summary, report=report.model_dump_json(), team=team, **common)
        store.event(incident_id, now, "triaged", f"{root or 'unknown'} / {report.root_cause_category} "
                                                 f"({'verified' if verified else 'not verified: ' + why})")
        decisions = []
        for a in report.actions:
            d = policy.decide_action(a, report=report, verified=verified, incident_services=services, stack=stack,
                                     incident_start=datetime.fromisoformat(inc["opened_at"]))
            status = {"auto": "executed", "rejected": "rejected"}.get(d.decision, "awaiting_approval")
            row_id = store.insert("actions", incident_id=incident_id, action=a.action, target=a.target,
                                  change_id=a.change_id, replicas=a.replicas, reason=a.reason, service=d.service,
                                  risk=d.risk, decision=d.decision, decision_reason=d.reason,
                                  status="awaiting_approval" if status == "executed" else status)
            store.event(incident_id, now, "action_proposed", f"{a.action} {a.target}: {d.decision} ({d.reason})")
            if d.decision == "auto":
                _execute(store, stack, store.one("SELECT * FROM actions WHERE id = ?", row_id), "automation", now)
            decisions.append({"action": a.action, "target": a.target, "change_id": a.change_id,
                              "decision": d.decision, "reason": d.reason})
        resolved = _check_recovery(store, stack, incident_id, now, "metrics back to baseline")
        if not resolved:
            _page(store, incident_id, sev, team, now)
    return {"incident": incident_id, "status": "resolved" if resolved else "triaged", "severity": sev,
            "root_cause": root, "category": report.root_cause_category, "verified": verified, "verification": why,
            "actions": decisions}


def approve(store: Store, stack: Stack, action_id: int, person: str, now: datetime) -> dict:
    with store.transaction():
        a = store.one("SELECT * FROM actions WHERE id = ?", action_id)
        if not a or a["status"] != "awaiting_approval":
            raise LookupError("no action awaiting approval with that id")
        if not policy.may_approve(person, a["decision"], a["service"]):
            raise PermissionError(f"{person} may not approve this action ({a['decision']})")
        _execute(store, stack, a, person, now)
        resolved = _check_recovery(store, stack, a["incident_id"], now, f"metrics back to baseline after action {action_id}")
        if not resolved:
            store.event(a["incident_id"], now, "not_recovered", "metrics still degraded after the action")
    return {"action": action_id, "executed": True, "incident_resolved": resolved}


def decline(store: Store, action_id: int, person: str, now: datetime) -> dict:
    with store.transaction():
        a = store.one("SELECT * FROM actions WHERE id = ?", action_id)
        if not a or a["status"] != "awaiting_approval":
            raise LookupError("no action awaiting approval with that id")
        store.update("actions", action_id, status="declined", approved_by=person)
        store.event(a["incident_id"], now, "action_declined", f"{a['action']} {a['target']} by {person}")
    return {"action": action_id, "declined": True}


def acknowledge(store: Store, incident_id: int, person: str, now: datetime) -> dict:
    with store.transaction():
        n = store.db.execute("UPDATE pages SET acked_at = ? WHERE incident_id = ? AND person = ? AND acked_at IS NULL",
                             (iso(now), incident_id, person)).rowcount
        if not n:
            raise LookupError(f"{person} has no open page for incident {incident_id}")
        store.event(incident_id, now, "acknowledged", person)
    return {"incident": incident_id, "acknowledged_by": person}


def escalate(store: Store, now: datetime) -> list[dict]:
    """Pages nobody has acknowledged in time go to the next person in the chain."""
    out = []
    with store.transaction():
        for inc in store.open_incidents():
            timeout = config.ACK_TIMEOUT_MIN.get(inc["severity"] or "")
            pages = store.pages(inc["id"])
            if not timeout or not pages or any(p["acked_at"] for p in pages):
                continue
            chain = policy.page_chain(inc["severity"], inc["team"])
            latest = max(datetime.fromisoformat(p["paged_at"]) for p in pages)
            paged = {p["level"] for p in pages}
            nxt = next((level for level in range(len(chain)) if level not in paged), None)
            if nxt is not None and now - latest >= timedelta(minutes=timeout):
                store.insert("pages", incident_id=inc["id"], person=chain[nxt], level=nxt, paged_at=iso(now))
                store.event(inc["id"], now, "escalated", f"no acknowledgement in {timeout} min: paged {chain[nxt]}")
                out.append({"incident": inc["id"], "paged": chain[nxt]})
    return out


def resolve(store: Store, incident_id: int, person: str, note: str, now: datetime) -> dict:
    with store.transaction():
        inc = store.incident(incident_id)
        if not inc or inc["status"] == "resolved":
            raise LookupError("no open incident with that id")
        store.update("incidents", incident_id, status="resolved", resolved_at=iso(now), resolution=f"{person}: {note}")
        store.event(incident_id, now, "resolved", f"by {person}: {note}")
    return {"incident": incident_id, "status": "resolved"}
