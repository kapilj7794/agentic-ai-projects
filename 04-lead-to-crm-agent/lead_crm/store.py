"""SQLite CRM: reps, accounts, contacts, leads, the outbox and hand-offs to other teams.

The rules run inside one write transaction together with what they decide (new account and contact, rep
assignment, state), so two leads processed at the same moment cannot both take a rep's last free slot.
An email can only be sent once per lead: the outbox enforces it.
"""

from __future__ import annotations

import math
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .models import OPEN_STATES, TRANSITIONS, Decision, Lead, LeadFacts, LeadState, Rep, Usage

SCHEMA = """
CREATE TABLE IF NOT EXISTS reps (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, team TEXT NOT NULL, role TEXT NOT NULL,
    capacity INTEGER NOT NULL, on_leave INTEGER NOT NULL DEFAULT 0, email TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, domain TEXT, country TEXT NOT NULL, employees INTEGER,
    status TEXT NOT NULL CHECK (status IN ('prospect', 'customer', 'churned')), owner_id TEXT REFERENCES reps(id),
    created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id), name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE, seniority TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS competitors (domain TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL, email TEXT NOT NULL,
    company TEXT NOT NULL DEFAULT '', country TEXT NOT NULL DEFAULT '', source TEXT NOT NULL, message TEXT NOT NULL,
    state TEXT NOT NULL, facts TEXT, decision TEXT, rep_id TEXT REFERENCES reps(id), account_id TEXT,
    contact_id TEXT, draft TEXT, error TEXT, model TEXT, input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0, latency_ms INTEGER, opener_fallback INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lead_events (
    id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id), at TEXT NOT NULL,
    from_state TEXT, to_state TEXT NOT NULL, actor TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL UNIQUE REFERENCES leads(id), to_email TEXT NOT NULL,
    from_rep TEXT NOT NULL REFERENCES reps(id), subject TEXT NOT NULL, body TEXT NOT NULL,
    approved_by TEXT NOT NULL, sent_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL UNIQUE REFERENCES leads(id), queue TEXT NOT NULL,
    note TEXT NOT NULL, created_at TEXT NOT NULL);
"""

HANDOFF_QUEUE = {"support_request": "support", "partner": "partnerships", "vendor_pitch": "procurement",
                 "job_seeker": "people_team"}


class InvalidTransition(Exception):
    """A lead was asked to make a state change the workflow does not allow."""


class ActionRefused(Exception):
    """A person asked for something the rules do not let them do. Nothing was written."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _rep(row: sqlite3.Row) -> Rep:
    return Rep(row["id"], row["name"], row["team"], row["role"], row["capacity"], bool(row["on_leave"]), row["email"])


def _lead(row: sqlite3.Row) -> Lead:
    return Lead(id=row["id"], event_id=row["event_id"], name=row["name"], email=row["email"], company=row["company"],
                country=row["country"], source=row["source"], message=row["message"], state=LeadState(row["state"]),
                facts=json.loads(row["facts"]) if row["facts"] else None,
                decision=json.loads(row["decision"]) if row["decision"] else None, rep_id=row["rep_id"],
                account_id=row["account_id"], draft=row["draft"], model=row["model"],
                input_tokens=row["input_tokens"], output_tokens=row["output_tokens"], latency_ms=row["latency_ms"],
                received_at=row["received_at"], updated_at=row["updated_at"])


class Reader:
    """Queries the rules use. Bound to one connection, so they can run inside a write transaction."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def rep(self, rep_id: str) -> Rep | None:
        row = self.conn.execute("SELECT * FROM reps WHERE id = ?", (rep_id,)).fetchone()
        return _rep(row) if row else None

    def reps(self, team: str) -> list[Rep]:
        return [_rep(r) for r in self.conn.execute("SELECT * FROM reps WHERE team = ? ORDER BY id", (team,))]

    def open_leads(self, rep_id: str) -> int:
        marks = ", ".join("?" for _ in OPEN_STATES)
        return self.conn.execute(f"SELECT COUNT(*) FROM leads WHERE rep_id = ? AND state IN ({marks})",
                                 (rep_id, *OPEN_STATES)).fetchone()[0]

    def contact_by_email(self, email: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM contacts WHERE email = ?", (email.lower(),)).fetchone()

    def account(self, account_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()

    def account_by_domain(self, domain: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM accounts WHERE domain = ?", (domain.lower(),)).fetchone()

    def accounts(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM accounts").fetchall()

    def is_competitor(self, domain: str) -> str | None:
        row = self.conn.execute("SELECT name FROM competitors WHERE domain = ?", (domain.lower(),)).fetchone()
        return row["name"] if row else None

    def open_lead_for(self, email: str, since: date, exclude: int) -> sqlite3.Row | None:
        marks = ", ".join("?" for _ in OPEN_STATES)
        return self.conn.execute(
            f"""SELECT id, rep_id FROM leads WHERE email = ? AND id != ? AND state IN ({marks})
                AND substr(received_at, 1, 10) >= ? ORDER BY id DESC LIMIT 1""",
            (email.lower(), exclude, *OPEN_STATES, since.isoformat())).fetchone()


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _db(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")
        except BaseException:
            if write and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def init(self) -> None:
        with self._db() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        cols = list(rows[0])
        with self._db(write=True) as conn:
            conn.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                             [[row[c] for c in cols] for row in rows])

    @contextmanager
    def reader(self) -> Iterator[Reader]:
        with self._db() as conn:
            yield Reader(conn)

    # ------------------------------------------------------------ leads

    def create_lead(self, event_id: str, name: str, email: str, company: str, country: str, source: str,
                    message: str, received_at: str | None = None) -> int | None:
        """Store a new enquiry. Returns None if this event was already received."""
        now = received_at or _now()
        try:
            with self._db(write=True) as conn:
                lead_id = conn.execute(
                    """INSERT INTO leads (event_id, name, email, company, country, source, message, state,
                                          received_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (event_id, name, email.strip().lower(), company, country, source, message, LeadState.RECEIVED,
                     now, now)).lastrowid
                self._log(conn, lead_id, None, LeadState.RECEIVED, "system", f"enquiry from {source}")
                return lead_id
        except sqlite3.IntegrityError:
            return None

    def get_lead(self, lead_id: int) -> Lead | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            return _lead(row) if row else None

    def lead_by_event(self, event_id: str) -> Lead | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM leads WHERE event_id = ?", (event_id,)).fetchone()
            return _lead(row) if row else None

    def leads(self, states: list[LeadState] | None = None) -> list[Lead]:
        with self._db() as conn:
            if states:
                marks = ", ".join("?" for _ in states)
                rows = conn.execute(f"SELECT * FROM leads WHERE state IN ({marks}) ORDER BY id", states)
            else:
                rows = conn.execute("SELECT * FROM leads ORDER BY id")
            return [_lead(r) for r in rows]

    def events(self, lead_id: int) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT at, from_state, to_state, actor, note FROM lead_events WHERE lead_id = ? ORDER BY id", (lead_id,))]

    def outbox(self, lead_id: int | None = None) -> list[dict]:
        with self._db() as conn:
            if lead_id is None:
                return [dict(r) for r in conn.execute("SELECT * FROM outbox ORDER BY id")]
            return [dict(r) for r in conn.execute("SELECT * FROM outbox WHERE lead_id = ?", (lead_id,))]

    def handoff(self, lead_id: int) -> dict | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM handoffs WHERE lead_id = ?", (lead_id,)).fetchone()
            return dict(row) if row else None

    def rep(self, rep_id: str) -> Rep | None:
        with self.reader() as r:
            return r.rep(rep_id)

    def _log(self, conn, lead_id: int, from_state: str | None, to_state: str, actor: str, note: str) -> None:
        conn.execute("INSERT INTO lead_events (lead_id, at, from_state, to_state, actor, note) VALUES (?, ?, ?, ?, ?, ?)",
                     (lead_id, _now(), from_state, to_state, actor, note))

    def _move(self, conn, lead_id: int, to_state: LeadState, actor: str, note: str,
              expect_from: LeadState | None = None, **fields: Any) -> None:
        row = conn.execute("SELECT state FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if row is None:
            raise KeyError(f"lead {lead_id} not found")
        current = LeadState(row["state"])
        if expect_from is not None and current != expect_from:
            raise InvalidTransition(f"lead {lead_id} is {current}, expected {expect_from}")
        if to_state not in TRANSITIONS[current]:
            raise InvalidTransition(f"lead {lead_id} cannot go from {current} to {to_state}")
        sets = "".join(f", {k} = ?" for k in fields)
        conn.execute(f"UPDATE leads SET state = ?, updated_at = ?{sets} WHERE id = ?",
                     (to_state, _now(), *fields.values(), lead_id))
        self._log(conn, lead_id, current, to_state, actor, note)

    def transition(self, lead_id: int, to_state: LeadState, actor: str, note: str,
                   expect_from: LeadState | None = None, **fields: Any) -> None:
        with self._db(write=True) as conn:
            self._move(conn, lead_id, to_state, actor, note, expect_from, **fields)

    def start(self, lead_id: int) -> bool:
        """received -> processing. False if the lead is not waiting (already started or finished)."""
        try:
            self.transition(lead_id, LeadState.PROCESSING, "system", "reading the enquiry", expect_from=LeadState.RECEIVED)
            return True
        except InvalidTransition:
            return False

    def decide_and_apply(self, lead_id: int, facts: LeadFacts | None, usage: Usage | None,
                         decide: Callable[[Reader, Lead], Decision], error: str | None = None) -> Decision:
        """Run the rules and record what they decided, in one transaction under the write lock."""
        with self._db(write=True) as conn:
            lead = _lead(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
            d = decide(Reader(conn), lead)
            account_id, contact_id = d.account_id, d.contact_id
            if d.match == "new_account" and facts is not None:
                account_id = self._new_account(conn, lead, facts, d)
            if d.match in ("new_account", "existing_account") and facts is not None:
                contact_id = self._new_contact(conn, lead, account_id, facts)
            d.account_id, d.contact_id = account_id, contact_id
            if d.reason and str(d.reason) in HANDOFF_QUEUE:
                conn.execute("INSERT INTO handoffs (lead_id, queue, note, created_at) VALUES (?, ?, ?, ?)",
                             (lead_id, HANDOFF_QUEUE[str(d.reason)], "; ".join(d.details), _now()))
            fields: dict[str, Any] = dict(facts=facts.model_dump_json() if facts else None,
                                          decision=d.model_dump_json(), rep_id=d.rep_id, account_id=account_id,
                                          contact_id=contact_id, error=error)
            if usage:
                fields.update(model=usage.model, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                              latency_ms=usage.latency_ms)
            note = str(d.reason) if d.reason else f"grade {d.grade}, assigned to {d.rep_id} ({d.routing})"
            self._move(conn, lead_id, d.outcome, "system", note, expect_from=LeadState.PROCESSING, **fields)
            return d

    def _new_account(self, conn, lead: Lead, facts: LeadFacts, d: Decision) -> str:
        n = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] + 1
        account_id = f"A{n:04d}"
        while conn.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone():
            n += 1
            account_id = f"A{n:04d}"
        domain = lead.email.split("@")[-1]
        from . import config  # local import keeps the store free of settings at import time
        conn.execute(
            """INSERT INTO accounts (id, name, domain, country, employees, status, owner_id, created_at)
               VALUES (?, ?, ?, ?, ?, 'prospect', ?, ?)""",
            (account_id, facts.company_name or lead.company or domain, None if domain in config.FREE_EMAIL_DOMAINS else domain,
             d.country or "", d.employees, d.rep_id, _now()))
        return account_id

    def _new_contact(self, conn, lead: Lead, account_id: str, facts: LeadFacts) -> str:
        n = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0] + 1
        contact_id = f"C{n:04d}"
        while conn.execute("SELECT 1 FROM contacts WHERE id = ?", (contact_id,)).fetchone():
            n += 1
            contact_id = f"C{n:04d}"
        conn.execute("INSERT INTO contacts (id, account_id, name, email, seniority, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                     (contact_id, account_id, lead.name, lead.email, facts.seniority, _now()))
        return contact_id

    def save_draft(self, lead_id: int, draft: str, usage: Usage | None, fallback: bool) -> None:
        with self._db(write=True) as conn:
            sets = "draft = ?, opener_fallback = ?, updated_at = ?"
            args: list[Any] = [draft, int(fallback), _now()]
            if usage:
                sets += ", input_tokens = input_tokens + ?, output_tokens = output_tokens + ?, latency_ms = latency_ms + ?"
                args += [usage.input_tokens, usage.output_tokens, usage.latency_ms]
            conn.execute(f"UPDATE leads SET {sets} WHERE id = ?", (*args, lead_id))

    # ------------------------------------------------------------ people acting on leads

    def authorize(self, lead_id: int, staff_id: str) -> Rep:
        """Only the assigned rep or a sales manager may approve, edit or decline a lead's first email."""
        with self._db() as conn:
            row = conn.execute("SELECT state, rep_id FROM leads WHERE id = ?", (lead_id,)).fetchone()
            if row is None:
                raise KeyError(lead_id)
            if row["state"] != LeadState.AWAITING_APPROVAL:
                raise InvalidTransition(f"lead {lead_id} is {row['state']}, not awaiting approval")
            staff = Reader(conn).rep(staff_id)
            if staff is None or (staff.id != row["rep_id"] and staff.role != "manager"):
                raise ActionRefused(f"{staff_id} is not the rep assigned to lead {lead_id} or a sales manager")
            return staff

    def send_first_email(self, lead_id: int, subject: str, body: str, approved_by: str) -> dict:
        """Record the email as sent and mark the lead contacted. The outbox allows one first email per lead."""
        with self._db(write=True) as conn:
            lead = _lead(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
            existing = conn.execute("SELECT * FROM outbox WHERE lead_id = ?", (lead_id,)).fetchone()
            if existing:
                return dict(existing)
            conn.execute("""INSERT INTO outbox (lead_id, to_email, from_rep, subject, body, approved_by, sent_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)""",
                         (lead_id, lead.email, lead.rep_id, subject, body, approved_by, _now()))
            self._move(conn, lead_id, LeadState.CONTACTED, approved_by, "first email approved and sent",
                       expect_from=LeadState.AWAITING_APPROVAL, draft=body)
            return dict(conn.execute("SELECT * FROM outbox WHERE lead_id = ?", (lead_id,)).fetchone())

    def decline(self, lead_id: int, staff_id: str, note: str) -> None:
        if not note.strip():
            raise ActionRefused("declining a lead needs a note")
        from .models import Reason
        with self._db(write=True) as conn:
            self._move(conn, lead_id, LeadState.CLOSED, staff_id, f"{Reason.REP_DECLINED}: {note}",
                       expect_from=LeadState.AWAITING_APPROVAL)

    # ------------------------------------------------------------ monitoring

    def metrics(self) -> dict:
        from . import config
        with self._db() as conn:
            by_state = {r["state"]: r["n"] for r in conn.execute("SELECT state, COUNT(*) AS n FROM leads GROUP BY state")}
            read = conn.execute("SELECT * FROM leads WHERE model IS NOT NULL").fetchall()
            reasons: dict[str, int] = {}
            grades: dict[str, int] = {}
            for r in read:
                d = json.loads(r["decision"]) if r["decision"] else {}
                if d.get("reason"):
                    reasons[d["reason"]] = reasons.get(d["reason"], 0) + 1
                if d.get("grade"):
                    grades[d["grade"]] = grades.get(d["grade"], 0) + 1
            latencies = sorted(r["latency_ms"] for r in read if r["latency_ms"] is not None)
            load = {r["id"]: Reader(conn).open_leads(r["id"]) for r in conn.execute("SELECT id FROM reps WHERE role = 'rep'")}
            waiting = conn.execute("SELECT received_at FROM leads WHERE state = ?", (LeadState.AWAITING_APPROVAL,)).fetchall()
            oldest = min((r["received_at"] for r in waiting), default=None)
            return {
                "leads": sum(by_state.values()),
                "by_state": by_state,
                "grades": dict(sorted(grades.items())),
                "reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
                "awaiting_approval": len(waiting),
                "oldest_waiting_since": oldest,
                "rep_open_leads": load,
                "fallback_openers": sum(r["opener_fallback"] for r in read),
                "latency_ms": {"avg": round(sum(latencies) / len(latencies)) if latencies else None,
                               "p95": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None},
                "tokens": {"input": sum(r["input_tokens"] for r in read), "output": sum(r["output_tokens"] for r in read)},
                "model_cost_usd": round(sum(config.model_cost_usd(r["model"], r["input_tokens"], r["output_tokens"])
                                            for r in read), 5),
                "emails_sent": conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],
            }

