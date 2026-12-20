"""Command line for the running API: send chat requests the way the chat platform would, and act as approvers and IT.

  python -m access_agent.client send --case R11               # send one of the eval requests, signed, and wait
  python -m access_agent.client send --sender dev.patel@meridianfreight.example --text "I need to read the repos"
  python -m access_agent.client approvals [--approver E200]
  python -m access_agent.client approve 11 --as E200
  python -m access_agent.client reject 11 --as E200 --note "use the runbook instead"
  python -m access_agent.client access E202
  python -m access_agent.client expire --as-of 2026-12-18
  python -m access_agent.client show 11 | metrics
"""

from __future__ import annotations

import argparse
import json
import time
import uuid
from pathlib import Path

import httpx

from . import config
from .signing import sign

CASES = Path(__file__).resolve().parent.parent / "evals" / "requests.json"
SETTLED = {"needs_info", "awaiting_approval", "provisioned", "revoked", "no_change", "rejected", "needs_review"}


def out(data) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8000")
    sub = p.add_subparsers(dest="cmd", required=True)
    send = sub.add_parser("send")
    send.add_argument("--case")
    send.add_argument("--sender")
    send.add_argument("--text")
    send.add_argument("--tamper", action="store_true", help="change the text after signing (should be refused)")
    for name in ("approve", "reject"):
        s = sub.add_parser(name)
        s.add_argument("request_id", type=int)
        s.add_argument("--as", dest="approver_id", required=True)
        s.add_argument("--note", default="")
    sub.add_parser("show").add_argument("request_id", type=int)
    sub.add_parser("approvals").add_argument("--approver")
    sub.add_parser("access").add_argument("person_id")
    sub.add_parser("expire").add_argument("--as-of", default=config.TODAY.isoformat())
    sub.add_parser("metrics")
    args = p.parse_args()

    staff = {"X-Api-Key": config.STAFF_API_KEY}
    with httpx.Client(base_url=args.url, timeout=60) as http:
        if args.cmd == "send":
            if args.case:
                cases = {c["id"]: c for c in json.loads(CASES.read_text(encoding="utf-8"))}
                case = cases[cases[args.case].get("duplicate_of", args.case)]
                msg = {"event_id": f"evt-{case['id'].lower()}", "sender": case["sender"], "text": case["text"]}
            else:
                msg = {"event_id": f"evt-{uuid.uuid4().hex[:12]}", "sender": args.sender, "text": args.text}
            raw = json.dumps(msg).encode()
            signature = sign(raw, config.WEBHOOK_SECRET)
            if args.tamper:
                raw = raw.replace(b"text", b"texT", 1)
            r = http.post("/webhooks/requests", content=raw, headers={"X-Signature": signature,
                                                                      "Content-Type": "application/json"})
            print(f"webhook -> {r.status_code} {r.text}")
            if r.status_code != 202:
                return
            rid = r.json()["request_id"]
            for _ in range(240):
                req = http.get(f"/requests/{rid}", headers=staff).json()
                if req["state"] in SETTLED:
                    break
                time.sleep(0.5)
            d, plan = req.get("decision") or {}, req.get("plan") or {}
            print(f"request #{rid}: {' -> '.join(e['to_state'] for e in req['events'])}")
            if plan:
                print(f"  agent plan: {plan['action']} {plan['role_ids']} for {plan['target_person_id']}"
                      f"{' signals ' + str(plan['signals']) if plan['signals'] else ''}"
                      f"  ({req['tool_calls']} tool calls, {req['latency_ms']} ms)")
            for reason, detail in zip(d.get("reasons", []), d.get("details", []) or [""] * 9):
                print(f"  {reason}: {detail}")
            if d.get("question"):
                print(f"  question for the requester: {d['question']}")
            for g in d.get("grants", []):
                print(f"  {g['role_id']} ({g['risk']} risk) for {g['days']} days, until {g['expires_on']}")
            if d.get("approvers") and req["state"] == "awaiting_approval":
                print("  waiting for: " + ", ".join(f"{a['person_id']} ({a['why']})" for a in d["approvers"]))
        elif args.cmd in ("approve", "reject"):
            r = http.post(f"/requests/{args.request_id}/{args.cmd}", headers=staff,
                          json={"approver_id": args.approver_id, "note": args.note})
            print(f"{args.cmd} -> {r.status_code}")
            out(r.json())
        elif args.cmd == "show":
            out(http.get(f"/requests/{args.request_id}", headers=staff).json())
        elif args.cmd == "approvals":
            out(http.get("/queues/approvals", headers=staff, params={"approver": args.approver} if args.approver else None).json())
        elif args.cmd == "access":
            out(http.get(f"/people/{args.person_id}/access", headers=staff).json())
        elif args.cmd == "expire":
            out(http.post("/jobs/expire", headers=staff, json={"as_of": args.as_of}).json())
        else:
            out(http.get("/metrics", headers=staff).json())


if __name__ == "__main__":
    main()
