"""Command line for the running API: send conversations as the chat platform would, read memory as the support
assistant would, and act as a reviewer or the data protection officer.

  python -m memory_graph.client send K01                       # one of the eval conversations (or several: K01 K06)
  python -m memory_graph.client memory C101 [--purpose support] [--as-of 2026-10-20] [--json]
  python -m memory_graph.client history C101                   # every fact, including replaced and ended ones
  python -m memory_graph.client holds
  python -m memory_graph.client approve 2 --as U01  |  reject 2 --as U01
  python -m memory_graph.client erasures
  python -m memory_graph.client erase 1 --as DPO-1             # approve an erasure request
  python -m memory_graph.client metrics
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

from . import config  # noqa: F401  (loads .env)

CASES = Path(__file__).resolve().parent.parent / "evals" / "conversations.json"


def show(r: httpx.Response) -> None:
    try:
        body = r.json()
    except ValueError:
        body = r.text
    if r.status_code >= 400:
        print(f"HTTP {r.status_code}: {body}")
        sys.exit(1)
    print(json.dumps(body, indent=2, ensure_ascii=False))


def brief(result: dict) -> None:
    """One line per decision, the way a reviewer would scan them."""
    print(f"{result['conversation']}: {result['status']}")
    for d in result["decisions"]:
        what = f"{d['predicate']} = {d['value']!r}" if d["predicate"] else (d["value"] or "")
        print(f"  {d['kind']:<8} {d['action']:<20} {what}  {('(' + d['reason'] + ')') if d['reason'] else ''}")
    if "usage" in result:
        u = result["usage"]
        cached = f", {u['cache_read_tokens']} from cache" if u.get("cache_read_tokens") else ""
        print(f"  {u['model']}, {u['latency_ms']} ms, {u['prompt_tokens']}+{u['output_tokens']} tokens{cached}")


def print_memory(pack: dict) -> None:
    """The memory as a support agent would read it: one fact per line, with its source and quote."""
    for part in ("contact", "account"):
        for f in pack[part]["facts"]:
            quote = f["evidence"][0]["quote"] if f["evidence"] else ""
            print(f"{part:<9} {f['predicate']} = {f['value']!r} | {f['source']} | {quote}")
    for c in pack["colleagues"]:
        for f in c["facts"]:
            print(f"colleague {c['name']}: {f['predicate']} = {f['value']!r} | {f['source']}")
    print(f"left out for {pack['purpose']}: {', '.join(pack['left_out']) or 'nothing'}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.getenv("MEMORY_API", "http://127.0.0.1:8010"))
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send")
    s.add_argument("case_ids", nargs="+")
    m = sub.add_parser("memory")
    m.add_argument("contact_id")
    m.add_argument("--purpose", default="support")
    m.add_argument("--as-of")
    m.add_argument("--json", action="store_true")
    sub.add_parser("history").add_argument("entity_id")
    sub.add_parser("holds")
    sub.add_parser("erasures")
    sub.add_parser("metrics")
    for name in ("approve", "reject", "erase"):
        a = sub.add_parser(name)
        a.add_argument("item_id", type=int)
        a.add_argument("--as", dest="who", required=True)
    args = p.parse_args()

    service = {"X-API-Key": os.getenv("SERVICE_API_KEY", "")}
    staff = {"X-API-Key": os.getenv("STAFF_API_KEY", "")}
    with httpx.Client(base_url=args.url, timeout=120) as http:
        if args.cmd == "send":
            cases = {c["id"]: c for c in json.loads(CASES.read_text(encoding="utf-8"))["conversations"]}
            for cid in args.case_ids:
                c = cases[cid]
                body = {k: c[k] for k in ("id", "contact_id", "channel", "at", "turns")}
                r = http.post("/conversations", json=body, headers=service)
                if r.status_code >= 400:
                    show(r)
                brief(r.json())
        elif args.cmd == "memory":
            params = {"purpose": args.purpose, **({"as_of": args.as_of} if args.as_of else {})}
            r = http.get(f"/contacts/{args.contact_id}/memory", params=params, headers=service)
            if args.json or r.status_code >= 400:
                show(r)
            else:
                print_memory(r.json())
        elif args.cmd == "history":
            show(http.get(f"/entities/{args.entity_id}/history", headers=staff))
        elif args.cmd == "holds":
            show(http.get("/holds", headers=staff))
        elif args.cmd == "erasures":
            show(http.get("/erasure-requests", headers=staff))
        elif args.cmd == "metrics":
            show(http.get("/metrics", headers=staff))
        elif args.cmd in ("approve", "reject"):
            show(http.post(f"/holds/{args.item_id}/{args.cmd}", json={"reviewer": args.who}, headers=staff))
        else:
            show(http.post(f"/erasure-requests/{args.item_id}/approve", json={"reviewer": args.who}, headers=staff))


if __name__ == "__main__":
    main()
