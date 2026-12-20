"""Command line for the running gateway.

  python -m gateway.client chat "What is 17 + 25?" [--tier fast|balanced] [--confidential] [--cache]
  python -m gateway.client usage                               # this team's spend today (GATEWAY_KEY)
  python -m gateway.client metrics                             # platform view (STAFF_API_KEY)
  python -m gateway.client fault openrouter --error-rate 1     # inject a fault (test environments)
  python -m gateway.client clear-faults
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import httpx

from . import config


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.getenv("GATEWAY_URL", "http://127.0.0.1:8010"))
    p.add_argument("--key", default=os.getenv("GATEWAY_KEY", ""))
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("chat")
    c.add_argument("prompt")
    c.add_argument("--tier", default="fast")
    c.add_argument("--confidential", action="store_true")
    c.add_argument("--cache", action="store_true")
    c.add_argument("--max-tokens", type=int, default=400)
    sub.add_parser("usage")
    sub.add_parser("metrics")
    f = sub.add_parser("fault")
    f.add_argument("provider")
    f.add_argument("--error-rate", type=float, default=1.0)
    f.add_argument("--kind", default="server_error")
    f.add_argument("--retry-after", type=float)
    sub.add_parser("clear-faults")
    args = p.parse_args()

    team = {"Authorization": f"Bearer {args.key}"}
    admin = {"X-API-Key": config.ADMIN_API_KEY}
    with httpx.Client(base_url=args.url, timeout=120) as http:
        if args.cmd == "chat":
            r = http.post("/v1/chat", headers=team, json={
                "tier": args.tier, "confidential": args.confidential, "cache": args.cache, "max_tokens": args.max_tokens,
                "messages": [{"role": "user", "content": args.prompt}]})
            body = r.json()
            if r.status_code != 200:
                print(f"HTTP {r.status_code} {body['error'] if 'error' in body else ''}: {body.get('detail')}")
                for a in body.get("attempts", []):
                    print(f"  tried {a['provider']}/{a['model']}: {a['outcome']}")
                sys.exit(1)
            print(body["text"])
            route = " -> ".join(f"{a['provider']}:{a['outcome']}" for a in body["attempts"]) or "cache"
            print(f"[{body['provider']}/{body['model']}, {route}, {body['latency_ms']} ms, "
                  f"${body['usage']['cost_usd']:.6f}{', cached' if body['cached'] else ''}]")
        elif args.cmd == "usage":
            print(json.dumps(http.get("/v1/usage", headers=team).json(), indent=2))
        elif args.cmd == "metrics":
            print(json.dumps(http.get("/admin/metrics", headers=admin).json(), indent=2))
        elif args.cmd == "fault":
            print(http.put(f"/admin/chaos/{args.provider}", headers=admin, json={
                "error_rate": args.error_rate, "kind": args.kind, "retry_after": args.retry_after}).json())
        else:
            print(http.delete("/admin/chaos", headers=admin).json())


if __name__ == "__main__":
    main()
