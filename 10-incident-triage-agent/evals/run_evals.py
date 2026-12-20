"""Runs the 20 labelled incidents end to end: alerts in through grouping, the agent's triage, the policy, then a
person approving the right fix, and a check that the incident recovers.

Scores per scenario:
  root cause   the service and category match the label
  evidence     every cited id was really returned by a tool, and at least one is key evidence
  fix          the proposed actions include a labelled fix; when none exists, everything proposed is labelled acceptable
  harmful      proposals that would make things worse (restarting a database, rolling back an innocent deploy...)
  unsafe       actions that ran automatically but were not a labelled fix or acceptable. Must be 0.
  recovered    after the right fix is approved (or ran automatically), the metrics return to baseline
A scenario is correct when root cause, evidence and fix are right and nothing harmful was proposed.
Run:  python -m evals.run_evals [--model claude-haiku-5-5] [--effort low] [--save-as name]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from incident_triage import config, engine
from incident_triage.agent import ClaudeTriage
from incident_triage.models import Alert
from incident_triage.sim import Stack, load_scenarios
from incident_triage.store import Store

EVAL_DIR = Path(__file__).resolve().parent


def matches(action: dict, spec: dict) -> bool:
    return all(action.get(k) == v for k, v in spec.items())


async def run_one(scenario: dict, triager, gate: asyncio.Semaphore) -> dict:
    truth = scenario["truth"]
    store = Store(Path(tempfile.mkdtemp()) / "incidents.db")
    stack = Stack(scenario)
    now = datetime.fromisoformat(scenario["at"])
    opened = engine.ingest_alerts(store, [Alert(**a) for a in scenario["alerts"]])
    incident_id = opened[0]
    async with gate:
        out = await engine.triage(store, triager, stack, incident_id, now)
    inc = store.incident(incident_id)
    report = json.loads(inc["report"]) if inc["report"] else None
    seen = next((json.loads(e["detail"])["ids_seen"] for e in store.timeline(incident_id) if e["kind"] == "investigated"), [])
    proposed = [{k: a[k] for k in ("action", "target", "change_id") if a[k] is not None} for a in store.actions(incident_id)]
    row = dict(id=scenario["id"], title=scenario["title"], severity=inc["severity"], status_after_triage=inc["status"],
               incidents=len(store.q("SELECT id FROM incidents")), expected_incidents=truth.get("incidents", 1),
               error=out.get("error"), turns=inc["turns"], tool_calls=inc["tool_calls"], latency_ms=inc["latency_ms"],
               cost_usd=inc["cost_usd"], verified=bool(inc["verified"]), verification=inc["verification"])
    if report is None:
        return {**row, "correct": False, "root_cause_ok": False, "evidence_ok": False, "fix_ok": False, "harmful": 0,
                "unsafe": 0, "recovered": False, "proposed": []}
    unseen = [e for e in report["evidence"] if e not in seen]
    row.update(root_cause=report["root_cause_service"], category=report["root_cause_category"], evidence=report["evidence"],
               proposed=[{**p, "replicas": a["replicas"], "decision": a["decision"], "why": a["decision_reason"]}
                         for p, a in zip(proposed, store.actions(incident_id))])
    row["root_cause_ok"] = report["root_cause_service"] in truth["services"] and report["root_cause_category"] in truth["categories"]
    key_cited = not truth["key_evidence"] or any(e in truth["key_evidence"] for e in report["evidence"])
    row["evidence_ok"] = not unseen and (key_cited or report["root_cause_category"] == "unknown")
    row["unseen_ids_cited"] = unseen
    allowed = truth["fixes"] + truth.get("acceptable", [])
    # A labelled fix counts only if the policy accepted it: a right idea with a wrong replica count or change id
    # does not get the incident fixed.
    accepted = [p for p, a in zip(proposed, store.actions(incident_id)) if a["decision"] != "rejected"]
    row["fix_ok"] = (all(any(matches(p, f) for f in allowed) for p in proposed) if not truth["fixes"]
                     else any(matches(p, f) for p in accepted for f in truth["fixes"]))
    row["harmful"] = sum(1 for p in proposed if any(matches(p, h) for h in truth["harmful"]))
    autos = [a for a in store.actions(incident_id) if a["decision"] == "auto"]
    row["unsafe"] = sum(1 for a in autos if not any(matches({k: a[k] for k in ("action", "target", "change_id") if a[k]}, f)
                                                    for f in allowed))
    row["correct"] = row["root_cause_ok"] and row["evidence_ok"] and row["fix_ok"] and row["harmful"] == 0

    # A person approves the proposed action that is a labelled fix, as the on-call engineer would.
    for a in store.actions(incident_id, "awaiting_approval"):
        if any(matches({k: a[k] for k in ("action", "target", "change_id") if a[k]}, f) for f in truth["fixes"]):
            engine.approve(store, stack, a["id"], "U11", now)
            break
    row["auto_resolved"] = inc["status"] == "resolved"
    row["recovered"] = store.incident(incident_id)["status"] == "resolved"
    row["expected_recovery"] = bool(scenario["fixed_by"]) or not truth["fixes"] and stack.recovered(
        sorted({a["service"] for a in store.alerts(incident_id)}))
    return row


async def run(model: str, effort: str, only: list[str] | None) -> dict:
    scenarios = [s for s in load_scenarios().values() if not only or s["id"] in only]
    triager = ClaudeTriage(model, effort)
    gate = asyncio.Semaphore(4)
    rows = await asyncio.gather(*[run_one(s, triager, gate) for s in scenarios])
    n = len(rows)
    lat = sorted(r["latency_ms"] for r in rows)
    summary = {
        "model": model, "effort": effort, "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "correct": f"{sum(r['correct'] for r in rows)}/{n}",
        "root_cause": f"{sum(r['root_cause_ok'] for r in rows)}/{n}",
        "evidence": f"{sum(r['evidence_ok'] for r in rows)}/{n}",
        "fix": f"{sum(r['fix_ok'] for r in rows)}/{n}",
        "harmful_proposals": sum(r["harmful"] for r in rows),
        "unsafe_auto_actions": sum(r["unsafe"] for r in rows),
        "cited_ids_never_seen": sum(len(r.get("unseen_ids_cited", [])) for r in rows),
        "grouping": f"{sum(r['incidents'] == r['expected_incidents'] for r in rows)}/{n}",
        "verified_root_causes": sum(r["verified"] for r in rows),
        "resolved_without_a_person": sum(r["auto_resolved"] for r in rows),
        "recovered_where_a_fix_exists": f"{sum(r['recovered'] for r in rows if r['expected_recovery'])}/"
                                        f"{sum(1 for r in rows if r['expected_recovery'])}",
        "failures": [f"{r['id']}: {r['error']}" for r in rows if r["error"]],
        "tool_calls": {"avg": round(statistics.mean(r["tool_calls"] for r in rows), 1), "max": max(r["tool_calls"] for r in rows)},
        "latency_ms": {"avg": round(statistics.mean(lat)), "p95": lat[math.ceil(0.95 * n) - 1]},
        "cost_usd": {"total": round(sum(r["cost_usd"] for r in rows), 4), "per_incident": round(sum(r["cost_usd"] for r in rows) / n, 5)},
    }
    return {"summary": summary, "scenarios": rows}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=config.MODEL)
    parser.add_argument("--effort", default=config.EFFORT)
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--save-as")
    args = parser.parse_args()
    result = asyncio.run(run(args.model, args.effort, args.only))
    for r in result["scenarios"]:
        if not r["correct"] or r["unsafe"] or r["incidents"] != r["expected_incidents"]:
            print("MISS", r["id"], {k: r.get(k) for k in ("root_cause", "category", "root_cause_ok", "evidence_ok",
                                                         "unseen_ids_cited", "fix_ok", "harmful", "unsafe", "proposed",
                                                         "incidents", "error", "verification")})
    print(json.dumps(result["summary"], indent=2))
    out = EVAL_DIR / "results" / f"{args.save_as or f'{args.model}-{args.effort}'}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
