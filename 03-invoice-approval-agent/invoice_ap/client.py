"""Command line for the running API: send invoice emails the way the mail provider would, and act as the AP team.

  python -m invoice_ap.client send --case C03            # send one of the eval emails, signed, and wait for the result
  python -m invoice_ap.client send --file inv.txt --sender a@b.example --subject "Invoice 12"
  python -m invoice_ap.client approvals | holds          # the two work queues
  python -m invoice_ap.client show 3
  python -m invoice_ap.client approve 3 --as U03 [--note "..."]
  python -m invoice_ap.client reject 3 --as U03 --note "..."
  python -m invoice_ap.client release 5 --as U07 --note "called the supplier on the number on file"
  python -m invoice_ap.client pay [--date 2026-12-15]
  python -m invoice_ap.client ledger | metrics
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

import httpx

from . import config
from .signing import sign

CASES = Path(__file__).resolve().parent.parent / "evals" / "invoices.json"
SETTLED = {"approved", "awaiting_approval", "on_hold", "rejected", "paid"}


def out(data) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8000")
    sub = p.add_subparsers(dest="cmd", required=True)
    send = sub.add_parser("send")
    send.add_argument("--case")
    send.add_argument("--file")
    send.add_argument("--sender", default="accounts@supplier.example")
    send.add_argument("--subject", default="Invoice")
    send.add_argument("--event-id")
    send.add_argument("--tamper", action="store_true", help="change the body after signing (should be refused)")
    for name in ("show", "approve", "reject", "release"):
        s = sub.add_parser(name)
        s.add_argument("invoice_id", type=int)
        if name != "show":
            s.add_argument("--as", dest="staff_id", required=True)
            s.add_argument("--note", default="")
    pay = sub.add_parser("pay")
    pay.add_argument("--date", default=config.TODAY.isoformat())
    for name in ("approvals", "holds", "ledger", "metrics"):
        sub.add_parser(name)
    args = p.parse_args()

    staff = {"X-Api-Key": config.STAFF_API_KEY}
    with httpx.Client(base_url=args.url, timeout=30) as http:
        if args.cmd == "send":
            if args.case:
                case = next(c for c in json.loads(CASES.read_text(encoding="utf-8")) if c["id"] == args.case)
                email = {k: case[k] for k in ("event_id", "sender", "subject", "body")}
            else:
                email = {"event_id": args.event_id or f"evt-{uuid.uuid4().hex[:12]}", "sender": args.sender,
                         "subject": args.subject, "body": Path(args.file).read_text(encoding="utf-8")}
            raw = json.dumps(email).encode()
            signature = sign(raw, config.WEBHOOK_SECRET)
            if args.tamper:
                raw = raw.replace(b"Total", b"T0tal", 1)
            r = http.post("/webhooks/invoices", content=raw, headers={"X-Signature": signature,
                                                                      "Content-Type": "application/json"})
            print(f"webhook -> {r.status_code} {r.text}")
            if r.status_code != 202:
                return
            invoice_id = r.json()["invoice_id"]
            for _ in range(120):
                inv = http.get(f"/invoices/{invoice_id}", headers=staff).json()
                if inv["state"] in SETTLED:
                    break
                time.sleep(0.5)
            d = inv.get("decision") or {}
            print(f"invoice #{invoice_id}: {' -> '.join(e['to_state'] for e in inv['events'])}")
            print(f"  supplier {inv['supplier_id']}  {inv['invoice_number']}  {inv['currency']} {inv['total']}"
                  f"  (SGD {inv['amount_sgd']})  PO {inv['po_number']}")
            for reason, detail in zip(d.get("reasons", []), d.get("details", [])):
                print(f"  hold/reject: {reason}: {detail}")
            if inv["approvals_required"]:
                print(f"  needs approval from: {', '.join(inv['approvals_required'])}")
            if inv["journal"]:
                print("  ledger: " + "; ".join(f"{j['account']} {'Dr' if j['debit'] else 'Cr'} {j['debit'] or j['credit']:,.2f}"
                                             for j in inv["journal"]))
            print(f"  model {inv['model']}  {inv['latency_ms']} ms  tokens {inv['tokens']}")
        elif args.cmd == "show":
            out(http.get(f"/invoices/{args.invoice_id}", headers=staff).json())
        elif args.cmd in ("approve", "reject", "release"):
            r = http.post(f"/invoices/{args.invoice_id}/{args.cmd}", headers=staff,
                          json={"staff_id": args.staff_id, "note": args.note})
            print(f"{args.cmd} -> {r.status_code}")
            out(r.json())
        elif args.cmd == "pay":
            out(http.post("/payment-runs", headers=staff, json={"run_date": args.date}).json())
        else:
            path = {"approvals": "/queues/approvals", "holds": "/queues/holds", "ledger": "/ledger/trial-balance",
                    "metrics": "/metrics"}[args.cmd]
            out(http.get(path, headers=staff).json())


if __name__ == "__main__":
    sys.exit(main())
