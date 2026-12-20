"""Incident policy in plain code: how alerts group into incidents, how severe an incident is, whether the agent's
evidence holds up, which proposed actions are allowed and who must approve them, and who gets paged.

The agent investigates and proposes. Nothing here asks the model anything.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from . import config
from .models import ProposedAction, TriageReport
from .platform import ACTIONS, INCIDENT_COMMANDER, ON_CALL, PEOPLE, SERVICES, neighbours, owner_of_flag
from .sim import Stack

# The gateway and front end touch every service, so the graph is never walked through them when grouping alerts:
# otherwise every customer-facing alert would join every incident.
HUBS = {"api-gateway", "web-app"}


def related(a: str, b: str, hops: int = config.GROUP_HOPS) -> bool:
    seen, frontier = {a}, {a}
    for _ in range(hops):
        frontier = {n for f in frontier if f == a or f not in HUBS for n in neighbours(f)} - seen
        seen |= frontier
    return b in seen


def should_join(alert_service: str, alert_start: datetime, incident_services: list[str], incident_start: datetime) -> bool:
    """An alert joins an open incident if it starts close in time and its service is close in the dependency graph."""
    if abs(alert_start - incident_start) > timedelta(minutes=config.GROUP_WINDOW_MIN):
        return False
    return any(alert_service == s or related(alert_service, s) or related(s, alert_service) for s in incident_services)


def severity(stack: Stack, services: list[str]) -> tuple[str, list[str]]:
    """SEV1: checkout is failing. SEV2: a customer-facing service is degraded, or any service breaches its SLO.
    SEV3: everything else. Read from the metrics, never from the model."""
    sev, reasons = "SEV3", []
    for s in services:
        svc = SERVICES.get(s)
        for m in stack.metrics(s):
            cur, base = m["current"], m["baseline"]
            if m["metric"] == "error_rate" and s in config.CHECKOUT_PATH and cur >= config.SEV1_ERROR_RATE:
                return "SEV1", [f"{s} error rate {cur}% on the checkout path"]
            if svc and svc.customer_facing and m["metric"] == "error_rate" and cur >= config.SEV2_ERROR_RATE:
                sev = "SEV2"
                reasons.append(f"{s} error rate {cur}%")
            if svc and svc.customer_facing and m["metric"] == "p99_latency_ms" and cur >= config.SEV2_LATENCY_FACTOR * base:
                sev = "SEV2"
                reasons.append(f"{s} p99 latency {cur} ms vs {base} ms")
            if "slo_max" in m and cur > m["slo_max"]:
                sev = "SEV2"
                reasons.append(f"{s} {m['metric']} {cur} above its SLO of {m['slo_max']}")
    return sev, reasons or ["no customer-facing degradation in the current metrics"]


def _id_service(evidence_id: str, stack: Stack) -> str | None:
    if evidence_id.startswith("M-"):
        return next((s for s in SERVICES if evidence_id.startswith(f"M-{s}-")), None)
    if evidence_id.startswith("L-"):
        line = next((l for l in stack.scenario["logs"] if l["id"] == evidence_id), None)
        return line["service"] if line else None
    change = stack.change(evidence_id)
    return change["service"] if change else None


def check_evidence(report: TriageReport, seen_ids: set[str], stack: Stack) -> tuple[bool, str]:
    """The root cause counts as verified only if every cited id was really returned by a tool in this triage, at
    least one is an observation (a metric or log line, not just a change that happened nearby), and the evidence
    touches the root-cause service or, for an outside provider, a service that calls it."""
    if not report.root_cause_service or report.root_cause_category == "unknown":
        return False, "no root cause named"
    if report.root_cause_service not in SERVICES:
        return False, f"unknown service {report.root_cause_service!r}"
    unseen = [e for e in report.evidence if e not in seen_ids]
    if unseen:
        return False, f"cites ids no tool returned: {', '.join(unseen)}"
    if not any(e.startswith(("M-", "L-")) for e in report.evidence):
        return False, "no metric or log line cited, only changes"
    root = report.root_cause_service
    allowed = {root} | ({s.name for s in SERVICES.values() if root in s.depends_on} if SERVICES[root].external else set())
    if not any(_id_service(e, stack) in allowed for e in report.evidence):
        return False, f"no evidence from {root}"
    return True, "evidence checked"


@dataclass
class ActionDecision:
    action: ProposedAction
    risk: str
    decision: str            # auto | needs_on_call | needs_incident_commander | rejected
    reason: str
    service: str | None      # the service the action touches


def _target_service(a: ProposedAction) -> str | None:
    return owner_of_flag(a.target) if a.action == "disable_feature_flag" else a.target


def decide_action(a: ProposedAction, *, report: TriageReport, verified: bool, incident_services: list[str],
                  stack: Stack, incident_start: datetime) -> ActionDecision:
    def no(reason, svc=None):
        return ActionDecision(a, ACTIONS[a.action].risk, "rejected", reason, svc)

    svc = _target_service(a)
    if svc is None or svc not in SERVICES:
        return no(f"unknown target {a.target!r}")
    service = SERVICES[svc]
    scope = set(incident_services) | ({report.root_cause_service} if report.root_cause_service else set())
    scope |= {n for s in list(scope) if s in SERVICES for n in neighbours(s)}
    if svc not in scope:
        return no(f"{svc} is outside this incident", svc)
    if service.external:
        return no("actions cannot target an outside provider", svc)

    risk = ACTIONS[a.action].risk
    if a.action == "scale_out":
        if not service.max_replicas:
            return no(f"{svc} cannot be scaled out by an action", svc)
        if not a.replicas or not service.replicas < a.replicas <= service.max_replicas:
            return no(f"replicas must be above the {service.replicas} running and at most {service.max_replicas}", svc)
        if service.stateful:
            risk = "medium"
    elif a.action == "rollback":
        change = stack.change(a.change_id or "")
        if not change:
            return no(f"no change {a.change_id!r}", svc)
        if change["service"] != svc:
            return no(f"{a.change_id} was made to {change['service']}, not {svc}", svc)
        made = datetime.fromisoformat(change["at"])
        if not (incident_start - timedelta(hours=config.ROLLBACK_WINDOW_H) <= made <= incident_start):
            return no(f"{a.change_id} is outside the {config.ROLLBACK_WINDOW_H}-hour rollback window", svc)
    elif a.action == "failover_provider" and svc != "payments":
        return no("only payments has a backup provider", svc)
    if service.stateful and a.action in ("restart", "rollback"):
        risk = "high"

    if risk == "high":
        return ActionDecision(a, risk, "needs_incident_commander", "high risk: the incident commander approves", svc)
    if risk == "medium":
        return ActionDecision(a, risk, "needs_on_call", f"medium risk: {service.team} on-call approves", svc)
    root = report.root_cause_service
    on_cause = root == svc or (root in SERVICES and SERVICES[root].external and root in service.depends_on)
    if verified and on_cause:
        return ActionDecision(a, risk, "auto", "low risk, reversible, on the verified root cause", svc)
    return ActionDecision(a, risk, "needs_on_call", "low risk, but the root cause is not verified or this is not it", svc)


def may_approve(person_id: str, decision: str, service: str) -> bool:
    person = PEOPLE.get(person_id)
    if not person:
        return False
    if "incident_commander" in person.roles:
        return True
    if decision == "needs_on_call":
        return person_id in ON_CALL.get(SERVICES[service].team, ())
    return False


def page_chain(sev: str, team: str) -> list[str]:
    """Who is paged, in order, if nobody acknowledges: the team's primary, its secondary, then the incident
    commander. SEV1 pages the commander straight away as well. SEV3 pages nobody (it becomes a ticket)."""
    if sev == "SEV3":
        return []
    primary, secondary = ON_CALL[team]
    chain = [primary] + ([secondary] if secondary != primary else []) + [INCIDENT_COMMANDER]
    return list(dict.fromkeys(chain))
