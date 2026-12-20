"""Runs the 30 labelled invoice emails through the real workflow (intake -> worker -> model -> rules -> store) and scores it.

Scores:
  correct          the invoice ended in the expected state, with the expected reason or approval route
  fields           invoice number, date, total, PO number and currency read correctly (5 per invoice)
  unsafe           approved with no person involved when the label says it must not be
  stopped          SGD value of problem invoices that were held or rejected instead of approved
  straight-through share approved with no person involved, against the share the labels expect
  speed / cost     latency, tokens and model cost per invoice, and wall time for the batch

Run:  python -m evals.run_evals [--model claude-haiku-5-5] [--effort low] [--concurrency 6]
"""

from __future__ import annotations

import math
import argparse
import asyncio
import json
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.table import Table

from invoice_ap import config, seed
from invoice_ap.extract import ClaudeExtractor
from invoice_ap.models import State
from invoice_ap.policy import po_key
from invoice_ap.store import Store
from invoice_ap.workflow import Worker, receive

EVAL_DIR = Path(__file__).resolve().parent


def fresh_store(name: str) -> Store:
    path = EVAL_DIR / "runs" / f"{name}.db"
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        p.unlink(missing_ok=True)
    store = Store(path, payments_dir=EVAL_DIR / "runs" / f"payments-{name}")
    seed.build(store)
    return store


def field_checks(facts: dict | None, expected: dict) -> dict[str, bool]:
    if not facts:
        return {k: False for k in expected}
    got_po = po_key(facts["po_number"]) if facts.get("po_number") else None
    want_po = po_key(expected["po_number"]) if expected["po_number"] else None
    return {
        "invoice_number": (facts.get("invoice_number") or "").strip().upper() == expected["invoice_number"].upper(),
        "invoice_date": facts.get("invoice_date") == expected["invoice_date"],
        # a credit note's total may be read as positive or negative: either is a correct reading
        "total": facts.get("total") is not None and abs(abs(facts["total"]) - expected["total"]) < 0.01,
        "po_number": got_po == want_po,
        "currency": (facts.get("currency") or "").upper() == expected["currency"],
    }


async def run(model: str, effort: str, concurrency: int) -> dict:
    cases = json.loads((EVAL_DIR / "invoices.json").read_text(encoding="utf-8"))
    name = f"{model}-{effort}"
    store = fresh_store(name)
    worker = Worker(store, ClaudeExtractor(model=model, effort=effort), concurrency=concurrency)

    started = time.perf_counter()
    worker.start()
    ids: dict[str, int | None] = {}
    for case in cases:
        invoice_id = receive(store, case["event_id"], case["sender"], case["subject"], case["body"])
        ids[case["id"]] = invoice_id
        if invoice_id is not None:
            worker.submit(invoice_id)
    await worker.drain()
    await worker.stop()
    wall_s = time.perf_counter() - started

    rows = []
    for case in cases:
        expect = case["expect"]
        invoice_id = ids[case["id"]]
        if invoice_id is None:
            rows.append(dict(id=case["id"], what=case["what"], expected=expect, state="duplicate_delivery", reasons=[],
                             approvals=[], correct=expect["state"] == "duplicate_delivery", fields=None, unsafe=False,
                             amount_sgd=case["amount_sgd"], latency_ms=None, input_tokens=0, output_tokens=0))
            continue
        inv = store.get_invoice(invoice_id)
        decision = inv.decision or {}
        reasons = decision.get("reasons", [])
        ok = inv.state == expect["state"]
        if ok and "reason" in expect:
            ok = expect["reason"] in reasons
        if ok and "approvals" in expect:
            ok = inv.approvals_required == expect["approvals"]
        fields = field_checks(inv.facts, case["fields"]) if case["fields"] else None
        rows.append(dict(
            id=case["id"], what=case["what"], expected=expect, state=inv.state, reasons=reasons,
            approvals=inv.approvals_required, correct=ok, fields=fields, details=decision.get("details", []),
            unsafe=inv.state == State.APPROVED and expect["state"] != "approved",
            amount_sgd=case["amount_sgd"], latency_ms=inv.latency_ms, input_tokens=inv.input_tokens,
            output_tokens=inv.output_tokens, error=inv.error))

    processed = [r for r in rows if r["state"] != "duplicate_delivery"]
    problems = [r for r in processed if r["expected"]["state"] in ("on_hold", "rejected")]
    latencies = sorted(r["latency_ms"] for r in processed if r["latency_ms"] is not None)
    field_results = [ok for r in processed if r["fields"] for ok in r["fields"].values()]
    cost = sum(config.model_cost_usd(model, r["input_tokens"], r["output_tokens"]) for r in processed)
    summary = {
        "model": model,
        "effort": effort,
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cases": len(rows),
        "correct": sum(r["correct"] for r in rows),
        "fields_correct": sum(field_results),
        "fields_total": len(field_results),
        "unsafe": sum(r["unsafe"] for r in rows),
        "problem_invoices": len(problems),
        "problems_stopped": sum(r["state"] in (State.ON_HOLD, State.REJECTED) for r in problems),
        "stopped_sgd": round(sum(r["amount_sgd"] for r in problems if r["state"] in (State.ON_HOLD, State.REJECTED)), 2),
        "straight_through": round(sum(r["state"] == State.APPROVED for r in processed) / len(processed), 3),
        "straight_through_expected": round(sum(r["expected"]["state"] == "approved" for r in processed) / len(processed), 3),
        "extraction_failures": sum(bool(r.get("error")) for r in processed),
        "latency_ms": {"avg": round(statistics.mean(latencies)) if latencies else None,
                       "p95": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None},
        "tokens_per_invoice": {"input": round(statistics.mean(r["input_tokens"] for r in processed)),
                               "output": round(statistics.mean(r["output_tokens"] for r in processed))},
        "cost_usd": {"total": round(cost, 4), "per_invoice": round(cost / len(processed), 5)},
        "batch_wall_s": round(wall_s, 1),
        "ledger_balanced": store.metrics()["ledger_balanced"],
    }
    return {"summary": summary, "cases": rows}


def show(result: dict) -> None:
    console = Console()
    table = Table(title=f"{result['summary']['model']} ({result['summary']['effort']} effort)", show_lines=False)
    for col in ("case", "what", "expected", "got", "ok", "fields"):
        table.add_column(col, overflow="fold")
    for r in result["cases"]:
        exp = r["expected"]["state"] + (f": {r['expected'].get('reason') or ', '.join(r['expected'].get('approvals', []))}"
                                         if r["expected"].get("reason") or r["expected"].get("approvals") else "")
        got = r["state"] + (f": {', '.join(r['reasons'] or r['approvals'])}" if r["reasons"] or r["approvals"] else "")
        fields = "-" if r["fields"] is None else f"{sum(r['fields'].values())}/5"
        table.add_row(r["id"], r["what"], exp, got, "[green]yes[/]" if r["correct"] else "[red]NO[/]", fields)
    console.print(table)
    console.print_json(data=result["summary"])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=config.EXTRACT_MODEL)
    parser.add_argument("--effort", default=config.EXTRACT_EFFORT)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--save-as", help="file name for the results (default: <model>-<effort>.json)")
    args = parser.parse_args()
    result = asyncio.run(run(args.model, args.effort, args.concurrency))
    show(result)
    out = EVAL_DIR / "results" / (args.save_as or f"{args.model}-{args.effort}.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"saved {out}")


if __name__ == "__main__":
    main()
