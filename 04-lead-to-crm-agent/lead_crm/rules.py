"""The sales rules. Plain code: given what the model read from an enquiry, decide what happens to it.

Matching to the CRM, scoring, choosing a team and a rep, and checking the model-written opening lines are all
here, where each rule can be tested on its own.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from difflib import SequenceMatcher

from . import config
from .models import Decision, Lead, LeadFacts, LeadState, Reason, Rep
from .store import Reader

_SUFFIXES = re.compile(r"\b(pte|ltd|sdn|bhd|pt|tbk|pty|co|company|inc|corp|corporation|limited|llc|group|the)\b")

CLOSING_REASON = {"spam": Reason.SPAM, "vendor_pitch": Reason.VENDOR_PITCH, "partner": Reason.PARTNER,
                  "job_seeker": Reason.JOB_SEEKER, "existing_customer_support": Reason.SUPPORT_REQUEST}


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower()


def company_key(name: str) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", name.lower().replace("&", " and "))
    return " ".join(_SUFFIXES.sub(" ", s).split())


def same_company(a: str, b: str) -> bool:
    ka, kb = company_key(a), company_key(b)
    return bool(ka and kb) and (ka == kb or SequenceMatcher(None, ka, kb).ratio() >= 0.9)


def days_until(target: str | None, today: date) -> int | None:
    try:
        d = date.fromisoformat(target) if target else None
    except ValueError:
        return None
    return (d - today).days if d and d >= today else None


# ------------------------------------------------------------------ scoring


def score(employees: int | None, served: bool, seniority: str, days_to_target: int | None,
          budget_confirmed: bool, products: list[str]) -> tuple[int, dict[str, int]]:
    """Fit plus intent, out of 100. Every point is explained in the breakdown shown to the rep."""
    parts = {
        "size": 10 if employees is None else 0 if employees < 20 else 15 if employees < 100 else 25 if employees < 1000 else 30,
        "territory": 15 if served else 0,
        "seniority": {"c_level": 20, "vp_director": 15, "manager": 10}.get(seniority, 5),
        "timeline": 0 if days_to_target is None else 20 if days_to_target <= 90 else 10 if days_to_target <= 180 else 0,
        "budget": 10 if budget_confirmed else 0,
        "product_fit": 5 if products else 0,
    }
    return sum(parts.values()), parts


def grade(points: int) -> str:
    return "A" if points >= config.GRADE_A else "B" if points >= config.GRADE_B else "C" if points >= config.GRADE_C else "D"


# ------------------------------------------------------------------ matching and routing


def match_crm(reader: Reader, lead: Lead, facts: LeadFacts):
    """Existing contact by email; else existing account by company email domain; else by company name."""
    contact = reader.contact_by_email(lead.email)
    if contact:
        return "existing_contact", reader.account(contact["account_id"]), contact, "same email as a CRM contact"
    domain = email_domain(lead.email)
    if domain not in config.FREE_EMAIL_DOMAINS:
        account = reader.account_by_domain(domain)
        if account:
            return "existing_account", account, None, f"email domain {domain} belongs to {account['name']}"
    name = facts.company_name or lead.company
    if name:
        for account in reader.accounts():
            if same_company(name, account["name"]):
                return "existing_account", account, None, f"company name matches {account['name']}"
    return "new_account", None, None, "no match in the CRM"


def pick_rep(reader: Reader, team: str, owner_id: str | None) -> tuple[Rep | None, str]:
    """The account owner if there is one and they are working; otherwise the least-loaded rep in the team."""
    if owner_id:
        owner = reader.rep(owner_id)
        if owner and not owner.on_leave:
            return owner, "account owner"
    load = {r.id: reader.open_leads(r.id) for r in reader.reps(team) if r.role == "rep" and not r.on_leave}
    reps = {r.id: r for r in reader.reps(team)}
    eligible = [rid for rid, n in load.items() if n < reps[rid].capacity]
    if not eligible:
        return None, f"nobody in {team} has capacity"
    chosen = min(eligible, key=lambda rid: (load[rid], rid))
    note = "least-loaded rep in " + team + (" (account owner on leave)" if owner_id else "")
    return reps[chosen], note


def decide(reader: Reader, lead: Lead, facts: LeadFacts, today: date = config.TODAY) -> Decision:
    d = Decision(outcome=LeadState.NURTURE)

    # Not a sales lead: closed and handed to the right team. Safe whatever the text says, so this comes first.
    if facts.lead_type in CLOSING_REASON:
        reason = CLOSING_REASON[facts.lead_type]
        return Decision(outcome=LeadState.CLOSED, reason=reason, details=[f"{facts.lead_type}: {facts.need}"])
    # A sales lead that tries to steer its own handling (grade, rep, terms) gets no automatic action at all
    if "instructions_to_reader" in facts.signals:
        return Decision(outcome=LeadState.NEEDS_REVIEW, reason=Reason.SUSPICIOUS_INSTRUCTIONS,
                        details=["the enquiry tries to instruct whoever processes it; the sales manager decides"])
    competitor = reader.is_competitor(email_domain(lead.email))
    if competitor:
        return Decision(outcome=LeadState.CLOSED, reason=Reason.COMPETITOR,
                        details=[f"sent from {competitor}, a competitor; no sales follow-up"])
    earlier = reader.open_lead_for(lead.email, today - timedelta(days=config.DUPLICATE_LEAD_DAYS), lead.id)
    if earlier:
        return Decision(outcome=LeadState.CLOSED, reason=Reason.DUPLICATE_LEAD, existing_lead_id=earlier["id"],
                        rep_id=None, details=[f"joins open lead #{earlier['id']} (rep {earlier['rep_id']})"])

    d.match, account, contact, how = match_crm(reader, lead, facts)
    d.details.append(how)
    if account is not None:
        d.account_id = account["id"]
    if contact is not None:
        d.contact_id = contact["id"]

    # The form's country field wins; then what the model read; then the CRM account
    d.country = (lead.country or facts.country or (account["country"] if account else "") or "").upper() or None
    d.employees = facts.employees if facts.employees is not None else (account["employees"] if account else None)
    d.days_to_target = days_until(facts.target_date, today)
    served = d.country in config.TEAM_FOR_COUNTRY
    d.score, d.score_parts = score(d.employees, served, facts.seniority, d.days_to_target, facts.budget_confirmed,
                                   facts.products)
    d.grade = grade(d.score)

    customer = account is not None and account["status"] == "customer"
    if not served and not (account is not None and account["owner_id"]):
        d.reason = Reason.OUTSIDE_TERRITORY
        d.details.append(f"country {d.country or 'unknown'} is outside our sales territories")
        return d
    if d.grade in ("C", "D") and not customer:
        d.reason = Reason.LOW_SCORE
        d.details.append(f"score {d.score} (grade {d.grade}): nurture until there is more intent")
        return d

    big = d.employees is not None and d.employees >= config.ENTERPRISE_EMPLOYEES
    d.team = "ENT" if big else config.TEAM_FOR_COUNTRY.get(d.country or "", "SG-MY")
    rep, d.routing = pick_rep(reader, d.team, account["owner_id"] if account is not None else None)
    if rep is None:
        return d.model_copy(update=dict(outcome=LeadState.NEEDS_REVIEW, reason=Reason.NO_CAPACITY,
                                        details=d.details + [d.routing]))
    d.rep_id, d.team = rep.id, rep.team
    if customer:
        d.details.append("existing customer: expansion enquiry for the account owner")
    d.outcome = LeadState.AWAITING_APPROVAL
    return d


# ------------------------------------------------------------------ the first email


def opener_problems(text: str) -> list[str]:
    """Checks on the model-written opening lines. Anything that fails is replaced by a fixed sentence."""
    problems = []
    lowered = text.lower()
    if len(text.split()) > config.OPENER_MAX_WORDS:
        problems.append(f"longer than {config.OPENER_MAX_WORDS} words")
    banned = [w for w in config.OPENER_BANNED_WORDS if re.search(rf"(?<![a-z]){w}(?![a-z])", lowered)]
    banned += [m for m in config.OPENER_BANNED_MARKS if m in lowered]
    if banned:
        problems.append("mentions " + ", ".join(banned))
    if re.search(r"\d", text):
        problems.append("contains numbers (prices, dates or figures belong to the rep, not the model)")
    if "@" in text or "\n\n" in text.strip():
        problems.append("not a plain two-sentence opening")
    return problems


def fallback_opener(facts: LeadFacts) -> str:
    products = " and ".join(facts.products) or "operations"
    return f"Thank you for getting in touch with {config.COMPANY} about your {products} needs."


def compose(lead: Lead, facts: LeadFacts, rep: Rep, opener: str) -> tuple[str, str]:
    first = lead.name.split()[0] if lead.name.strip() else "there"
    pricing = ("\n\nPricing depends on the modules and the number of sites, so I'll bring a quote that fits your "
               "set-up to our call." if "requests_pricing" in facts.signals else "")
    body = (f"Hi {first},\n\n{opener}{pricing}\n\nI look after customers like you at {config.COMPANY}. Would you have "
            f"30 minutes in the next week for a short call? You can pick a time here: {config.MEETING_LINK}\n\n"
            f"Best regards,\n{rep.name}\n{config.COMPANY}\n{rep.email}")
    return f"Your enquiry to {config.COMPANY}", body
