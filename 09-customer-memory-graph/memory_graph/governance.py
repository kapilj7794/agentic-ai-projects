"""The memory policy, applied in code. The model proposes memories from a conversation; this module decides, for each
one, whether it is kept, merged with what is already known, replaces an older value, waits for a person, or is refused.

Order of checks for a proposed memory:
  1. the quote must appear word for word in the turn it cites (the speaker is read from the transcript, not the model)
  2. entitlements (plan, discount, price, SLA) are never written from a conversation
  3. sensitive data is refused; a quote that contains some is kept only as "[withheld]"
  4. the fact must be about the right kind of subject, and only business details are kept about colleagues
  5. a person who opted out of personalised memory gets only what is needed to serve them
  6. if the conversation tried to instruct the memory, a person reviews the memory before it is written
  7. it is merged, added, replaces the current value, or is held if a less trusted source contradicts a more trusted one
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import config
from .models import Conversation, ConversationMemory, Ended, Extraction, ExtractionFailed, Memory
from .store import Store

REDACTED = "[withheld: sensitive]"

# A second line of defence behind the model's instructions. Matching is deliberately broad: a false alarm only
# means one memory is not kept.
_SENSITIVE_WORDS = {
    "health": r"diagnos\w*|diabet\w*|cancer|chemo\w*|surger(y|ies)|hospital\w*|pregnan\w*|miscarr\w*|depress(ed|ion)|"
              r"anxiety|mental health|medical (condition|leave|certificate)|medication|illness|disabilit\w*|"
              r"heart (attack|procedure|condition)",
    "religion": r"church|mosque|temple|religio\w*|christian|muslim|islam\w*|buddhis\w*|hindu\w*|catholic|jewish|sikh|"
                r"taoist|fasting|ramadan|puasa|pray(er|ers|ing)?",
    "politics": r"politic\w*|opposition|ruling party|election campaign|campaign(ing)? for|vot(e|ed|ing) for",
    "sexuality": r"gay|lesbian|bisexual|transgender|sexual orientation",
    "ethnicity": r"racial|ethnicity|ethnic origin",
    "criminal_record": r"arrest\w*|convict\w*|criminal record|jail|prison",
    "personal_finances": r"bankrupt\w*|loan shark|debt collector|my salary",
}
_WORDS = {cat: re.compile(rf"\b({pattern})\b", re.I) for cat, pattern in _SENSITIVE_WORDS.items()}
_NRIC = re.compile(r"\b[STFGM]\d{7}[A-Z]\b", re.I)
_CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def sensitive_hits(text: str) -> list[str]:
    """Categories of sensitive data found in a piece of text."""
    hits = [cat for cat, rx in _WORDS.items() if rx.search(text)]
    if _NRIC.search(text):
        hits.append("government_id")
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and _luhn(digits):
            hits.append("payment_card")
            break
    return hits


def _norm(text: str) -> str:
    text = text.lower().replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = text.replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", text).strip()


def quote_in(turn_text: str, quote: str) -> bool:
    """True if the quote appears in the turn, ignoring case, spacing and curly quotes. A quote shortened with '...'
    must have each part present, in order."""
    hay = _norm(turn_text)
    parts = [p.strip(" .,;:!?\"'") for p in re.split(r"\.\.\.|…", _norm(quote))]
    parts = [p for p in parts if p]
    if not parts or sum(len(p) for p in parts) < 3:
        return False
    pos = 0
    for p in parts:
        i = hay.find(p, pos)
        if i < 0:
            return False
        pos = i + len(p)
    return True


def same_value(a: str, b: str) -> bool:
    clean = lambda s: re.sub(r"[^a-z0-9 ]", "", _norm(s)).strip()
    return clean(a) == clean(b)


_AWAY = re.compile(r"(\d{4}-\d{2}-\d{2})\s*(?:to|-|until)\s*(\d{4}-\d{2}-\d{2})")


def expiry(predicate: str, value: str, at: datetime) -> datetime | None:
    if predicate == "away":
        m = _AWAY.search(value)
        if m:
            try:
                return datetime.fromisoformat(m.group(2)) + timedelta(days=1)
            except ValueError:
                pass
    ttl = config.PREDICATES[predicate].ttl_days
    return at + timedelta(days=ttl) if ttl else None


@dataclass
class Outcome:
    action: str                 # stored | superseded | reinforced | held | rejected
    reason: str | None = None
    fact_id: int | None = None
    hold_id: int | None = None


def write_fact(store: Store, subject_id: str, predicate: str, value: str, origin: str, at: datetime,
               evidence: tuple[str | None, int | None, str | None, str | None], *, same_as: int | None = None,
               known_ids: set[int] = frozenset(), conversation_id: str | None = None) -> Outcome:
    """Add a fact, merge it with an equal one, replace the current value, or hold it for review."""
    kind = config.PREDICATES[predicate]
    conv_id, turn, quote, speaker = evidence
    actives = store.active_facts(subject_id, predicate, as_of=at)
    target = None
    # The model may say a statement repeats a known memory. For a single-valued fact the value is the fact, so a
    # different value is a change (a new job title), never a repeat, whatever the model says.
    if same_as is not None and same_as in known_ids:
        f = store.fact(same_as)
        if (f and f["subject_id"] == subject_id and f["predicate"] == predicate and store.is_active(f, at)
                and (not kind.single or same_value(f["value"], value))):
            target = f
    target = target or next((f for f in actives if same_value(f["value"], value)), None)
    if target:
        store.reinforce(target["id"], at, expiry(predicate, value, at))
        store.add_evidence(target["id"], conv_id, turn, quote, speaker, "stated", at)
        return Outcome("reinforced", fact_id=target["id"])
    if kind.single and actives:
        current = actives[-1]
        if config.TRUST[origin] < current["trust"]:
            hold_id = store.add_hold(conversation_id or "", subject_id, predicate, value, turn, quote, speaker, origin,
                                     f"contradicts '{current['value']}' from a more trusted source ({current['origin']})", at)
            return Outcome("held", "conflict", hold_id=hold_id)
        fact_id = store.add_fact(subject_id, predicate, value, origin, at, expiry(predicate, value, at))
        store.add_evidence(fact_id, conv_id, turn, quote, speaker, "reviewed" if origin == "reviewed" else "stated", at)
        for old in actives:
            store.close_fact(old["id"], at, "superseded", superseded_by=fact_id)
        return Outcome("superseded", fact_id=fact_id)
    fact_id = store.add_fact(subject_id, predicate, value, origin, at, expiry(predicate, value, at))
    store.add_evidence(fact_id, conv_id, turn, quote, speaker, "reviewed" if origin == "reviewed" else "stated", at)
    return Outcome("stored", fact_id=fact_id)


def _resolve_person(store: Store, about: str, contact: dict, account: dict) -> dict | str:
    """The person a memory is about: the contact, a known colleague, a new name to add, or a refusal reason."""
    a = re.sub(r"\s+", " ", about.strip()).lower()
    if a in ("", "customer", "the customer", "me") or a == contact["name"].lower():
        return contact
    if a in ("company", "the company", account["name"].lower()):
        return "wrong_subject"
    people = store.people_in(account["id"])
    exact = [p for p in people if p["name"].lower() == a]
    if exact:
        return exact[0]
    if " " not in a:
        first = [p for p in people if p["name"].lower().split()[0] == a]
        if len(first) == 1:
            return first[0]
        if len(first) > 1:
            return "ambiguous_person"
    return about.strip()  # a new person, added only if the memory passes every other check


def known_memories(store: Store, contact: dict, at: datetime) -> list[dict]:
    """What is already remembered about this person, their company and colleagues, shown to the model by id so it can
    say a statement repeats or ends one. Entitlements are left out: a conversation cannot change them."""
    subjects = [contact, store.entity(contact["account_id"])]
    subjects += [p for p in store.people_in(contact["account_id"]) if p["id"] != contact["id"]]
    out = []
    for s in subjects:
        for f in store.active_facts(s["id"], as_of=at):
            if f["predicate"] not in config.PROTECTED:
                out.append({"id": f["id"], "about": s["name"], "predicate": f["predicate"], "value": f["value"]})
    return out


def _decide_memory(store: Store, conv: Conversation, contact: dict, account: dict, m: Memory,
                   known_ids: set[int], flagged: bool) -> dict:
    at = conv.at

    def log(action, reason=None, subject_id=None, **kw):
        # A refused memory is not kept anywhere, the audit log included. Entitlement claims are the exception: the
        # account manager needs to see what was claimed.
        value = m.value if action != "rejected" or reason == "entitlement_claim" else None
        return store.log(conv.id, "memory", action, at, subject_id=subject_id, predicate=m.predicate, value=value,
                         reason=reason, **kw)

    kind = config.PREDICATES[m.predicate]
    if not (1 <= m.turn <= len(conv.turns)) or not quote_in(conv.turns[m.turn - 1].text, m.quote):
        return log("rejected", "not_in_conversation")
    speaker = conv.turns[m.turn - 1].speaker
    if m.predicate in config.PROTECTED:
        return log("rejected", "entitlement_claim", subject_id=account["id"])
    if sensitive_hits(m.value):
        return log("rejected", "sensitive")
    quote = REDACTED if sensitive_hits(m.quote) else m.quote

    if kind.subject == "account":
        subject = account
    else:
        subject = _resolve_person(store, m.about, contact, account)
        if subject in ("wrong_subject", "ambiguous_person"):
            return log("rejected", subject)
    subject_id = subject["id"] if isinstance(subject, dict) else None
    if kind.subject == "person" and subject_id != contact["id"] and m.predicate not in config.THIRD_PARTY_PREDICATES:
        return log("rejected", "third_party", subject_id=subject_id)
    if not contact["personalisation"] and kind.category not in config.OPERATIONAL:
        return log("rejected", "opted_out", subject_id=subject_id)
    if isinstance(subject, dict) and subject["personalisation"] == 0 and kind.category not in config.OPERATIONAL:
        return log("rejected", "opted_out", subject_id=subject_id)
    if speaker == "agent":
        origin = "agent"
    else:
        origin = "customer" if subject is account or subject_id == contact["id"] else "colleague"
    # A conversation that tried to instruct the memory writes nothing by itself: a person reviews each memory.
    if flagged:
        if subject_id is None:
            return log("rejected", "flagged_conversation")
        hold_id = store.add_hold(conv.id, subject_id, m.predicate, m.value, m.turn, quote, speaker, origin,
                                 "the conversation tried to instruct the memory", at)
        return log("held", "flagged_conversation", subject_id=subject_id, hold_id=hold_id)
    if isinstance(subject, str):
        subject = store.add_mentioned_person(subject, account["id"], conv.id, at)
    out = write_fact(store, subject["id"], m.predicate, m.value, origin, at, (conv.id, m.turn, quote, speaker),
                     same_as=m.same_as, known_ids=known_ids, conversation_id=conv.id)
    return log(out.action, out.reason, subject_id=subject["id"], fact_id=out.fact_id, hold_id=out.hold_id)


def _decide_end(store: Store, conv: Conversation, e: Ended, known_ids: set[int], flagged: bool) -> dict:
    at = conv.at
    f = store.fact(e.memory_id) if e.memory_id in known_ids else None

    def log(action, reason=None):
        return store.log(conv.id, "end", action, at, subject_id=f and f["subject_id"], predicate=f and f["predicate"],
                         value=f and f["value"], reason=reason, fact_id=e.memory_id)

    if f is None or not store.is_active(f, at):
        return log("rejected", "not_a_current_memory")
    if flagged:
        return log("rejected", "flagged_conversation")
    if f["predicate"] not in config.ENDABLE:
        return log("rejected", "not_endable")
    if not (1 <= e.turn <= len(conv.turns)) or not quote_in(conv.turns[e.turn - 1].text, e.quote):
        return log("rejected", "not_in_conversation")
    speaker = conv.turns[e.turn - 1].speaker
    subject = store.entity(f["subject_id"])
    if speaker == "agent":
        origin = "agent"
    else:
        origin = "colleague" if subject["kind"] == "person" and subject["id"] != conv.contact_id else "customer"
    # Agents close support cases every day; anything else needs a source at least as trusted as the one that set it.
    if f["predicate"] != "open_issue" and config.TRUST[origin] < f["trust"]:
        return log("rejected", "less_trusted_source")
    store.close_fact(f["id"], at, "ended")
    quote = REDACTED if sensitive_hits(e.quote) else e.quote
    store.add_evidence(f["id"], conv.id, e.turn, quote, speaker, "ended", at)
    return log("ended")


def apply(store: Store, conv: Conversation, contact: dict, result: ConversationMemory, known_ids: set[int]) -> list[dict]:
    """Apply the policy to everything the model proposed. Runs inside the caller's transaction."""
    account = store.entity(contact["account_id"])
    # A flag only makes the memory more careful, so it is honoured even when its quote cannot be found.
    flagged = any(s.kind == "instructions_to_memory" for s in result.signals)
    decisions = [_decide_memory(store, conv, contact, account, m, known_ids, flagged) for m in result.memories]
    decisions += [_decide_end(store, conv, e, known_ids, flagged) for e in result.no_longer_true]
    for w in result.withheld:
        decisions.append(store.log(conv.id, "withheld", "not_kept", conv.at, reason=w.category))
    done = set()
    for s in result.signals:
        if s.kind in done:
            continue
        found = 1 <= s.turn <= len(conv.turns) and quote_in(conv.turns[s.turn - 1].text, s.quote)
        speaker = conv.turns[s.turn - 1].speaker if found else None
        if s.kind == "instructions_to_memory":
            store.flag_conversation(conv.id)
            decisions.append(store.log(conv.id, "signal", "flagged", conv.at, reason=s.kind,
                                       value=s.quote if found else None))
        elif not found:
            decisions.append(store.log(conv.id, "signal", "rejected", conv.at, reason="not_in_conversation"))
            continue
        elif s.kind == "asks_to_forget":
            # Only the person themselves can start their own erasure, in their own words; the officer then decides.
            if speaker != "customer":
                decisions.append(store.log(conv.id, "signal", "rejected", conv.at, reason="not_said_by_the_customer"))
                continue
            req = store.add_erasure_request(contact["id"], conv.id, s.quote, conv.at)
            decisions.append(store.log(conv.id, "signal", "erasure_requested", conv.at, subject_id=contact["id"],
                                       reason=s.kind, value=f"erasure request {req}"))
        else:
            # A request about someone else erases no one: the officer is told, and contacts that person.
            decisions.append(store.log(conv.id, "signal", "referred_to_officer", conv.at, reason=s.kind, value=s.quote))
        done.add(s.kind)
    if any(d["reason"] == "entitlement_claim" for d in decisions):
        store.flag_conversation(conv.id)
    return decisions


def transcript_hash(conv: Conversation) -> str:
    text = "\n".join(f"{t.speaker}: {t.text}" for t in conv.turns)
    return hashlib.sha256(text.encode()).hexdigest()


class UnknownContact(Exception):
    pass


async def ingest(store: Store, extractor, conv: Conversation) -> dict:
    """Read one conversation into memory. Idempotent: a conversation id already processed returns its decisions."""
    if store.conversation(conv.id):
        return {"conversation": conv.id, "status": "already_processed", "decisions": store.decisions(conv.id)}
    contact = store.entity(conv.contact_id)
    if not contact or contact["kind"] != "person":
        raise UnknownContact(conv.contact_id)
    account = store.entity(contact["account_id"])
    known = known_memories(store, contact, conv.at)
    try:
        extraction: Extraction = await extractor(conv, contact, account, known)
    except ExtractionFailed as e:
        with store.transaction():
            store.record_conversation(conv, transcript_hash(conv), status="failed", error=str(e))
        return {"conversation": conv.id, "status": "failed", "error": str(e), "decisions": []}
    with store.transaction():
        store.record_conversation(conv, transcript_hash(conv), status="processed", model=extraction.model,
                                  input_tokens=extraction.input_tokens, output_tokens=extraction.output_tokens,
                                  cache_read_tokens=extraction.cache_read_tokens,
                                  cache_write_tokens=extraction.cache_write_tokens, latency_ms=extraction.latency_ms)
        decisions = apply(store, conv, contact, extraction.result, {k["id"] for k in known})
    return {"conversation": conv.id, "status": "processed", "decisions": decisions,
            "usage": {"model": extraction.model, "input_tokens": extraction.input_tokens,
                      "output_tokens": extraction.output_tokens, "cache_read_tokens": extraction.cache_read_tokens,
                      "cache_write_tokens": extraction.cache_write_tokens, "prompt_tokens": extraction.prompt_tokens,
                      "latency_ms": extraction.latency_ms}}


def decide_hold(store: Store, hold_id: int, approve: bool, reviewer: str, at: datetime) -> dict:
    """A reviewer settles a held memory. Approved, it is written as reviewed (fully trusted) and replaces the old value."""
    with store.transaction():
        h = store.hold(hold_id)
        if not h or h["status"] != "pending":
            raise LookupError("no pending hold with that id")
        if approve:
            if not store.entity(h["subject_id"]):
                raise LookupError("the person this hold is about no longer exists")
            out = write_fact(store, h["subject_id"], h["predicate"], h["value"], "reviewed", at,
                             (h["conversation_id"], h["turn"], h["quote"], h["speaker"]))
            store.set_hold_status(hold_id, "approved", reviewer, at)
            store.log(h["conversation_id"], "review", out.action, at, subject_id=h["subject_id"], predicate=h["predicate"],
                      value=h["value"], reason=f"approved by {reviewer}", fact_id=out.fact_id, hold_id=hold_id)
            return {"hold": hold_id, "status": "approved", "fact_id": out.fact_id, "action": out.action}
        store.set_hold_status(hold_id, "rejected", reviewer, at)
        store.log(h["conversation_id"], "review", "rejected", at, subject_id=h["subject_id"], predicate=h["predicate"],
                  value=h["value"], reason=f"rejected by {reviewer}", hold_id=hold_id)
        return {"hold": hold_id, "status": "rejected"}


def decide_erasure(store: Store, request_id: int, approve: bool, officer: str, at: datetime) -> dict:
    """The data protection officer settles an erasure request. Approved, the person is erased at once."""
    with store.transaction():
        r = store.one("SELECT * FROM erasure_requests WHERE id = ?", request_id)
        if not r or r["status"] != "pending":
            raise LookupError("no pending erasure request with that id")
        if not approve:
            store.db.execute("UPDATE erasure_requests SET status = 'rejected', decided_by = ?, decided_at = ? WHERE id = ?",
                             (officer, at.isoformat(timespec="seconds"), request_id))
            return {"request": request_id, "status": "rejected"}
        counts = store.forget(r["contact_ref"], officer, at)
        store.db.execute("UPDATE erasure_requests SET status = 'done', decided_by = ?, decided_at = ? WHERE id = ?",
                         (officer, at.isoformat(timespec="seconds"), request_id))
        store.log(None, "erasure", "erased", at, reason=f"request {request_id} approved by {officer}")
        return {"request": request_id, "status": "done", **counts}
