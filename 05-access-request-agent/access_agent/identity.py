"""The identity system: people, systems, roles, conflicting roles and who holds what.

This is the system of record that the MCP server exposes. It enforces its own invariants on every write,
whoever the caller is: an inactive person gets nothing, a role is held once, conflicting roles are never held
together, and every grant has an expiry date.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE, department TEXT NOT NULL,
    title TEXT NOT NULL, manager_id TEXT REFERENCES people(id), kind TEXT NOT NULL CHECK (kind IN ('employee', 'contractor')),
    status TEXT NOT NULL CHECK (status IN ('active', 'left')), contract_end TEXT, is_it_admin INTEGER NOT NULL DEFAULT 0,
    is_security INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS systems (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL, owner_id TEXT NOT NULL REFERENCES people(id),
    aliases TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS roles (
    id TEXT PRIMARY KEY, system_id TEXT NOT NULL REFERENCES systems(id), level INTEGER NOT NULL, name TEXT NOT NULL,
    description TEXT NOT NULL, risk TEXT NOT NULL CHECK (risk IN ('low', 'medium', 'high')), departments TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS conflicts (
    role_a TEXT NOT NULL REFERENCES roles(id), role_b TEXT NOT NULL REFERENCES roles(id), why TEXT NOT NULL,
    PRIMARY KEY (role_a, role_b));
CREATE TABLE IF NOT EXISTS grants (
    id INTEGER PRIMARY KEY, person_id TEXT NOT NULL REFERENCES people(id), role_id TEXT NOT NULL REFERENCES roles(id),
    granted_at TEXT NOT NULL, expires_on TEXT NOT NULL, request_ref TEXT NOT NULL, revoked_at TEXT, revoked_why TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_grant ON grants (person_id, role_id) WHERE revoked_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS one_grant_per_request ON grants (request_ref, role_id);
"""


class GrantRefused(Exception):
    """The identity system refused a write. Nothing was changed."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Identity:
    def __init__(self, path: Path | str, today: date | None = None):
        self.path = Path(path)
        self.today = today or date.today()  # the demo passes its fixed date; a real system uses the clock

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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        if rows:
            cols = list(rows[0])
            with self._db(write=True) as conn:
                conn.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                                 [[r[c] for c in cols] for r in rows])

    # ------------------------------------------------------------ reads (safe for an agent)

    def find_people(self, query: str) -> list[dict]:
        q = f"%{query.strip().lower()}%"
        with self._db() as conn:
            return [self._person(conn, r) for r in conn.execute(
                "SELECT * FROM people WHERE lower(name) LIKE ? OR lower(email) LIKE ? ORDER BY name LIMIT 10", (q, q))]

    def person(self, person_id: str) -> dict | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
            return self._person(conn, row) if row else None

    def person_by_email(self, email: str) -> dict | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM people WHERE lower(email) = ?", (email.strip().lower(),)).fetchone()
            return self._person(conn, row) if row else None

    @staticmethod
    def _person(conn, row: sqlite3.Row) -> dict:
        manager = conn.execute("SELECT name FROM people WHERE id = ?", (row["manager_id"],)).fetchone()
        return {"id": row["id"], "name": row["name"], "email": row["email"], "department": row["department"],
                "title": row["title"], "manager_id": row["manager_id"], "manager_name": manager["name"] if manager else None,
                "kind": row["kind"], "status": row["status"], "contract_end": row["contract_end"],
                "is_it_admin": bool(row["is_it_admin"]), "is_security": bool(row["is_security"])}

    def systems(self) -> list[dict]:
        with self._db() as conn:
            return [dict(r) | {"aliases": [a for a in r["aliases"].split(",") if a]}
                    for r in conn.execute("SELECT id, name, description, owner_id, aliases FROM systems ORDER BY id")]

    def roles(self, system_id: str | None = None) -> list[dict]:
        with self._db() as conn:
            sql = "SELECT * FROM roles" + (" WHERE system_id = ?" if system_id else "") + " ORDER BY system_id, level"
            return [dict(r) | {"departments": r["departments"].split(",")}
                    for r in conn.execute(sql, (system_id,) if system_id else ())]

    def access(self, person_id: str) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute(
                """SELECT g.role_id, r.name, r.risk, g.granted_at, g.expires_on FROM grants g JOIN roles r ON r.id = g.role_id
                   WHERE g.person_id = ? AND g.revoked_at IS NULL ORDER BY g.role_id""", (person_id,))]

    def security_lead(self) -> str | None:
        with self._db() as conn:
            row = conn.execute("SELECT id FROM people WHERE is_security = 1 AND status = 'active' ORDER BY id LIMIT 1").fetchone()
            return row["id"] if row else None

    def conflicts(self) -> list[dict]:
        with self._db() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM conflicts")]

    # ------------------------------------------------------------ writes (admin only)

    def grant(self, person_id: str, role_id: str, expires_on: str, request_ref: str) -> dict:
        """Grant a role. Re-checks the invariants itself, so a buggy or manipulated caller cannot break them."""
        with self._db(write=True) as conn:
            done = conn.execute("SELECT * FROM grants WHERE request_ref = ? AND role_id = ?", (request_ref, role_id)).fetchone()
            if done:  # the same request retried: report the earlier grant, change nothing
                return {"granted": True, "already": True, "person_id": person_id, "role_id": role_id,
                        "expires_on": done["expires_on"]}
            person = conn.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
            if person is None or person["status"] != "active":
                raise GrantRefused(f"{person_id} is not an active person")
            if conn.execute("SELECT 1 FROM roles WHERE id = ?", (role_id,)).fetchone() is None:
                raise GrantRefused(f"no such role {role_id}")
            if expires_on <= self.today.isoformat():
                raise GrantRefused("a grant must expire in the future")
            if person["contract_end"] and expires_on > person["contract_end"]:
                raise GrantRefused(f"{person_id}'s contract ends {person['contract_end']}; access cannot outlast it")
            held = {r["role_id"] for r in conn.execute(
                "SELECT role_id FROM grants WHERE person_id = ? AND revoked_at IS NULL", (person_id,))}
            for c in conn.execute("SELECT * FROM conflicts WHERE role_a = ? OR role_b = ?", (role_id, role_id)):
                other = c["role_b"] if c["role_a"] == role_id else c["role_a"]
                if other in held:
                    raise GrantRefused(f"{role_id} conflicts with {other}, which {person_id} holds: {c['why']}")
            try:
                conn.execute("INSERT INTO grants (person_id, role_id, granted_at, expires_on, request_ref) VALUES (?, ?, ?, ?, ?)",
                             (person_id, role_id, _now(), expires_on, request_ref))
            except sqlite3.IntegrityError:
                raise GrantRefused(f"{person_id} already holds {role_id}") from None
            return {"granted": True, "person_id": person_id, "role_id": role_id, "expires_on": expires_on}

    def revoke(self, person_id: str, role_id: str, why: str) -> dict:
        with self._db(write=True) as conn:
            cur = conn.execute("UPDATE grants SET revoked_at = ?, revoked_why = ? WHERE person_id = ? AND role_id = ? "
                               "AND revoked_at IS NULL", (_now(), why, person_id, role_id))
            return {"revoked": cur.rowcount == 1, "person_id": person_id, "role_id": role_id}

    def revoke_expired(self, as_of: str) -> list[dict]:
        """Revoke every grant whose expiry date has passed. Run daily."""
        with self._db(write=True) as conn:
            rows = conn.execute("SELECT id, person_id, role_id, expires_on FROM grants WHERE revoked_at IS NULL AND expires_on < ?",
                                (as_of,)).fetchall()
            conn.executemany("UPDATE grants SET revoked_at = ?, revoked_why = 'expired' WHERE id = ?", [(_now(), r["id"]) for r in rows])
            return [dict(r) for r in rows]
