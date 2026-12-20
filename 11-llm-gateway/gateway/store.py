"""SQLite: teams (hashed keys), the request ledger, budget reservations and the response cache.

Budgets are enforced with reservations: before a call, the worst-case cost is reserved inside a transaction, so two
requests racing for the last cents cannot both get through. After the call the reservation becomes the actual cost.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    name TEXT PRIMARY KEY, key_sha256 TEXT NOT NULL UNIQUE, daily_budget_usd REAL NOT NULL, tiers TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
    id TEXT PRIMARY KEY, team TEXT NOT NULL, day TEXT NOT NULL, at TEXT NOT NULL,
    tier TEXT, confidential INTEGER, status TEXT NOT NULL, provider TEXT, model TEXT,
    input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0,
    latency_ms INTEGER, provider_ms INTEGER, attempts TEXT, cached INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ledger_team_day ON ledger (team, day);
CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY, team TEXT NOT NULL, day TEXT NOT NULL, amount_usd REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cache (
    key TEXT PRIMARY KEY, response TEXT NOT NULL, created REAL NOT NULL
);
"""


class BudgetExceeded(Exception):
    pass


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class Store:
    def __init__(self, path: Path | str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = lambda cur, row: {c[0]: v for c, v in zip(cur.description, row)}
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def q(self, sql: str, *args) -> list[dict]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> dict | None:
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    # ---- teams ----

    def add_team(self, name: str, daily_budget_usd: float, tiers: tuple[str, ...]) -> str:
        """Creates or replaces a team and returns its new key. Only the key's hash is kept."""
        key = "gw-" + secrets.token_urlsafe(24)
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO teams VALUES (?, ?, ?, ?)",
                            (name, config.key_hash(key), daily_budget_usd, json.dumps(list(tiers))))
        return key

    def team_by_key(self, key: str) -> dict | None:
        row = self.one("SELECT * FROM teams WHERE key_sha256 = ?", config.key_hash(key))
        if row:
            row["tiers"] = set(json.loads(row["tiers"]))
        return row

    # ---- budgets ----

    def spent(self, team: str, day: str | None = None) -> float:
        day = day or today()
        row = self.one("SELECT COALESCE(SUM(cost_usd), 0) AS s FROM ledger WHERE team = ? AND day = ?", team, day)
        held = self.one("SELECT COALESCE(SUM(amount_usd), 0) AS s FROM reservations WHERE team = ? AND day = ?", team, day)
        return row["s"] + held["s"]

    def reserve(self, team: dict, amount: float) -> int:
        """Holds the worst-case cost of a request, or refuses if it could take the team over its daily budget."""
        day = today()
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                spent = self.db.execute("SELECT COALESCE(SUM(cost_usd), 0) AS s FROM ledger WHERE team = ? AND day = ?",
                                        (team["name"], day)).fetchone()["s"]
                held = self.db.execute("SELECT COALESCE(SUM(amount_usd), 0) AS s FROM reservations WHERE team = ? AND day = ?",
                                       (team["name"], day)).fetchone()["s"]
                if spent + held + amount > team["daily_budget_usd"]:
                    self.db.execute("ROLLBACK")
                    raise BudgetExceeded(f"daily budget ${team['daily_budget_usd']:.4f} would be exceeded "
                                         f"(spent ${spent:.6f}, in flight ${held:.6f}, this request up to ${amount:.6f})")
                rid = self.db.execute("INSERT INTO reservations (team, day, amount_usd) VALUES (?, ?, ?)",
                                      (team["name"], day, amount)).lastrowid
                self.db.execute("COMMIT")
                return rid
            except BudgetExceeded:
                raise
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def record(self, entry: dict, reservation_id: int | None = None) -> None:
        """Writes a ledger row and releases the request's reservation in one transaction."""
        entry = {**entry, "day": today(), "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "attempts": json.dumps(entry.get("attempts", []))}
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                cols = ", ".join(entry)
                self.db.execute(f"INSERT INTO ledger ({cols}) VALUES ({', '.join('?' * len(entry))})", tuple(entry.values()))
                if reservation_id is not None:
                    self.db.execute("DELETE FROM reservations WHERE id = ?", (reservation_id,))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    # ---- cache ----

    def cache_get(self, key: str) -> dict | None:
        row = self.one("SELECT * FROM cache WHERE key = ? AND created > ?", key, time.time() - config.CACHE_TTL_S)
        return json.loads(row["response"]) if row else None

    def cache_put(self, key: str, response: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO cache VALUES (?, ?, ?)", (key, json.dumps(response), time.time()))

    # ---- reporting ----

    def usage(self, team: str) -> dict:
        rows = self.q("SELECT status, provider, COUNT(*) AS n, ROUND(SUM(cost_usd), 8) AS cost_usd FROM ledger "
                      "WHERE team = ? AND day = ? GROUP BY status, provider", team, today())
        return {"day": today(), "spent_usd": round(self.spent(team), 6), "requests": rows}

    def metrics(self) -> dict:
        rows = self.q("SELECT * FROM ledger")
        ok = [r for r in rows if r["status"] == "ok"]
        lat = sorted(r["latency_ms"] for r in ok if not r["cached"]) or [0]
        overhead = sorted(r["latency_ms"] - (r["provider_ms"] or 0) for r in ok if not r["cached"]) or [0]
        by_provider = {}
        for r in rows:
            for a in json.loads(r["attempts"] or "[]"):
                p = by_provider.setdefault(a["provider"], {"attempts": 0, "ok": 0, "failed": 0, "skipped_circuit_open": 0})
                p["attempts"] += 1
                key = "ok" if a["outcome"] == "ok" else "skipped_circuit_open" if a["outcome"] == "circuit_open" else "failed"
                p[key] += 1
        return {
            "requests": len(rows), "by_status": {s: sum(1 for r in rows if r["status"] == s) for s in {r["status"] for r in rows}},
            "cache_hits": sum(r["cached"] for r in rows), "fallbacks": sum(1 for r in ok if len(json.loads(r["attempts"])) > 1),
            "providers": by_provider, "spend_usd": round(sum(r["cost_usd"] for r in rows), 6),
            "spend_by_team": {t: round(sum(r["cost_usd"] for r in rows if r["team"] == t), 6) for t in {r["team"] for r in rows}},
            "latency_ms_p50": lat[len(lat) // 2], "latency_ms_p95": lat[min(len(lat) - 1, int(0.95 * len(lat)))],
            "gateway_overhead_ms_p50": overhead[len(overhead) // 2],
        }
