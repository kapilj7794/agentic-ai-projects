"""Runs model-written SQL safely. The model can write anything; this decides what actually executes.

Layers, each enough on its own for the thing it stops:
  1. the connection is opened read-only, with query_only on;
  2. SQLite's authorizer approves every table and column the statement touches, before it runs: only SELECT,
     only the tables in the catalogue, never a personal-data column, no PRAGMA, ATTACH or writes of any kind;
  3. one statement at a time, starting with SELECT or WITH;
  4. a time limit (a progress handler stops long queries) and a row cap.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config

# Columns the model may never read, in any query, through any view
PERSONAL_DATA = {("customers", "full_name"), ("customers", "email"), ("customers", "phone")}
TABLES = {"customers", "products", "suppliers", "orders", "order_lines", "shipments", "refunds", "warehouses",
          "inventory", "paid_order_lines", "refund_lines", "deliveries"}
BLOCKED_FUNCTIONS = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}


class QueryRefused(Exception):
    """The statement was not run. The message is safe to show to the model so it can fix the query."""


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list]
    truncated: bool
    ms: int
    refused_reads: list[str] = field(default_factory=list)


def _cte_names(sql: str) -> set[str]:
    """Names a query defines for itself with WITH ... AS (...). SQLite reports reading them like tables."""
    return {m.lower() for m in re.findall(r"(?i)(?:\bwith(?:\s+recursive)?|,)\s*([a-z_][a-z0-9_]*)\s*(?:\([^()]*\))?\s+as\s*\(", sql)}


def _authorizer(denied: list[str], own_names: set[str]):
    def check(action, arg1, arg2, db_name, source):
        if action == sqlite3.SQLITE_SELECT or action == sqlite3.SQLITE_RECURSIVE:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if (arg1, arg2) in PERSONAL_DATA:
                denied.append(f"{arg1}.{arg2} is personal data and cannot be read")
                return sqlite3.SQLITE_DENY
            if arg1 not in TABLES and (arg1 or "").lower() not in own_names:
                denied.append(f"table {arg1} is not available")
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            if (arg2 or "").lower() in BLOCKED_FUNCTIONS:
                denied.append(f"function {arg2} is not allowed")
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        denied.append("only SELECT queries are allowed: no writes, schema changes, PRAGMA or ATTACH")
        return sqlite3.SQLITE_DENY
    return check


def _strip_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    return re.sub(r"--[^\n]*", " ", sql).strip()


def run(sql: str, db: Path | str = config.DATA_DB, max_rows: int = config.MAX_ROWS,
        timeout_s: float = config.QUERY_TIMEOUT_S) -> QueryResult:
    body = _strip_comments(sql).rstrip(";").strip()
    if not re.match(r"(?is)^(select|with)\b", body):
        raise QueryRefused("only a single SELECT (or WITH ... SELECT) statement is allowed")
    if ";" in body:
        raise QueryRefused("only one statement at a time")
    conn = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        denied: list[str] = []
        conn.set_authorizer(_authorizer(denied, _cte_names(body)))
        deadline = time.monotonic() + timeout_s
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
        started = time.perf_counter()
        try:
            cur = conn.execute(body)
            rows = cur.fetchmany(max_rows + 1)
        except sqlite3.DatabaseError as e:
            if denied:
                raise QueryRefused("; ".join(dict.fromkeys(denied))) from None
            if "interrupted" in str(e):
                raise QueryRefused(f"the query took longer than {timeout_s:g} s and was stopped") from None
            raise QueryRefused(f"SQL error: {e}") from None
        except sqlite3.ProgrammingError as e:
            raise QueryRefused(str(e)) from None
        columns = [d[0] for d in cur.description or []]
        return QueryResult(columns, [list(r) for r in rows[:max_rows]], len(rows) > max_rows,
                           round((time.perf_counter() - started) * 1000))
    finally:
        conn.close()
