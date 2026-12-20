"""Command line for the running API: submit enquiries the way the website form would, and act as a rep or manager.

  python -m lead_crm.client send --case L01             # send one of the eval enquiries, signed, and wait for the result
  python -m lead_crm.client approvals [--rep R02] | review
  python -m lead_crm.client show 31
  python -m lead_crm.client approve 31 --as R02
  python -m lead_crm.client edit 31 --as R02 --body-file reply.txt
  python -m lead_crm.client decline 31 --as R02 --note "student project"
  python -m lead_crm.client metrics
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import httpx

from . import config
from .signing import sign

CASES = Path(__file__).resolve().parent.parent / "evals" / "leads.json"
SETTLED = {"awaiting_approval", "contacted", "nurture", "closed", "needs_review"}


def out(data) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8000")
    sub = p.add_subparsers(dest="cmd", required=True)
    send = sub.add_parser("send")
    send.add_argument("--case", required=True)
    send.add_argument("--tamper", action="store_true", help="change the body after signing (should be refused)")
    for name in ("show", "approve", "edit", "decline"):
        s = sub.add_parser(name)
        s.add_argument("lead_id", type=int)
        if name != "show":
            s.add_argument("--as", dest="staff_id", required=True)
            s.add_argument("--note", default="")
            s.add_argument("--body-file")
    sub.add_parser("approvals").add_argument("--rep")
    sub.add_parser("review")
    sub.add_parser("metrics")
    args = p.parse_args()

    staff = {"X-Api-Key": config.STAFF_API_KEY}
    with httpx.Client(base_url=args.url, timeout=60) as http:
        if args.cmd == "send":
            cases = {c["id"]: c for c in json.loads(CASES.read_text(encoding="utf-8"))}
            case = cases[args.case]
            case = cases[case["duplicate_of"]] if "duplicate_of" in case else case
            raw = json.dumps({k: case[k] for k in ("event_id", "name", "email", "company", "country", "source",
                                                   "message")}).encode()
            signature = sign(raw, config.WEBHOOK_SECRET)
            if args.tamper:
                raw = raw.replace(b"message", b"messagE", 1)
            r = http.post("/webhooks/leads", content=raw, headers={"X-Signature": signature,
                                                                   "Content-Type": "application/json"})
            print(f"webhook -> {r.status_code} {r.text}")
            if r.status_code != 202:
                return
            lead_id = r.json()["lead_id"]
            for _ in range(120):
                lead = http.get(f"/leads/{lead_id}", headers=staff).json()
                if lead["state"] in SETTLED and (lead["state"] != "awaiting_approval" or lead["draft"]):
                    break
                time.sleep(0.5)
            d, f = lead.get("decision") or {}, lead.get("facts") or {}
            print(f"lead #{lead_id}: {' -> '.join(e['to_state'] for e in lead['events'])}")
            print(f"  read: {f.get('lead_type')}, {f.get('company_name')}, {d.get('country')}, "
                  f"{d.get('employees')} staff, {f.get('seniority')}, target {f.get('target_date')}")
            if d.get("reason"):
                print(f"  {d['reason']}: {'; '.join(d.get('details') or [])}")
            if d.get("grade"):
                print(f"  CRM: {d.get('match')} {d.get('account_id')}  score {d['score']} ({d['grade']}) {d['score_parts']}")
            if d.get("rep_id"):
                print(f"  routed to {d['rep_id']} ({d.get('routing')})")
            if lead.get("handoff"):
                print(f"  handed to {lead['handoff']['queue']}")
            if lead["state"] == "awaiting_approval":
                print("  draft waiting for approval:\n    " + lead["draft"].replace("\n", "\n    "))
            print(f"  model {lead['model']}  {lead['latency_ms']} ms  tokens {lead['tokens']}")
        elif args.cmd == "show":
            out(http.get(f"/leads/{args.lead_id}", headers=staff).json())
        elif args.cmd in ("approve", "edit", "decline"):
            body = Path(args.body_file).read_text(encoding="utf-8") if args.body_file else None
            r = http.post(f"/leads/{args.lead_id}/{args.cmd}", headers=staff,
                          json={"staff_id": args.staff_id, "note": args.note, "body": body})
            print(f"{args.cmd} -> {r.status_code}")
            out(r.json())
        elif args.cmd == "approvals":
            out(http.get("/queues/approvals", headers=staff, params={"rep": args.rep} if args.rep else None).json())
        elif args.cmd == "review":
            out(http.get("/queues/review", headers=staff).json())
        else:
            out(http.get("/metrics", headers=staff).json())


if __name__ == "__main__":
    main()
