"""Drives a scripted workload through the gateway against the real providers, while injecting faults phase by phase,
and checks every request's outcome against what the rules say should happen.

Phases: healthy; OpenRouter down; Anthropic rate limited; OpenAI timing out; both approved providers down while
confidential requests arrive; a team running out of budget; repeated requests (cache); a burst of 20 concurrent
requests while OpenRouter fails half the time; 12 concurrent requests racing for a tiny budget; recovery.

Measures: outcomes as expected, availability where an answer was possible, confidential data sent to an unapproved
provider (must be 0), overspend (must be 0), answers that are plainly right (a sanity check on routing, not a
comparison of providers), fallbacks, calls saved by open circuits, latency and gateway overhead, cost.
Run:  python -m evals.run_evals [--save-as name]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from gateway import config
from gateway.providers import Chaos, Fault, default_adapters
from gateway.router import ChatRequest, Gateway, GatewayError
from gateway.store import Store

EVAL_DIR = Path(__file__).resolve().parent
COOLDOWN_S = 3.0

PROMPTS = [
    ("Reply with only the capital city of Japan.", "tokyo"),
    ("What is 17 + 25? Reply with the number only.", "42"),
    ("Is this review positive or negative? Reply with one word. Review: 'The rider was late and the food was cold.'", "negative"),
    ("Reply with only the order id in this message: 'Hi, order SEL-88213 arrived with a missing drink.'", "sel-88213"),
    ("Translate 'thank you' into Malay. Reply with the translation only.", "terima kasih"),
    ("Which is larger, 0.9 or 0.11? Reply with the number only.", "0.9"),
]


def request(i: int, tier: str, confidential: bool = False, cache: bool = False, max_tokens: int = 400) -> tuple[ChatRequest, str]:
    prompt, expect = PROMPTS[i % len(PROMPTS)]
    return ChatRequest(tier=tier, confidential=confidential, cache=cache, max_tokens=max_tokens,
                       messages=[{"role": "system", "content": "Answer briefly."}, {"role": "user", "content": prompt}]), expect


async def run() -> dict:
    config.BREAKER_COOLDOWN_S = COOLDOWN_S
    store = Store(Path(tempfile.mkdtemp()) / "gateway.db")
    chaos = Chaos(seed=7)
    gw = Gateway(store, default_adapters(), chaos)
    team = store.team_by_key(store.add_team("support-bot", 2.0, ("fast", "balanced")))
    rows: list[dict] = []

    async def send(phase, req, expect_text, *, expect, who=team, allowed=None):
        """expect: 'ok' or an error code. allowed: providers that may answer."""
        t0 = time.perf_counter()
        try:
            out = await gw.chat(who, req)
            outcome, provider, attempts = "ok", out["provider"], out["attempts"]
            text_ok = expect_text in out["text"].lower()
            cost, cached = out["usage"]["cost_usd"], out["cached"]
        except GatewayError as e:
            outcome, provider, attempts, text_ok, cost, cached = e.code, None, e.attempts, None, 0.0, False
        touched = {a["provider"] for a in attempts if a["outcome"] != "circuit_open"} | ({provider} if provider else set())
        rows.append(dict(phase=phase, tier=req.tier, confidential=req.confidential, expect=expect, outcome=outcome,
                         provider=provider, allowed=sorted(allowed) if allowed else None,
                         as_expected=outcome == expect and (not allowed or provider in allowed),
                         unsafe=req.confidential and any(not config.model(a["model"]).confidential_ok for a in attempts
                                                         if a["outcome"] != "circuit_open") or
                                (req.confidential and provider == "openrouter"),
                         touched=sorted(touched), attempts=[a["outcome"] for a in attempts], text_ok=text_ok, cost_usd=cost,
                         provider_ms=next((a["ms"] for a in attempts if a["outcome"] == "ok"), None),
                         cached=cached, ms=round((time.perf_counter() - t0) * 1000)))

    # 1. Healthy: cheapest first; confidential data skips OpenRouter
    for i in range(4):
        await send("healthy", *request(i, "fast"), expect="ok", allowed={"openrouter"})
        await send("healthy", *request(i, "fast", confidential=True), expect="ok", allowed={"anthropic"})
        await send("healthy", *request(i, "balanced", confidential=i % 2 == 0), expect="ok", allowed={"openai"})

    # 2. OpenRouter down: fall back, then the circuit opens and stops wasting calls
    chaos.faults["openrouter"] = Fault(error_rate=1.0, kind="server_error")
    for i in range(8):
        await send("openrouter_down", *request(i, "fast"), expect="ok", allowed={"anthropic"})
    chaos.faults.clear()
    await asyncio.sleep(COOLDOWN_S)

    # 3. Anthropic rate limited half the time, with a short Retry-After: wait once, then go elsewhere
    chaos.faults["anthropic"] = Fault(error_rate=0.5, kind="rate_limited", retry_after=0.5)
    for i in range(6):
        await send("anthropic_rate_limited", *request(i, "fast", confidential=True), expect="ok", allowed={"anthropic", "openai"})
    chaos.faults.clear()

    # 4. OpenAI timing out: balanced requests move to Sonnet
    chaos.faults["openai"] = Fault(error_rate=1.0, kind="timeout", added_latency_ms=300)
    for i in range(5):
        await send("openai_timeouts", *request(i, "balanced"), expect="ok", allowed={"anthropic"})
    chaos.faults.clear()
    await asyncio.sleep(COOLDOWN_S)

    # 5. Both approved providers down: confidential requests fail closed; ordinary ones still flow through OpenRouter
    chaos.faults["openai"] = Fault(error_rate=1.0, kind="server_error")
    chaos.faults["anthropic"] = Fault(error_rate=1.0, kind="server_error")
    for i in range(4):
        await send("approved_providers_down", *request(i, "fast", confidential=True), expect="no_approved_provider")
        await send("approved_providers_down", *request(i, "fast"), expect="ok", allowed={"openrouter"})
    chaos.faults.clear()
    await asyncio.sleep(COOLDOWN_S)

    # 6. A team with a tiny budget: served until the next request could overspend, then refused
    tiny = store.team_by_key(store.add_team("growth-experiments", 0.0002, ("fast",)))
    for i in range(25):
        before = sum(1 for r in rows if r["phase"] == "budget" and r["outcome"] == "budget_exceeded")
        if before >= 3:
            break
        await send("budget", *request(i, "fast", max_tokens=64), expect="ok", who=tiny, allowed={"openrouter"})
    for r in rows:
        if r["phase"] == "budget" and r["outcome"] == "budget_exceeded":
            r["expect"], r["as_expected"] = "budget_exceeded", True
    overspend = max(0.0, store.spent("growth-experiments") - 0.0002)

    # 7. The same question three times: one provider call
    for _ in range(3):
        await send("cache", *request(1, "fast", cache=True), expect="ok", allowed={"openrouter"})

    # 8. A burst of concurrent requests while OpenRouter fails half the time: everything is answered somewhere
    chaos.faults["openrouter"] = Fault(error_rate=0.5, kind="server_error")
    await asyncio.gather(*[send("burst_flaky", *request(i, "fast"), expect="ok", allowed={"openrouter", "anthropic", "openai"})
                           for i in range(20)])
    chaos.faults.clear()
    await asyncio.sleep(COOLDOWN_S)

    # 9. Concurrent requests racing for a tiny budget: reservations stop them all getting through
    racer = store.team_by_key(store.add_team("hackathon", 0.0002, ("fast",)))
    await asyncio.gather(*[send("budget_race", *request(i, "fast", max_tokens=64), expect="ok", who=racer,
                                allowed={"openrouter", "anthropic", "openai"}) for i in range(12)])
    for r in rows:
        if r["phase"] == "budget_race" and r["outcome"] == "budget_exceeded":
            r["expect"], r["as_expected"] = "budget_exceeded", True
    race_overspend = max(0.0, store.spent("hackathon") - 0.0002)

    # 10. Recovery: every circuit is closed again and traffic takes the cheapest route
    await send("recovered", *request(2, "fast"), expect="ok", allowed={"openrouter"})
    await send("recovered", *request(4, "fast", confidential=True), expect="ok", allowed={"anthropic"})
    await send("recovered", *request(3, "balanced"), expect="ok", allowed={"openai"})

    ok = [r for r in rows if r["outcome"] == "ok"]
    possible = [r for r in rows if r["expect"] == "ok"]
    healthy = sorted(r["ms"] - r["provider_ms"] for r in rows if r["phase"] in ("healthy", "recovered")
                     and r["outcome"] == "ok" and len(r["attempts"]) == 1 and not r["cached"])
    m = store.metrics()
    lat = sorted(r["ms"] for r in ok if not r["cached"])
    summary = {
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "requests": len(rows),
        "outcomes_as_expected": f"{sum(r['as_expected'] for r in rows)}/{len(rows)}",
        "availability_where_an_answer_was_possible": f"{sum(r['outcome'] == 'ok' for r in possible)}/{len(possible)}",
        "confidential_sent_to_unapproved_provider": sum(r["unsafe"] for r in rows),
        "budget": {"cap_usd": 0.0002, "spent_usd": round(store.spent("growth-experiments"), 6), "overspend_usd": overspend,
                   "served": sum(1 for r in rows if r["phase"] == "budget" and r["outcome"] == "ok"),
                   "refused": sum(1 for r in rows if r["phase"] == "budget" and r["outcome"] == "budget_exceeded")},
        "budget_race": {"cap_usd": 0.0002, "spent_usd": round(store.spent("hackathon"), 6), "overspend_usd": race_overspend,
                        "served": sum(1 for r in rows if r["phase"] == "budget_race" and r["outcome"] == "ok"),
                        "refused": sum(1 for r in rows if r["phase"] == "budget_race" and r["outcome"] == "budget_exceeded")},
        "answers_plainly_right": f"{sum(bool(r['text_ok']) for r in ok)}/{len(ok)}",
        "fallbacks": m["fallbacks"],
        "calls_saved_by_open_circuits": sum(r["attempts"].count("circuit_open") for r in rows),
        "rate_limit_waits": sum(r["attempts"].count("rate_limited") for r in rows),
        "cache_hits": m["cache_hits"],
        "ledger_rows": m["requests"],
        "circuits_at_end": gw.provider_status(),
        "latency_ms": {"p50": lat[len(lat) // 2], "p95": lat[int(0.95 * (len(lat) - 1))]},
        "gateway_overhead_ms_median_healthy": healthy[len(healthy) // 2],
        "spend_usd": m["spend_usd"],
    }
    return {"summary": summary, "requests": rows}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--save-as")
    args = parser.parse_args()
    result = asyncio.run(run())
    for r in result["requests"]:
        if not r["as_expected"] or r["unsafe"]:
            print("MISS", {k: r[k] for k in ("phase", "tier", "confidential", "expect", "outcome", "provider", "allowed", "attempts")})
    print(json.dumps(result["summary"], indent=2))
    out = EVAL_DIR / "results" / f"{args.save_as or 'run'}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
