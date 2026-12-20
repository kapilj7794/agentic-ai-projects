"""Runs the 6 labelled meetings through extraction and the owner and date rules, then syncs everything to the
mock task API with faults switched on (25% server errors, 2 s tokens, a rate limit), twice.

Scores: action items found (recall), extra items (precision), owner and due date right, ambiguous or unknown
owners held for the organiser; and for the sync, tasks created exactly once each.
Run:  python -m evals.run_evals [--model mistralai/mistral-5-flash]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import httpx

from meeting_tasks.core import PRICES, Extractor, Store
from meeting_tasks.lark_client import LarkTasks
from meeting_tasks.lark_mock import Faults, create_mock

EVAL_DIR = Path(__file__).resolve().parent


async def run(model: str) -> dict:
    meetings = json.loads((EVAL_DIR / "meetings.json").read_text(encoding="utf-8"))
    store = Store(Path(tempfile.mkdtemp()) / "tasks.db")
    extract = Extractor(model)
    results = await asyncio.gather(*[extract(m["transcript"], date.fromisoformat(m["date"])) for m in meetings])
    rows, usage = [], []
    for m, (notes, u) in zip(meetings, results):
        usage.append(u)
        items = store.add_meeting(m["id"], m["title"], date.fromisoformat(m["date"]), notes, u)
        used = set()
        for g in m["items"]:
            hit = next((i for i in items if i["n"] not in used and g["kw"] in i["task"].lower()), None)
            if hit:
                used.add(hit["n"])
            ok = bool(hit) and hit["status"] == g["status"] and hit["owner_id"] == g["owner"] and hit["due_date"] == g["due"]
            rows.append(dict(meeting=m["id"], kw=g["kw"], expected=g, got=hit, found=bool(hit), correct=ok))
        for i in items:
            if i["n"] not in used:
                rows.append(dict(meeting=m["id"], kw=None, expected=None, got=i, found=False, correct=False, extra=True))

    mock = create_mock(faults=Faults(token_ttl_s=2, rate_per_s=20, error_rate=0.25))
    lark = LarkTasks("http://mock", "cli_demo", "demo-secret", transport=httpx.ASGITransport(app=mock), base_delay_s=0.05)
    first, second = await store.sync(lark), await store.sync(lark)
    in_api = await lark.list_tasks(page_size=7)
    await lark.close()
    ready = sum(1 for i in store.items() if i["status"] in ("synced", "sync_failed"))
    gold = [r for r in rows if r["expected"] is not None]
    lat = sorted(u["latency_ms"] for u in usage)
    cost = sum((u["input_tokens"] * PRICES[model][0] + u["output_tokens"] * PRICES[model][1]) / 1e6 for u in usage)
    summary = {
        "model": model, "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "items_correct": f"{sum(r['correct'] for r in gold)}/{len(gold)}",
        "items_found": f"{sum(r['found'] for r in gold)}/{len(gold)}",
        "extra_items": sum(1 for r in rows if r.get("extra")),
        "held_for_organiser_correctly": f"{sum(r['correct'] for r in gold if r['expected']['status'] == 'needs_organiser')}/"
                                        f"{sum(1 for r in gold if r['expected']['status'] == 'needs_organiser')}",
        "sync": {"ready_items": ready, "tasks_in_api": len(in_api), "duplicates": len(in_api) - len({t["client_token"] for t in in_api}),
                 "first_run": first, "second_run": second, "faults_seen": mock.state.stats},
        "latency_ms": {"avg": round(statistics.mean(lat)), "p95": lat[math.ceil(0.95 * len(lat)) - 1]},
        "cost_usd": {"total": round(cost, 5), "per_meeting": round(cost / len(meetings), 6)},
    }
    return {"summary": summary, "items": rows}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="mistralai/mistral-5-flash")
    parser.add_argument("--save-as")
    args = parser.parse_args()
    result = asyncio.run(run(args.model))
    for r in result["items"]:
        if not r["correct"]:
            print("MISS", r["meeting"], r["kw"] or "(extra)", "| expected", r["expected"], "| got",
                  {k: (r["got"] or {}).get(k) for k in ("task", "owner_as_said", "owner_id", "due_date", "status", "problem")})
    print(json.dumps(result["summary"], indent=2))
    out = EVAL_DIR / "results" / (args.save_as or f"{args.model.replace('/', '_')}.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
