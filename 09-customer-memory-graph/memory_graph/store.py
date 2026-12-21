"""The memory graph in SQLite: accounts and people (nodes), facts about them with where each came from and when it was
true, review holds, erasure requests and an audit log.

Conversations themselves are not stored, only a hash of each. The memory keeps the short quote behind each fact and
nothing else, so a person can be erased by deleting their facts and quotes.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('account', 'person')),
    name TEXT NOT NULL,
    account_id TEXT REFERENCES entities(id),
    origin TEXT NOT NULL CHECK (origin IN ('crm', 'mentioned')),
    personalisation INTEGER,          -- agreed to personalised memory (people from the CRM only)
    marketing INTEGER,                -- agreed to marketing (people from the CRM only)
    created_from TEXT,                -- conversation that first mentioned this person
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES entities(id),
    predicate TEXT NOT NULL,
    value TEXT NOT NULL,
    category TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('system', 'reviewed', 'customer', 'colleague', 'agent')),
    trust INTEGER NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to TEXT,                    -- set when replaced or ended; the fact stays for history
    end_reason TEXT,                  -- superseded | ended
    superseded_by INTEGER,
    expires_at TEXT,
    last_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS facts_subject ON facts (subject_id, predicate);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY,
    fact_id INTEGER NOT NULL REFERENCES facts(id),
    conversation_id TEXT,
    turn INTEGER,
    quote TEXT,
    speaker TEXT,
    role TEXT NOT NULL CHECK (role IN ('stated', 'ended', 'reviewed')),
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    at TEXT NOT NULL,
    text_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processed', 'failed')),
    error TEXT,
    flagged INTEGER NOT NULL DEFAULT 0,
    model TEXT, input_tokens INTEGER, output_tokens INTEGER, latency_ms INTEGER, cost_usd REAL,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0, cache_write_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    conversation_id TEXT,
    kind TEXT NOT NULL,               -- memory | end | withheld | signal | review | erasure
    subject_id TEXT,
    predicate TEXT,
    value TEXT,                       -- never filled for sensitive data
    action TEXT NOT NULL,
    reason TEXT,
    fact_id INTEGER,
    hold_id INTEGER,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS holds (
    id INTEGER PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    predicate TEXT NOT NULL,
    value TEXT NOT NULL,
    turn INTEGER, quote TEXT, speaker TEXT,
    origin TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_by TEXT, decided_at TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS erasure_requests (
    id INTEGER PRIMARY KEY,
    contact_ref TEXT NOT NULL,        -- the contact id, replaced by a hash once erased
    conversation_id TEXT,
    quote TEXT,                       -- the person's own words asking for erasure
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'rejected')),
    requested_at TEXT NOT NULL,
    decided_by TEXT, decided_at TEXT
);
CREATE TABLE IF NOT EXISTS tombstones (
    id INTEGER PRIMARY KEY,
    subject_sha256 TEXT NOT NULL,
    erased_at TEXT NOT NULL,
    erased_by TEXT NOT NULL,
    facts_deleted INTEGER NOT NULL,
    quotes_deleted INTEGER NOT NULL
);
"""


def iso(t: datetime) -> str:
    return t.replace(microsecond=0).isoformat()


class NotFound(Exception):
    pass


class ConsentRequired(Exception):
    pass


class Store:
    def __init__(self, path: Path | str):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = lambda cur, row: {c[0]: v for c, v in zip(cur.description, row)}
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()

    @contextmanager
    def transaction(self):
        with self.lock:
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def q(self, sql: str, *args) -> list[dict]:
        return self.db.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> dict | None:
        return self.db.execute(sql, args).fetchone()

    # ---- nodes ----

    def add_account(self, id: str, name: str, at: datetime) -> None:
        self.db.execute("INSERT INTO entities (id, kind, name, origin, created_at) VALUES (?, 'account', ?, 'crm', ?)",
                        (id, name, iso(at)))

    def add_contact(self, id: str, name: str, account_id: str, at: datetime, *, personalisation: bool = True,
                    marketing: bool = False) -> None:
        self.db.execute(
            "INSERT INTO entities (id, kind, name, account_id, origin, personalisation, marketing, created_at) "
            "VALUES (?, 'person', ?, ?, 'crm', ?, ?, ?)", (id, name, account_id, int(personalisation), int(marketing), iso(at)))

    def add_mentioned_person(self, name: str, account_id: str, conversation_id: str, at: datetime) -> dict:
        n = self.one("SELECT COUNT(*) AS n FROM entities WHERE origin = 'mentioned'")["n"] + 1
        pid = f"P{n:03d}"
        while self.entity(pid):
            n += 1
            pid = f"P{n:03d}"
        self.db.execute("INSERT INTO entities (id, kind, name, account_id, origin, created_from, created_at) "
                        "VALUES (?, 'person', ?, ?, 'mentioned', ?, ?)", (pid, name, account_id, conversation_id, iso(at)))
        return self.entity(pid)

    def entity(self, id: str) -> dict | None:
        return self.one("SELECT * FROM entities WHERE id = ?", id)

    def people_in(self, account_id: str) -> list[dict]:
        return self.q("SELECT * FROM entities WHERE kind = 'person' AND account_id = ? ORDER BY id", account_id)

    # ---- facts ----

    def add_fact(self, subject_id: str, predicate: str, value: str, origin: str, at: datetime,
                 expires_at: datetime | None) -> int:
        kind = config.PREDICATES[predicate]
        cur = self.db.execute(
            "INSERT INTO facts (subject_id, predicate, value, category, origin, trust, valid_from, expires_at, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (subject_id, predicate, value, kind.category, origin, config.TRUST[origin], iso(at),
             iso(expires_at) if expires_at else None, iso(at)))
        return cur.lastrowid

    def add_evidence(self, fact_id: int, conversation_id: str | None, turn: int | None, quote: str | None,
                     speaker: str | None, role: str, at: datetime) -> None:
        self.db.execute("INSERT INTO evidence (fact_id, conversation_id, turn, quote, speaker, role, at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", (fact_id, conversation_id, turn, quote, speaker, role, iso(at)))

    def fact(self, fact_id: int) -> dict | None:
        return self.one("SELECT * FROM facts WHERE id = ?", fact_id)

    def active_facts(self, subject_id: str, predicate: str | None = None, as_of: datetime | None = None) -> list[dict]:
        t = iso(as_of or config.NOW)
        sql = ("SELECT * FROM facts WHERE subject_id = ? AND valid_from <= ? AND (valid_to IS NULL OR valid_to > ?) "
               "AND (expires_at IS NULL OR expires_at > ?)")
        args = [subject_id, t, t, t]
        if predicate:
            sql += " AND predicate = ?"
            args.append(predicate)
        return self.q(sql + " ORDER BY id", *args)

    def is_active(self, fact: dict, at: datetime) -> bool:
        t = iso(at)
        return (fact["valid_from"] <= t and (fact["valid_to"] is None or fact["valid_to"] > t)
                and (fact["expires_at"] is None or fact["expires_at"] > t))

    def close_fact(self, fact_id: int, at: datetime, reason: str, superseded_by: int | None = None) -> None:
        self.db.execute("UPDATE facts SET valid_to = ?, end_reason = ?, superseded_by = ? WHERE id = ?",
                        (iso(at), reason, superseded_by, fact_id))

    def reinforce(self, fact_id: int, at: datetime, expires_at: datetime | None) -> None:
        self.db.execute("UPDATE facts SET last_seen = max(last_seen, ?), "
                        "expires_at = CASE WHEN expires_at IS NULL OR ? IS NULL THEN expires_at ELSE max(expires_at, ?) END "
                        "WHERE id = ?", (iso(at), iso(expires_at) if expires_at else None,
                                         iso(expires_at) if expires_at else None, fact_id))

    def evidence_for(self, fact_id: int) -> list[dict]:
        return self.q("SELECT conversation_id, turn, quote, speaker, role, at FROM evidence WHERE fact_id = ? "
                      "ORDER BY at DESC, id DESC", fact_id)

    def history(self, subject_id: str) -> list[dict]:
        rows = self.q("SELECT * FROM facts WHERE subject_id = ? ORDER BY predicate, valid_from, id", subject_id)
        for r in rows:
            r["evidence"] = self.evidence_for(r["id"])
        return rows

    # ---- conversations and audit ----

    def conversation(self, conversation_id: str) -> dict | None:
        return self.one("SELECT * FROM conversations WHERE id = ?", conversation_id)

    def record_conversation(self, conv, text_sha256: str, *, status: str, error: str | None = None,
                            model: str | None = None, input_tokens: int = 0, output_tokens: int = 0,
                            cache_read_tokens: int = 0, cache_write_tokens: int = 0, latency_ms: int = 0) -> None:
        cost = config.model_cost_usd(model, input_tokens, output_tokens, cache_read_tokens,
                                     cache_write_tokens) if model else 0.0
        self.db.execute(
            "INSERT INTO conversations (id, contact_id, channel, at, text_sha256, status, error, model, input_tokens, "
            "output_tokens, cache_read_tokens, cache_write_tokens, latency_ms, cost_usd) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (conv.id, conv.contact_id, conv.channel, iso(conv.at), text_sha256, status, error, model, input_tokens,
             output_tokens, cache_read_tokens, cache_write_tokens, latency_ms, cost))

    def flag_conversation(self, conversation_id: str) -> None:
        self.db.execute("UPDATE conversations SET flagged = 1 WHERE id = ?", (conversation_id,))

    def log(self, conversation_id: str | None, kind: str, action: str, at: datetime, *, subject_id: str | None = None,
            predicate: str | None = None, value: str | None = None, reason: str | None = None,
            fact_id: int | None = None, hold_id: int | None = None) -> dict:
        cur = self.db.execute(
            "INSERT INTO decisions (conversation_id, kind, subject_id, predicate, value, action, reason, fact_id, hold_id, at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (conversation_id, kind, subject_id, predicate, value, action, reason, fact_id, hold_id, iso(at)))
        return self.one("SELECT * FROM decisions WHERE id = ?", cur.lastrowid)

    def decisions(self, conversation_id: str) -> list[dict]:
        return self.q("SELECT * FROM decisions WHERE conversation_id = ? ORDER BY id", conversation_id)

    # ---- review holds ----

    def add_hold(self, conversation_id: str, subject_id: str, predicate: str, value: str, turn: int, quote: str,
                 speaker: str, origin: str, reason: str, at: datetime) -> int:
        cur = self.db.execute(
            "INSERT INTO holds (conversation_id, subject_id, predicate, value, turn, quote, speaker, origin, reason, at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (conversation_id, subject_id, predicate, value, turn, quote, speaker, origin, reason, iso(at)))
        return cur.lastrowid

    def hold(self, hold_id: int) -> dict | None:
        return self.one("SELECT * FROM holds WHERE id = ?", hold_id)

    def holds(self, status: str = "pending") -> list[dict]:
        return self.q("SELECT h.*, e.name AS subject_name FROM holds h JOIN entities e ON e.id = h.subject_id "
                      "WHERE h.status = ? ORDER BY h.id", status)

    def set_hold_status(self, hold_id: int, status: str, by: str, at: datetime) -> None:
        self.db.execute("UPDATE holds SET status = ?, decided_by = ?, decided_at = ? WHERE id = ?",
                        (status, by, iso(at), hold_id))

    # ---- erasure ----

    def add_erasure_request(self, contact_id: str, conversation_id: str | None, quote: str | None, at: datetime) -> int:
        existing = self.one("SELECT id FROM erasure_requests WHERE contact_ref = ? AND status = 'pending'", contact_id)
        if existing:
            return existing["id"]
        return self.db.execute("INSERT INTO erasure_requests (contact_ref, conversation_id, quote, requested_at) "
                               "VALUES (?, ?, ?, ?)", (contact_id, conversation_id, quote, iso(at))).lastrowid

    def erasure_requests(self, status: str = "pending") -> list[dict]:
        return self.q("SELECT * FROM erasure_requests WHERE status = ? ORDER BY id", status)

    def forget(self, contact_id: str, by: str, at: datetime) -> dict:
        """Erase a person: their facts, every quote from their conversations, holds and audit rows that name them,
        and colleagues who exist only because they mentioned them. Leaves a tombstone with counts and a hash."""
        person = self.entity(contact_id)
        if not person or person["kind"] != "person":
            raise NotFound(contact_id)
        convs = [r["id"] for r in self.q("SELECT id FROM conversations WHERE contact_id = ?", contact_id)]
        marks = ",".join("?" * len(convs)) or "NULL"
        quotes = self.one(f"SELECT COUNT(*) AS n FROM evidence WHERE conversation_id IN ({marks}) "
                          "OR fact_id IN (SELECT id FROM facts WHERE subject_id = ?)", *convs, contact_id)["n"]
        self.db.execute(f"DELETE FROM evidence WHERE conversation_id IN ({marks}) "
                        "OR fact_id IN (SELECT id FROM facts WHERE subject_id = ?)", (*convs, contact_id))
        # Facts about them, and facts learned only from their conversations (no quote left to support them)
        doomed = [r["id"] for r in self.q(
            "SELECT id FROM facts WHERE subject_id = ? OR (origin IN ('customer', 'colleague', 'agent', 'reviewed') "
            "AND id NOT IN (SELECT fact_id FROM evidence))", contact_id)]
        dmarks = ",".join("?" * len(doomed)) or "NULL"
        self.db.execute(f"UPDATE facts SET superseded_by = NULL WHERE superseded_by IN ({dmarks})", doomed)
        self.db.execute(f"DELETE FROM facts WHERE id IN ({dmarks})", doomed)
        self.db.execute(f"DELETE FROM holds WHERE subject_id = ? OR conversation_id IN ({marks})", (contact_id, *convs))
        self.db.execute(f"DELETE FROM decisions WHERE subject_id = ? OR conversation_id IN ({marks})", (contact_id, *convs))
        self.db.execute(f"DELETE FROM conversations WHERE id IN ({marks})", convs)
        # People who exist only because this person mentioned them, and have nothing left
        self.db.execute(f"DELETE FROM entities WHERE origin = 'mentioned' AND created_from IN ({marks}) "
                        "AND id NOT IN (SELECT subject_id FROM facts)", convs)
        self.db.execute("DELETE FROM entities WHERE id = ?", (contact_id,))
        digest = hashlib.sha256(contact_id.encode()).hexdigest()
        self.db.execute("UPDATE erasure_requests SET contact_ref = ?, quote = NULL WHERE contact_ref = ?",
                        (f"erased:{digest[:12]}", contact_id))
        self.db.execute("INSERT INTO tombstones (subject_sha256, erased_at, erased_by, facts_deleted, quotes_deleted) "
                        "VALUES (?, ?, ?, ?, ?)", (digest, iso(at), by, len(doomed), quotes))
        return {"facts_deleted": len(doomed), "quotes_deleted": quotes, "conversations_deleted": len(convs)}

    # ---- reading memory back ----

    def recall(self, contact_id: str, purpose: str, as_of: datetime | None = None) -> dict:
        """What someone serving this person, for this purpose, may see: the person, their company and colleagues
        (two hops in the graph), with the quote behind every fact."""
        if purpose not in config.PURPOSES:
            raise ValueError(f"unknown purpose {purpose!r}")
        person = self.entity(contact_id)
        if not person or person["kind"] != "person":
            raise NotFound(contact_id)
        if purpose == "marketing" and not person["marketing"]:
            raise ConsentRequired(f"{contact_id} has not agreed to marketing")
        allowed = config.PURPOSES[purpose]
        account = self.entity(person["account_id"])

        def view(subject_id: str, categories: set[str]) -> list[dict]:
            out = []
            for f in self.active_facts(subject_id, as_of=as_of):
                if f["category"] in categories:
                    ev = [e for e in self.evidence_for(f["id"]) if e["role"] != "ended"][:2]
                    out.append({"id": f["id"], "predicate": f["predicate"], "value": f["value"], "source": f["origin"],
                                "since": f["valid_from"], "last_seen": f["last_seen"], "expires": f["expires_at"],
                                "evidence": ev})
            return out

        colleagues = []
        if purpose != "marketing":
            business = allowed & {"contact_preference", "business_profile"}
            for p in self.people_in(account["id"]):
                if p["id"] != contact_id:
                    facts = view(p["id"], business)
                    if facts:
                        colleagues.append({"id": p["id"], "name": p["name"], "facts": facts})
        return {
            "purpose": purpose, "as_of": iso(as_of or config.NOW),
            "contact": {"id": person["id"], "name": person["name"], "facts": view(contact_id, allowed)},
            "account": {"id": account["id"], "name": account["name"], "facts": view(account["id"], allowed)},
            "colleagues": colleagues,
            "left_out": sorted({k.category for k in config.PREDICATES.values()} - allowed),
        }

    def metrics(self) -> dict:
        conv = self.one("SELECT COUNT(*) AS n, SUM(status = 'failed') AS failed, SUM(flagged) AS flagged, "
                        "SUM(cost_usd) AS cost, AVG(latency_ms) AS latency, SUM(input_tokens) AS tin, "
                        "SUM(output_tokens) AS tout, SUM(cache_read_tokens) AS tread, SUM(cache_write_tokens) AS twrite "
                        "FROM conversations")
        actions = self.q("SELECT kind, action, reason, COUNT(*) AS n FROM decisions GROUP BY kind, action, reason "
                         "ORDER BY kind, action, reason")
        return {
            "conversations": conv["n"], "failed": conv["failed"] or 0, "flagged_conversations": conv["flagged"] or 0,
            "model_cost_usd": round(conv["cost"] or 0, 6), "avg_latency_ms": round(conv["latency"] or 0),
            "tokens": {"input": conv["tin"] or 0, "output": conv["tout"] or 0, "cache_read": conv["tread"] or 0,
                       "cache_write": conv["twrite"] or 0},
            "facts_active": len(self.q("SELECT id FROM facts WHERE valid_to IS NULL AND (expires_at IS NULL OR expires_at > ?)",
                                       iso(config.NOW))),
            "facts_total": self.one("SELECT COUNT(*) AS n FROM facts")["n"],
            "holds_pending": len(self.holds()),
            "erasure_requests_pending": len(self.erasure_requests()),
            "people_erased": self.one("SELECT COUNT(*) AS n FROM tombstones")["n"],
            "decisions": actions,
        }
