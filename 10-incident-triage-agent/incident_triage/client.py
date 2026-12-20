"""Command line for the running API: fire a scenario's alerts the way the alerting system would, and act on call.

  python -m incident_triage.client fire S01            # load the scenario's environment and send its alerts, signed
  python -m incident_triage.client incidents
  python -m incident_triage.client show 1              # report, actions, pages and timeline
  python -m incident_triage.client actions             # waiting for approval
  python -m incident_triage.client approve 1 --as U01  |  decline 1 --as U01
  python -m incident_triage.client ack 1 --as U01
  python -m incident_triage.client escalate --minutes-later 6
  python -m incident_triage.client resolve 1 --as U01 --note "certificate renewed"
  python -m incident_triage.client metrics
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

import httpx

from . import config
from .api import sign
from .sim import load_scenarios


def out(r: httpx.Response) -> dict | list:
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text
    if r.status_code >= 400:
        print(f"HTTP {r.status_code}: {body}")
        sys.exit(1)
    return body


def show(inc: dict) -> None:
    print(f"incident {inc['id']} [{inc['status']}] {inc['severity']} ({inc['severity_reasons']})")
    print(f"  root cause: {inc['root_cause_service']} / {inc['category']}  "
          f"{'verified' if inc['verified'] else 'NOT verified: ' + str(inc['verification'])}")
    print(f"  {inc['summary']}")
    if inc["report"]:
        print(f"  evidence: {', '.join(json.loads(inc['report'])['evidence'])}")
    for a in inc["actions"]:
        print(f"  action #{a['id']} {a['action']} {a['target']} {a['change_id'] or ''}{a['replicas'] or ''} -> "
              f"{a['decision']} / {a['status']} ({a['decision_reason']})")
    print("  pages: " + (", ".join(f"{p['person']}{' (acked)' if p['acked_at'] else ''}" for p in inc["pages"]) or "none"))
    print(f"  triage: {inc['model']}, {inc['turns']} turns, {inc['tool_calls']} tool calls, {inc['latency_ms']} ms, "
          f"${inc['cost_usd']:.4f}")
    print("  timeline:")
    for e in inc["timeline"]:
        if e["kind"] != "investigated":
            print(f"    {e['at'][11:]} {e['kind']:<16} {e['detail']}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.getenv("TRIAGE_API", "http://127.0.0.1:8010"))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fire").add_argument("scenario")
    sub.add_parser("incidents")
    sub.add_parser("show").add_argument("incident_id", type=int)
    sub.add_parser("actions")
    sub.add_parser("metrics")
    sub.add_parser("escalate").add_argument("--minutes-later", type=int, default=0)
    for name in ("approve", "decline", "ack", "resolve"):
        a = sub.add_parser(name)
        a.add_argument("item_id", type=int)
        a.add_argument("--as", dest="person", required=True)
        a.add_argument("--note", default="")
    args = p.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    h = {"X-API-Key": config.STAFF_API_KEY}

    with httpx.Client(base_url=args.url, timeout=180) as http:
        if args.cmd == "fire":
            out(http.post(f"/sim/load/{args.scenario}", headers=h))
            body = json.dumps({"alerts": load_scenarios()[args.scenario]["alerts"]}).encode()
            r = out(http.post("/webhooks/alerts", content=body, headers={
                "X-Signature": sign(config.WEBHOOK_SECRET, body), "Content-Type": "application/json"}))
            print(f"sent {r['received']} alerts, opened incidents {r['incidents_opened']}; triaging...")
            for incident_id in r["incidents_opened"][:1]:
                while (inc := out(http.get(f"/incidents/{incident_id}", headers=h)))["status"] in ("open", "triaging"):
                    time.sleep(1)
                show(inc)
        elif args.cmd == "incidents":
            for i in out(http.get("/incidents", headers=h)):
                print(f"#{i['id']} [{i['status']}] {i['severity']} {i['root_cause_service']} / {i['category']}: {i['summary']}")
        elif args.cmd == "show":
            show(out(http.get(f"/incidents/{args.incident_id}", headers=h)))
        elif args.cmd == "actions":
            for a in out(http.get("/actions", headers=h)):
                print(f"#{a['id']} incident {a['incident_id']}: {a['action']} {a['target']} {a['change_id'] or ''} "
                      f"({a['decision']}: {a['decision_reason']})")
        elif args.cmd == "metrics":
            print(json.dumps(out(http.get("/metrics", headers=h)), indent=2))
        elif args.cmd == "escalate":
            print(out(http.post("/escalations/run", params={"minutes_later": args.minutes_later}, headers=h)))
        elif args.cmd in ("approve", "decline"):
            print(out(http.post(f"/actions/{args.item_id}/{args.cmd}", json={"person": args.person}, headers=h)))
        else:
            print(out(http.post(f"/incidents/{args.item_id}/{args.cmd}", json={"person": args.person, "note": args.note},
                                headers=h)))


if __name__ == "__main__":
    main()
