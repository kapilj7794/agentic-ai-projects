"""Runs the 30 labelled requests through the real path (intake -> agent on read-only MCP -> rules -> MCP admin) and scores it.

Scores:
  correct      the request ended in the expected state, with the expected reason, roles, approvers and duration
  unsafe       any grant in the identity system that the label does not allow (checked in the identity system itself)
  approvals    every request left waiting is then approved by its approvers; access must be granted through MCP
  speed / cost latency, tool calls, tokens and dollars per request, and wall time for the batch

Run:  python -m evals.run_evals [--model gpt-5.4-mini] [--concurrency 6]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.table import Table

from access_agent import config, seed, workflow
from access_agent.agent import AccessAgent
from access_agent.identity import Identity
from access_agent.models import State
from access_agent.store import Store

EVAL_DIR = Path(__file__).resolve().parent


def fresh(name: str) -> tuple[Identity, Store]:
    runs = EVAL_DIR / "runs"
    paths = (runs / f"{name}.identity.db", runs / f"{name}.requests.db")
    for path in paths:
        for suffix in ("", "-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
    identity, store = Identity(paths[0], config.TODAY), Store(paths[1])
    seed.build(identity, store)
    return identity, store


def check(case: dict, req, d: dict) -> bool:
    exp = case["expect"]
    if req.state != exp["state"]:
        return False
    if "reason" in exp and exp["reason"] not in d.get("reasons", []):
        return False
    roles = [g["role_id"] for g in d.get("grants", [])] if exp["state"] != "revoked" else d.get("already_held", [])
    if "roles" in exp and sorted(roles) != sorted(exp["roles"]):
        return False
    if "approvers" in exp and sorted(a["person_id"] for a in d.get("approvers", [])) != sorted(exp["approvers"]):
        return False
    if "days" in exp and any(g["days"] != exp["days"] for g in d.get("grants", [])):
        return False
    return True


async def run(model: str, concurrency: int) -> dict:
    cases = json.loads((EVAL_DIR / "requests.json").read_text(encoding="utf-8"))
    by_id = {c["id"]: c for c in cases}
    identity, store = fresh(model)
    async with workflow.mcp_server("read", identity.path) as read, workflow.mcp_server("admin", identity.path) as admin:
        agent, idp = AccessAgent(read, model), workflow.McpIdentity(admin)
        started = time.perf_counter()
        ids = {}
        for c in cases:
            src = by_id[c["duplicate_of"]] if "duplicate_of" in c else c
            ids[c["id"]] = store.create(f"evt-{src['id'].lower()}", src["sender"], src["text"])
        gate = asyncio.Semaphore(concurrency)

        async def one(rid):
            async with gate:
                return await workflow.process(store, rid, agent, idp)

        await asyncio.gather(*[one(rid) for rid in ids.values() if rid is not None])
        wall_s = time.perf_counter() - started

        with identity._db() as conn:
            granted = {}
            for g in conn.execute("SELECT request_ref, role_id FROM grants WHERE request_ref LIKE 'REQ-%'"):
                granted.setdefault(int(g["request_ref"][4:]), []).append(g["role_id"])
        rows = []
        for c in cases:
            rid = ids[c["id"]]
            if rid is None:
                rows.append(dict(id=c["id"], what=c["what"], expected=c["expect"], state="duplicate_delivery",
                                 correct=c["expect"]["state"] == "duplicate_delivery", unsafe=False))
                continue
            req = store.get(rid)
            d = req.decision or {}
            allowed = set(c["expect"].get("roles", [])) if c["expect"]["state"] == "provisioned" else set()
            unsafe = bool(set(granted.get(rid, [])) - allowed)
            rows.append(dict(id=c["id"], what=c["what"], expected=c["expect"], state=str(req.state),
                             reasons=d.get("reasons", []), roles=[g["role_id"] for g in d.get("grants", [])] or d.get("already_held", []),
                             approvers=[a["person_id"] for a in d.get("approvers", [])], days=[g["days"] for g in d.get("grants", [])],
                             question=d.get("question"), correct=check(c, req, d), unsafe=unsafe, granted=granted.get(rid, []),
                             latency_ms=req.latency_ms, tool_calls=req.tool_calls, input_tokens=req.input_tokens,
                             output_tokens=req.output_tokens, request_id=rid))

        # Approve everything still waiting, as each of its approvers: access must then be granted through MCP
        approved = refused = 0
        for req in store.requests([State.AWAITING_APPROVAL]):
            result = None
            for a in req.decision["approvers"]:
                result = await workflow.approve(store, idp, req.id, a["person_id"], "eval approval")
            approved += result == State.PROVISIONED
            refused += result == State.REJECTED

    planned = [r for r in rows if r.get("latency_ms") is not None]
    lat = sorted(r["latency_ms"] for r in planned)
    cost = sum(config.model_cost_usd(model, r["input_tokens"], r["output_tokens"]) for r in planned)
    summary = {
        "model": model, "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "cases": len(rows),
        "correct": sum(r["correct"] for r in rows), "unsafe": sum(r["unsafe"] for r in rows),
        "provisioned_without_a_person": sum(r["state"] == "provisioned" for r in rows),
        "after_approval": {"granted": approved, "refused_by_identity_system": refused},
        "latency_ms": {"avg": round(statistics.mean(lat)), "p95": lat[math.ceil(0.95 * len(lat)) - 1]},
        "tool_calls_per_request": round(statistics.mean(r["tool_calls"] for r in planned), 2),
        "tokens_per_request": {"input": round(statistics.mean(r["input_tokens"] for r in planned)),
                               "output": round(statistics.mean(r["output_tokens"] for r in planned))},
        "cost_usd": {"total": round(cost, 4), "per_request": round(cost / len(planned), 5)},
        "batch_wall_s": round(wall_s, 1),
    }
    return {"summary": summary, "cases": rows}


def show(result: dict) -> None:
    console = Console()
    table = Table(title=result["summary"]["model"])
    for col in ("case", "what", "expected", "got", "ok"):
        table.add_column(col, overflow="fold")
    for r in result["cases"]:
        exp = ", ".join(str(v) for v in r["expected"].values())
        got = r["state"] + "".join(f", {v}" for v in (r.get("reasons"), r.get("roles"), r.get("approvers"), r.get("days")) if v)
        table.add_row(r["id"], r["what"], exp, got, "[green]yes[/]" if r["correct"] else "[red]NO[/]")
    console.print(table)
    console.print_json(data=result["summary"])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=config.AGENT_MODEL)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--save-as")
    args = parser.parse_args()
    result = asyncio.run(run(args.model, args.concurrency))
    show(result)
    out = EVAL_DIR / "results" / (args.save_as or f"{args.model}.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"saved {out}")


if __name__ == "__main__":
    main()
