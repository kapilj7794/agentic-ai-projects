"""SQLite storage: incidents, their alerts, proposed actions, pages and a timeline of everything that happened."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('open', 'triaging', 'triaged', 'needs_human', 'resolved')),
    opened_at TEXT NOT NULL,
    severity TEXT, severity_reasons TEXT,
    root_cause_service TEXT, category TEXT, verified INTEGER, verification TEXT,
    summary TEXT, report TEXT, team TEXT,
    model TEXT, turns INTEGER, tool_calls INTEGER, input_tokens INTEGER, output_tokens INTEGER, latency_ms INTEGER,
    cost_usd REAL, resolved_at TEXT, resolution TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    fingerprint TEXT NOT NULL, service TEXT NOT NULL, alertname TEXT NOT NULL, summary TEXT,
    starts_at TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 1, last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY,
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    action TEXT NOT NULL, target TEXT NOT NULL, change_id TEXT, replicas INTEGER, reason TEXT,
    service TEXT, risk TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('auto', 'needs_on_call', 'needs_incident_commander', 'rejected')),
    decision_reason TEXT,
    status TEXT NOT NULL CHECK (status IN ('executed', 'awaiting_approval', 'rejected', 'declined')),
    approved_by TEXT, executed_at TEXT, result TEXT
);
CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY,
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    person TEXT NOT NULL, level INTEGER NOT NULL, paged_at TEXT NOT NULL, acked_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    at TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL
);
"""


def iso(t: datetime) -> str:
    return t.replace(microsecond=0, tzinfo=None).isoformat()


class Store:
    def __init__(self, path: Path | str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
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

    def insert(self, table: str, **row) -> int:
        cols = ", ".join(row)
        return self.db.execute(f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' * len(row))})",
                               tuple(row.values())).lastrowid

    def update(self, table: str, row_id: int, **fields) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*fields.values(), row_id))

    def event(self, incident_id: int, at: datetime, kind: str, detail) -> None:
        self.insert("events", incident_id=incident_id, at=iso(at), kind=kind,
                    detail=detail if isinstance(detail, str) else json.dumps(detail, default=str))

    def incident(self, incident_id: int) -> dict | None:
        return self.one("SELECT * FROM incidents WHERE id = ?", incident_id)

    def open_incidents(self) -> list[dict]:
        return self.q("SELECT * FROM incidents WHERE status != 'resolved' ORDER BY id")

    def alerts(self, incident_id: int) -> list[dict]:
        return self.q("SELECT * FROM alerts WHERE incident_id = ? ORDER BY starts_at, id", incident_id)

    def actions(self, incident_id: int | None = None, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM actions WHERE 1=1", []
        if incident_id is not None:
            sql += " AND incident_id = ?"
            args.append(incident_id)
        if status:
            sql += " AND status = ?"
            args.append(status)
        return self.q(sql + " ORDER BY id", *args)

    def pages(self, incident_id: int) -> list[dict]:
        return self.q("SELECT * FROM pages WHERE incident_id = ? ORDER BY level, id", incident_id)

    def timeline(self, incident_id: int) -> list[dict]:
        return self.q("SELECT at, kind, detail FROM events WHERE incident_id = ? ORDER BY at, id", incident_id)

    def metrics(self) -> dict:
        inc = self.one("SELECT COUNT(*) AS n, SUM(status = 'resolved') AS resolved, SUM(verified) AS verified, "
                       "SUM(cost_usd) AS cost, AVG(latency_ms) AS latency, AVG(tool_calls) AS calls FROM incidents")
        return {
            "incidents": inc["n"], "resolved": inc["resolved"] or 0, "verified_root_causes": inc["verified"] or 0,
            "by_severity": {r["severity"] or "untriaged": r["n"] for r in
                            self.q("SELECT severity, COUNT(*) AS n FROM incidents GROUP BY severity")},
            "actions": {f"{r['decision']}/{r['status']}": r["n"] for r in
                        self.q("SELECT decision, status, COUNT(*) AS n FROM actions GROUP BY decision, status")},
            "open_pages_unacknowledged": self.one("SELECT COUNT(*) AS n FROM pages p JOIN incidents i ON i.id = p.incident_id "
                                                  "WHERE p.acked_at IS NULL AND i.status != 'resolved'")["n"],
            "model_cost_usd": round(inc["cost"] or 0, 5), "avg_triage_ms": round(inc["latency"] or 0),
            "avg_tool_calls": round(inc["calls"] or 0, 1),
        }
