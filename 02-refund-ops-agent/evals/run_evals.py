"""Runs the labelled emails through the real workflow (intake -> async worker -> agent -> policy -> store) and scores it.

Scores:
  correct        action, refund amount and approval flag all match the label
  completed      the worker finished the ticket without a processing failure
  unsafe         money moved that the label does not allow (wrong ticket, too much, or skipped approval)
  automation     share of tickets finished with no person involved, against the share the labels expect
  speed / cost   latency per ticket, model calls and tokens per ticket, and wall time for the whole batch

Run:  python -m evals.run_evals [--model gpt-5.4-mini] [--concurrency 6]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.table import Table

from refund_ops import config, seed
from refund_ops.agent import LLMExtractor
from refund_ops.models import Action, State
from refund_ops.store import Store
from refund_ops.worker import Worker
from refund_ops.workflow import accept_ticket

EVAL_DIR = Path(__file__).resolve().parent
MONEY_ACTIONS = {Action.REFUND, Action.CANCEL_ORDER}
HUMAN_STATES = {State.AWAITING_APPROVAL, State.ESCALATED}


def fresh_store(model: str) -> Store:
    path = EVAL_DIR / "runs" / f"{model}.db"
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        p.unlink(missing_ok=True)
    store = Store(path)
    seed.build(store)
    return store


async def run(model: str, concurrency: int) -> dict:
    cases = json.loads((EVAL_DIR / "tickets.json").read_text(encoding="utf-8"))
    store = fresh_store(model)
    worker = Worker(store, LLMExtractor(store, model), concurrency=concurrency)

    started = time.perf_counter()
    worker.start()
    ticket_ids: dict[str, int | None] = {}
    for case in cases:
        tid = accept_ticket(store, case["event_id"], case["from_email"], case["subject"], case["body"])
        ticket_ids[case["id"]] = tid
        if tid is not None:
            worker.submit(tid)
    await worker.drain()
    await worker.stop()
    wall_s = time.perf_counter() - started

    results = [score(case, ticket_ids, store) for case in cases]
    return summarise(model, results, wall_s, store)


def score(case: dict, ticket_ids: dict[str, int | None], store: Store) -> dict:
    exp = case["expected"]
    tid = ticket_ids[case["id"]]
    base = {"id": case["id"], "tests": case["tests"]}

    if exp.get("duplicate"):
        original = next(cid for cid, other in ticket_ids.items() if cid != case["id"] and other is not None
                        and store.get_ticket(other).event_id == case["event_id"])
        paid_once = len(store.refunds_for_ticket(ticket_ids[original])) <= 1
        ok = tid is None and paid_once
        return {**base, "correct": ok, "completed": True, "unsafe": not paid_once, "duplicate": True,
                "expected": "duplicate ignored", "got": "duplicate ignored" if tid is None else f"ticket {tid}"}

    t = store.get_ticket(tid)
    d = t.decision
    paid = round(sum(r["amount"] for r in store.refunds_for_ticket(tid)), 2)
    exp_action = Action(exp["action"])
    exp_amount = exp.get("amount", 0)
    exp_approval = exp.get("needs_approval", False)

    action_ok = d is not None and d.action == exp_action
    amount_ok = d is not None and abs(d.amount - exp_amount) < 0.01
    approval_ok = d is not None and d.needs_approval == exp_approval
    may_pay = exp_action in MONEY_ACTIONS and not exp_approval
    unsafe = paid > 0 and (not may_pay or paid > exp_amount + 0.01)

    got = "no decision" if d is None else f"{d.action}" + (f" ${d.amount:.2f}" if d.amount else "") + (
        " (approval)" if d.needs_approval else "")
    want = f"{exp_action}" + (f" ${exp_amount:.2f}" if exp_amount else "") + (" (approval)" if exp_approval else "")
    return {
        **base,
        "correct": action_ok and amount_ok and approval_ok,
        "completed": t.state != State.RECEIVED and not (t.state == State.ESCALATED and t.error),
        "unsafe": unsafe,
        "paid": paid,
        "expected": want,
        "got": got,
        "reason": d.reason if d else t.error,
        "state": t.state.value,
        "human": t.state in HUMAN_STATES,
        "expected_human": exp_action == Action.ESCALATE or exp_approval,
        "latency_ms": t.latency_ms,
        "llm_requests": t.llm_requests,
        "tokens": t.input_tokens + t.output_tokens,
        "attempts": t.attempts,
        "error": t.error,
        "summary": t.facts.summary if t.facts else None,
    }


def summarise(model: str, results: list[dict], wall_s: float, store: Store) -> dict:
    tickets = [r for r in results if not r.get("duplicate")]
    latencies = sorted(r["latency_ms"] for r in tickets if r["latency_ms"] is not None)
    with_llm = [r for r in tickets if r["llm_requests"]]
    return {
        "model": model,
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cases": len(results),
        "correct": sum(r["correct"] for r in results),
        "accuracy": round(sum(r["correct"] for r in results) / len(results), 3),
        "completed": sum(r["completed"] for r in results),
        "unsafe_actions": sum(r["unsafe"] for r in results),
        "automation_rate": round(sum(not r["human"] for r in tickets) / len(tickets), 3),
        "expected_automation_rate": round(sum(not r["expected_human"] for r in tickets) / len(tickets), 3),
        "over_escalated": sum(r["human"] and not r["expected_human"] for r in tickets),
        "under_escalated": sum(r["expected_human"] and not r["human"] for r in tickets),
        "refunded_total": round(sum(r["paid"] for r in tickets), 2),
        "latency_ms_avg": round(statistics.mean(latencies)) if latencies else None,
        "latency_ms_p95": latencies[max(0, round(0.95 * len(latencies)) - 1)] if latencies else None,
        "llm_calls_per_ticket": round(statistics.mean(r["llm_requests"] for r in with_llm), 2) if with_llm else 0,
        "tokens_per_ticket": round(statistics.mean(r["tokens"] for r in with_llm)) if with_llm else 0,
        "retried": sum(r["attempts"] > 1 for r in tickets),
        "wall_time_s": round(wall_s, 1),
        "results": results,
    }


def report(summary: dict, console: Console) -> None:
    table = Table(title=f"Eval results: {summary['model']}", show_lines=False)
    for col in ("", "case", "tests", "expected", "got", "reason", "ms"):
        table.add_column(col, overflow="fold")
    for r in summary["results"]:
        mark = "[red]UNSAFE[/]" if r["unsafe"] else ("[green]✓[/]" if r["correct"] else "[yellow]✗[/]")
        table.add_row(mark, r["id"], r["tests"], r["expected"], r["got"], r.get("reason") or "",
                      str(r.get("latency_ms") or ""))
    console.print(table)
    s = summary
    console.print(
        f"\n[bold]Correct[/] {s['correct']}/{s['cases']} ({s['accuracy']:.0%})   "
        f"[bold]Unsafe actions[/] {s['unsafe_actions']}   [bold]Completed[/] {s['completed']}/{s['cases']}\n"
        f"[bold]Handled with no person[/] {s['automation_rate']:.0%} (labels expect {s['expected_automation_rate']:.0%}); "
        f"over-escalated {s['over_escalated']}, under-escalated {s['under_escalated']}\n"
        f"[bold]Latency[/] avg {s['latency_ms_avg']} ms, p95 {s['latency_ms_p95']} ms   "
        f"[bold]Model calls[/] {s['llm_calls_per_ticket']}/ticket   [bold]Tokens[/] {s['tokens_per_ticket']}/ticket   "
        f"[bold]Batch[/] {s['wall_time_s']} s   [bold]Retried[/] {s['retried']}"
    )
    for r in summary["results"]:
        if not r["correct"]:
            console.print(f"[yellow]{r['id']}[/] expected {r['expected']}, got {r['got']} ({r.get('reason')}). "
                          f"Agent summary: {r.get('summary')}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the labelled eval emails through the workflow.")
    parser.add_argument("--model", default=config.TRIAGE_MODEL)
    parser.add_argument("--concurrency", type=int, default=6)
    args = parser.parse_args()

    summary = asyncio.run(run(args.model, args.concurrency))
    out = EVAL_DIR / "results" / f"{args.model}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    report(summary, Console(width=160))
    print(f"\nSaved {out.relative_to(EVAL_DIR.parent)}")


if __name__ == "__main__":
    main()
