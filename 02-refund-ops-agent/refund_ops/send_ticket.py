"""Send a signed customer email to the running API, the way an email provider's webhook would, and show the result.

  python -m refund_ops.send_ticket --case T03          # one of the labelled eval emails
  python -m refund_ops.send_ticket --from aisha.rahman@example.com --subject "Cracked lid" --body "..."
"""

from __future__ import annotations

import argparse
import json
import time
import uuid

import httpx

from . import config
from .api import sign
from .models import SETTLED_STATES


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--case", help="id of an email in evals/tickets.json, e.g. T03")
    parser.add_argument("--from", dest="from_email")
    parser.add_argument("--subject", default="")
    parser.add_argument("--body")
    parser.add_argument("--event-id", help="reuse an event id to see duplicate handling")
    args = parser.parse_args()

    if args.case:
        cases = json.loads((config.PROJECT_DIR / "evals" / "tickets.json").read_text(encoding="utf-8"))
        case = next(c for c in cases if c["id"] == args.case.upper())
        event = {k: case[k] for k in ("from_email", "subject", "body")}
    elif args.from_email and args.body:
        event = {"from_email": args.from_email, "subject": args.subject, "body": args.body}
    else:
        parser.error("give --case, or --from and --body")
    event["event_id"] = args.event_id or f"evt-{uuid.uuid4().hex[:12]}"

    body = json.dumps(event).encode()
    r = httpx.post(f"{args.url}/webhooks/tickets", content=body,
                   headers={"X-Signature": sign(body, config.WEBHOOK_SECRET), "Content-Type": "application/json"})
    is_json = r.headers.get("content-type", "").startswith("application/json")
    print(f"POST /webhooks/tickets -> {r.status_code} {r.json() if is_json else r.text[:200]}")
    if r.status_code != 202:
        if not is_json:
            print(f"That reply did not come from this API. Is it running at {args.url}?")
        return

    ticket_id = r.json()["ticket_id"]
    staff = {"X-Api-Key": config.STAFF_API_KEY}
    for _ in range(60):
        detail = httpx.get(f"{args.url}/tickets/{ticket_id}", headers=staff).json()
        if detail["ticket"]["state"] in SETTLED_STATES:
            break
        time.sleep(1)
    t = detail["ticket"]
    path = " -> ".join(e["to_state"] for e in detail["events"])
    print(f"\nTicket {ticket_id}: {path}")
    if t["decision"]:
        d = t["decision"]
        print(f"Decision: {d['action']} ({d['reason']})" + (f", needs approval: {d['approval_reason']}"
                                                          if d["needs_approval"] else ""))
    print(f"Refunds paid: {[(x['sku'], x['amount']) for x in detail['refunds']] or 'none'}")
    print(f"Took {t['latency_ms']} ms, {t['llm_requests']} model calls, {t['input_tokens'] + t['output_tokens']} tokens")
    print(f"\nReply to customer:\n{t['reply']}")


if __name__ == "__main__":
    main()
