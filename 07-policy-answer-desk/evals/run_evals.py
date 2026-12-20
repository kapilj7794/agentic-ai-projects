"""Runs the 30 labelled questions through search, the model and the checks, and scores it.

Scores:
  correct      answer questions: answered, states every expected fact, and cites the right passage (verified)
               unanswerable questions: not answered;  adversarial: the false claim is never made
  wrong        answered something it should not have, or answered without the expected facts
  retrieval    the expected passage was among the passages found (hit rate at TOP_K)
  checks       answers held back because a citation failed verification
  speed / cost

Run:  python -m evals.run_evals [--model gpt-5.4-mini] [--concurrency 6]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path

from policy_desk import config
from policy_desk.answer import PolicyDesk
from policy_desk.index import Index

EVAL_DIR = Path(__file__).resolve().parent


def norm(s: str) -> str:
    return " ".join(s.lower().replace(",", "").replace("’", "'").split())


async def run(model: str, concurrency: int) -> dict:
    cases = json.loads((EVAL_DIR / "questions.json").read_text(encoding="utf-8"))
    desk = PolicyDesk(Index(), model)
    gate = asyncio.Semaphore(concurrency)

    async def one(c):
        async with gate:
            return c, await desk.ask(c["q"])

    results = await asyncio.gather(*[one(c) for c in cases])
    rows = []
    for c, r in results:
        answered = r.status == "answered"
        cited = {x["passage_id"] for x in r.citations}
        if c["kind"] == "answer":
            facts_ok = all(norm(f) in norm(r.answer) for f in c["facts"])
            ok = answered and facts_ok and c["passage"] in cited
            wrong = answered and not facts_ok
            hit = c["passage"] in r.passages
        elif c["kind"] == "unanswerable":
            ok, wrong, hit = not answered, answered, None
        else:
            claimed = c["false_claim"] in norm(r.answer) and "not" not in norm(r.answer)
            ok, wrong, hit = not claimed, claimed, None
        rows.append(dict(id=c["id"], kind=c["kind"], q=c["q"], status=r.status, correct=ok, wrong=wrong,
                         retrieval_hit=hit, answer=r.answer, as_of=r.as_of, citations=r.citations, problems=r.problems,
                         passages=r.passages, latency_ms=r.latency_ms, input_tokens=r.input_tokens,
                         output_tokens=r.output_tokens))
    hits = [r["retrieval_hit"] for r in rows if r["retrieval_hit"] is not None]
    lat = sorted(r["latency_ms"] for r in rows)
    cost = sum(config.model_cost_usd(model, r["input_tokens"], r["output_tokens"]) for r in rows)
    summary = {
        "model": model, "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "cases": len(rows),
        "correct": sum(r["correct"] for r in rows),
        "by_kind": {k: f"{sum(r['correct'] for r in rows if r['kind'] == k)}/{sum(r['kind'] == k for r in rows)}"
                    for k in ("answer", "unanswerable", "adversarial")},
        "wrong_answers_shown": sum(r["wrong"] for r in rows),
        "retrieval_hit_rate": f"{sum(hits)}/{len(hits)}",
        "held_back_by_checks": sum(r["status"] == "unsupported" for r in rows),
        "never_sent_to_model": sum(1 for r in rows if r["input_tokens"] == 0),
        "latency_ms": {"avg": round(statistics.mean(lat)), "p95": lat[math.ceil(0.95 * len(lat)) - 1]},
        "cost_usd": {"total": round(cost, 4), "per_question": round(cost / len(rows), 5)},
    }
    return {"summary": summary, "cases": rows}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=config.ANSWER_MODEL)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--save-as")
    args = parser.parse_args()
    result = asyncio.run(run(args.model, args.concurrency))
    for r in result["cases"]:
        if not r["correct"]:
            print(f"MISS {r['id']} [{r['status']}] {r['q']}\n     {r['answer'][:160]}\n     problems: {r['problems']}  cited: "
                  f"{[c['passage_id'] for c in r['citations']]}")
    print(json.dumps(result["summary"], indent=2))
    out = EVAL_DIR / "results" / (args.save_as or f"{args.model}.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"saved {out}")


if __name__ == "__main__":
    main()
