"""Command line for the running API.

  python -m ask_data.client ask "What was revenue last month by channel?" [--user ops.manager]
  python -m ask_data.client show 3
  python -m ask_data.client metrics
"""

from __future__ import annotations

import argparse
import json

import httpx

from . import config


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8000")
    sub = p.add_subparsers(dest="cmd", required=True)
    ask = sub.add_parser("ask")
    ask.add_argument("question")
    ask.add_argument("--user", default="ops.manager")
    sub.add_parser("show").add_argument("question_id", type=int)
    sub.add_parser("metrics")
    args = p.parse_args()

    headers = {"X-Api-Key": config.STAFF_API_KEY}
    with httpx.Client(base_url=args.url, timeout=120, headers=headers) as http:
        if args.cmd == "ask":
            r = http.post("/ask", json={"user_id": args.user, "question": args.question})
            if r.status_code != 200:
                print(f"-> {r.status_code} {r.text}")
                return
            a = r.json()
            print(a["answer"])
            for q in a["queries_tried"]:
                print(f"\n  {'ran' if q['ok'] else 'REFUSED'}: {' '.join(q['sql'].split())}")
                if not q["ok"]:
                    print(f"    guard: {q['error']}")
            if a["rows"]:
                print(f"\n  result ({a['row_count']} rows): {a['columns']}")
                for row in a["rows"][:10]:
                    print(f"    {row}")
            print(f"\n  #{a['id']}  {a['turns']} turns  {a['latency_ms']} ms  ${a['cost_usd']}")
        elif args.cmd == "show":
            print(json.dumps(http.get(f"/questions/{args.question_id}").json(), indent=2, default=str))
        else:
            print(json.dumps(http.get("/metrics").json(), indent=2))


if __name__ == "__main__":
    main()
