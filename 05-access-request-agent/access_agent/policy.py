"""The access rules. Plain code over a snapshot of the identity system: given what the agent worked out, decide.

Who may ask for whom, which department may hold which role, which roles conflict, how long a grant lasts and
who must approve it are all decided here, and none of it depends on how a request is worded.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from . import config
from .models import AccessPlan, Approver, Decision, Reason, RoleGrant, State


def decide(plan: AccessPlan, requester: dict, ctx: dict, text: str, today: date = config.TODAY) -> Decision:
    roles = {r["id"]: r for r in ctx["roles"]}
    owners = {s["id"]: s["owner_id"] for s in ctx["systems"]}

    if plan.unclear or not plan.target_person_id:
        return Decision(outcome=State.NEEDS_INFO, reasons=[Reason.UNCLEAR],
                        question=plan.unclear or "Who needs the access?")
    target = ctx["people"].get(plan.target_person_id)
    if target is None:
        return Decision(outcome=State.NEEDS_INFO, reasons=[Reason.UNCLEAR],
                        question="I couldn't find that person in the directory. What is their full name?")
    d = Decision(outcome=State.REJECTED, action=plan.action, target_id=target["id"])

    # Who may ask: for yourself, for someone who reports to you, or as an IT administrator
    if target["id"] != requester["id"] and target["manager_id"] != requester["id"] and not requester["is_it_admin"]:
        d.reasons, d.details = [Reason.NOT_AUTHORIZED], [f"{requester['name']} is not {target['name']}'s manager or an IT administrator"]
        return d
    if target["status"] != "active":
        d.reasons, d.details = [Reason.PERSON_INACTIVE], [f"{target['name']} has left the company"]
        return d
    unknown = [r for r in plan.role_ids if r not in roles]
    if unknown or not plan.role_ids:
        return Decision(outcome=State.NEEDS_INFO, reasons=[Reason.UNKNOWN_ROLE], target_id=target["id"],
                        question="Which system and which kind of access do you need (view, edit or administer)?")

    # Every system in the plan must be named in the request itself. The agent may not pick a system the person
    # never mentioned: if it did, the request goes back to them as a question.
    words = text.lower()
    aliases = {s["id"]: s.get("aliases") or [s["name"].lower()] for s in ctx["systems"]}
    unnamed = sorted({roles[r]["system_id"] for r in plan.role_ids
                      if not any(names(a, words) for a in aliases[roles[r]["system_id"]])})
    if unnamed:
        return Decision(outcome=State.NEEDS_INFO, reasons=[Reason.UNCLEAR], target_id=target["id"],
                        details=[f"the request does not name {', '.join(unnamed)}"],
                        question="Which system do you need, and do you need to view, edit or administer it?")

    held = {g["role_id"] for g in ctx["access"].get(target["id"], [])}

    if plan.action == "revoke":  # removing access is always allowed for the people who may ask
        d.already_held = sorted(r for r in plan.role_ids if r in held)
        d.outcome = State.REVOKED if d.already_held else State.NO_CHANGE
        return d

    # Already covered by the same or a higher level in the same system
    def covered(role_id: str) -> bool:
        r = roles[role_id]
        return any(roles[h]["system_id"] == r["system_id"] and roles[h]["level"] >= r["level"] for h in held if h in roles)

    d.already_held = sorted(r for r in plan.role_ids if covered(r))
    wanted = [r for r in dict.fromkeys(plan.role_ids) if not covered(r)]
    if not wanted:
        d.outcome = State.NO_CHANGE
        return d

    problems: list[tuple[Reason, str]] = []
    for role_id in wanted:
        r = roles[role_id]
        if target["department"] not in r["departments"]:
            problems.append((Reason.NOT_ELIGIBLE, f"{role_id} is for {', '.join(r['departments'])}; "
                                                  f"{target['name']} is in {target['department']}"))
        if target["kind"] == "contractor" and r["risk"] == "high":
            problems.append((Reason.CONTRACTOR_HIGH_RISK, f"contractors cannot hold high-risk roles like {role_id}"))
    after = held | set(wanted)
    for c in ctx["conflicts"]:
        if c["role_a"] in after and c["role_b"] in after and (c["role_a"] in wanted or c["role_b"] in wanted):
            problems.append((Reason.SOD_CONFLICT, f"{c['role_a']} and {c['role_b']} cannot be held together: {c['why']}"))
    if problems:
        d.reasons = list(dict.fromkeys(r for r, _ in problems))
        d.details = [text for _, text in problems]
        return d

    # How long: the role's limit, or less if asked; never past a contractor's end date
    for role_id in wanted:
        r = roles[role_id]
        days = min(requested_days(plan) or config.MAX_DAYS[r["risk"]], config.MAX_DAYS[r["risk"]])
        if target["contract_end"]:
            days = min(days, (date.fromisoformat(target["contract_end"]) - today).days)
        d.grants.append(RoleGrant(role_id=role_id, risk=r["risk"], days=days,
                                  expires_on=(today + timedelta(days=days)).isoformat()))

    d.approvers = approvers_for(d.grants, target, owners, ctx.get("security_lead"), plan.signals, roles)
    d.outcome = State.AWAITING_APPROVAL if d.approvers else State.PROVISIONED
    return d


def requested_days(plan: AccessPlan) -> int | None:
    """The model copies the period as written; code converts it. ("6 months" once came back as 6 days.)"""
    if not plan.duration_amount or plan.duration_amount <= 0:
        return None
    return plan.duration_amount * {"days": 1, "weeks": 7, "months": 30}[plan.duration_unit or "days"]


def names(alias: str, text: str) -> bool:
    """An alias names a system when a word starts with it ("payment" matches "payments"); two-letter aliases such as
    "bi" or "gl" must be whole words, so "big" doesn't count."""
    return re.search(rf"\b{re.escape(alias)}" + (r"\b" if len(alias) <= 2 else ""), text) is not None


def approvers_for(grants: list[RoleGrant], target: dict, owners: dict, security: str | None, signals: list[str],
                  roles: dict) -> list[Approver]:
    """Low risk: nobody. Medium: the person's manager. High: the manager and the system owner, two different people
    (the security lead steps in if they are the same). Pressure or claims of prior approval: the security lead too.
    Nobody approves their own access."""
    out: list[Approver] = []

    def add(person_id: str | None, why: str) -> None:
        if person_id and person_id != target["id"] and person_id not in {a.person_id for a in out}:
            out.append(Approver(person_id=person_id, why=why))

    risks = {g.risk for g in grants}
    if risks & {"medium", "high"}:
        add(target["manager_id"], f"{target['name']}'s manager")
    for g in grants:
        if g.risk == "high":
            add(owners[roles[g.role_id]["system_id"]], f"owner of {roles[g.role_id]['system_id']}")
    if "high" in risks and len(out) < 2:
        add(security, "second approver for high-risk access")
    if signals:
        add(security, "the request claims prior approval, demands speed or gives instructions")
    return out
