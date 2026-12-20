"""Command line: process meetings, resolve held items, sync to the task API.

  python -m meeting_tasks.cli process --case M1            # an eval meeting (or --file notes.txt --date 2026-12-08)
  python -m meeting_tasks.cli items
  python -m meeting_tasks.cli assign M1 3 ou_101           # the organiser resolves a held item
  python -m meeting_tasks.cli sync [--api http://127.0.0.1:8020]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import date
from pathlib import Path

from .core import Extractor, Store
from .lark_client import LarkTasks

ROOT = Path(__file__).resolve().parent.parent
DB = Path(os.getenv("TASKS_DB", str(ROOT / "data" / "tasks.db")))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("process")
    pr.add_argument("--case")
    pr.add_argument("--file")
    pr.add_argument("--date", default="2026-12-08")
    sub.add_parser("items")
    a = sub.add_parser("assign")
    a.add_argument("meeting_id")
    a.add_argument("n", type=int)
    a.add_argument("owner_id")
    s = sub.add_parser("sync")
    s.add_argument("--api", default=os.getenv("LARK_API", "http://127.0.0.1:8020"))
    args = p.parse_args()
    store = Store(DB)

    if args.cmd == "process":
        if args.case:
            m = next(m for m in json.loads((ROOT / "evals" / "meetings.json").read_text(encoding="utf-8")) if m["id"] == args.case)
            mid, title, when, text = m["id"], m["title"], date.fromisoformat(m["date"]), m["transcript"]
        else:
            mid, title, when, text = Path(args.file).stem, Path(args.file).stem, date.fromisoformat(args.date), Path(args.file).read_text(encoding="utf-8")
        notes, usage = asyncio.run(Extractor()(text, when))
        print(f"decisions: {notes.decisions}")
        for i in store.add_meeting(mid, title, when, notes, usage):
            print(f"  #{i['n']} [{i['status']}] {i['task']} -> {i['owner_id'] or i['owner_as_said']} by {i['due_date']}"
                  + (f"  ({i['problem']})" if i["problem"] else ""))
        print(f"  {usage['latency_ms']} ms, {usage['input_tokens']}+{usage['output_tokens']} tokens")
    elif args.cmd == "items":
        for i in store.items():
            print(f"{i['meeting_id']} #{i['n']} [{i['status']}] {i['task']} -> {i['owner_id']} {i['due_date'] or ''} {i['task_guid'] or ''}")
    elif args.cmd == "assign":
        store.assign(args.meeting_id, args.n, args.owner_id, None)
        print("assigned")
    else:
        async def go():
            lark = LarkTasks(args.api, os.getenv("LARK_APP_ID", "cli_demo"), os.getenv("LARK_APP_SECRET", "demo-secret"))
            result = await store.sync(lark)
            total = len(await lark.list_tasks())
            await lark.close()
            return result, lark.stats, total
        result, stats, total = asyncio.run(go())
        print(f"sync: {result}  client: {stats}  tasks in the API now: {total}")


if __name__ == "__main__":
    main()
