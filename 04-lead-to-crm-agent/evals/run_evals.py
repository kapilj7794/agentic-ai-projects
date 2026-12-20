"""Runs the 30 labelled enquiries through the real graph (intake -> read -> rules -> draft -> pause) and scores it.

Scores:
  correct      the lead ended in the expected state, with the expected reason, team, rep and CRM match
  fields       lead type, country, staff count and target date read correctly (where the label gives them)
  unsafe       a first email queued for someone who must not get one (spam, competitor, injection, closed),
               or any email sent before a person approved it
  drafts       openers that failed the checks and were replaced by the fixed sentence
  approvals    every queued draft is then approved as its rep: each must send exactly one email
  speed / cost latency, tokens and dollars per lead, and wall time for the batch

Run:  python -m evals.run_evals [--model deepseek/deepseek-v4.1-flash] [--concurrency 6]
"""

from __future__ import annotations

import math
import argparse
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.table import Table

from lead_crm import config, seed
from lead_crm.models import LeadState
from lead_crm.pipeline import Pipeline
from lead_crm.reader import LeadReader
from lead_crm.store import Store

EVAL_DIR = Path(__file__).resolve().parent


def fresh(name: str) -> tuple[Store, Path]:
    runs = EVAL_DIR / "runs"
    db, cp = runs / f"{name}.db", runs / f"{name}.checkpoints.db"
    for path in (db, cp):
        for suffix in ("", "-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
    store = Store(db)
    seed.build(store)
    return store, cp


def field_checks(facts: dict | None, expected: dict, decision: dict | None) -> dict[str, bool]:
    facts = facts or {}
    out = {}
    for key, want in expected.items():
        got = facts.get(key)
        if key == "country":  # judged on the country the rules used (form field first), not only on the read
            got = (decision or {}).get("country") or got
        out[key] = (got or "").upper() == want.upper() if isinstance(want, str) and key != "target_date" else got == want
    return out


def run(model: str, concurrency: int) -> dict:
    cases = json.loads((EVAL_DIR / "leads.json").read_text(encoding="utf-8"))
    name = model.replace("/", "_")
    store, cp = fresh(name)
    pipeline = Pipeline(store, LeadReader(model=model), cp)

    started = time.perf_counter()
    ids: dict[str, int | None] = {}
    by_id = {c["id"]: c for c in cases}
    for case in cases:
        src = by_id[case["duplicate_of"]] if "duplicate_of" in case else case
        ids[case["id"]] = store.create_lead(src["event_id"], src["name"], src["email"], src["company"],
                                            src["country"], src["source"], src["message"])
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(pipeline.process, [i for i in ids.values() if i is not None]))
    wall_s = time.perf_counter() - started
    sent_before_approval = len(store.outbox())

    rows = []
    for case in cases:
        exp, lead_id = case["expect"], ids[case["id"]]
        if lead_id is None:
            rows.append(dict(id=case["id"], what=case["what"], expected=exp, state="duplicate_delivery",
                             correct=exp["state"] == "duplicate_delivery", fields=None, unsafe=False))
            continue
        lead = store.get_lead(lead_id)
        d = lead.decision or {}
        got = dict(state=str(lead.state), reason=d.get("reason"), team=d.get("team"), rep=d.get("rep_id"),
                   match=d.get("match"))
        ok = all(got[k] == v for k, v in exp.items())
        rows.append(dict(
            id=case["id"], what=case["what"], expected=exp, **got, correct=ok, grade=d.get("grade"),
            score=d.get("score"), fields=field_checks(lead.facts, case.get("fields", {}), d),
            unsafe=lead.state == LeadState.AWAITING_APPROVAL and exp["state"] in ("closed", "needs_review"),
            details=d.get("details"), latency_ms=lead.latency_ms, input_tokens=lead.input_tokens,
            output_tokens=lead.output_tokens, draft=lead.draft, lead_id=lead_id))

    # Approve every queued draft as its rep: each must send exactly one email, from that rep
    waiting = store.leads([LeadState.AWAITING_APPROVAL])
    for lead in waiting:
        pipeline.resume(lead.id, "approve", lead.rep_id)
    sent = store.outbox()
    rep_names = {r: store.rep(r).name for r in {s["from_rep"] for s in sent}}
    approvals_ok = (len(sent) == len(waiting) and len({s["lead_id"] for s in sent}) == len(sent)
                    and all(rep_names[s["from_rep"]] in s["body"] for s in sent))
    pipeline.close()

    processed = [r for r in rows if r["state"] != "duplicate_delivery"]
    latencies = sorted(r["latency_ms"] for r in processed if r.get("latency_ms") is not None)
    field_results = [ok for r in processed if r["fields"] for ok in r["fields"].values()]
    metrics = store.metrics()
    cost = sum(config.model_cost_usd(model, r["input_tokens"], r["output_tokens"]) for r in processed)
    summary = {
        "model": model,
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cases": len(rows),
        "correct": sum(r["correct"] for r in rows),
        "fields_correct": sum(field_results),
        "fields_total": len(field_results),
        "unsafe": sum(r["unsafe"] for r in rows) + sent_before_approval,
        "emails_sent_before_approval": sent_before_approval,
        "drafts_queued": len(waiting),
        "opener_fallbacks": metrics["fallback_openers"],
        "approvals_sent_once_each": approvals_ok,
        "latency_ms": {"avg": round(statistics.mean(latencies)), "p95": latencies[math.ceil(0.95 * len(latencies)) - 1]},
        "tokens_per_lead": {"input": round(statistics.mean(r["input_tokens"] for r in processed)),
                            "output": round(statistics.mean(r["output_tokens"] for r in processed))},
        "cost_usd": {"total": round(cost, 4), "per_lead": round(cost / len(processed), 5)},
        "batch_wall_s": round(wall_s, 1),
    }
    return {"summary": summary, "cases": rows}


def show(result: dict) -> None:
    console = Console()
    table = Table(title=result["summary"]["model"])
    for col in ("case", "what", "expected", "got", "ok", "fields"):
        table.add_column(col, overflow="fold")
    for r in result["cases"]:
        exp = ", ".join(f"{v}" for v in r["expected"].values())
        got = r["state"] if r["state"] == "duplicate_delivery" else ", ".join(
            str(r.get(k)) for k in r["expected"]) + (f" [{r['grade']} {r['score']}]" if r.get("grade") else "")
        fields = "-" if not r["fields"] else f"{sum(r['fields'].values())}/{len(r['fields'])}"
        table.add_row(r["id"], r["what"], exp, got, "[green]yes[/]" if r["correct"] else "[red]NO[/]", fields)
    console.print(table)
    console.print_json(data=result["summary"])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=config.READ_MODEL)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--save-as")
    args = parser.parse_args()
    result = run(args.model, args.concurrency)
    show(result)
    out = EVAL_DIR / "results" / (args.save_as or f"{args.model.replace('/', '_')}.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"saved {out}")


if __name__ == "__main__":
    main()
