"""Synthetic CRM and billing data: five client companies of Harbourline Systems and the people who talk to support.

Everything here comes from the systems of record, so it is stored with origin 'system', the most trusted source.
"""

from __future__ import annotations

from datetime import datetime

from .store import Store

START = datetime(2026, 9, 1, 9, 0)

ACCOUNTS = [
    # id, name, plan, modules, renewal, SLA
    ("A1", "Kopi Lane F&B Pte Ltd", "Growth", "POS, Kitchen Display, Inventory", "2027-03-31", "8-hour response"),
    ("A2", "Bloom & Stem Florists", "Starter", "POS, Online Store", "2027-06-30", "next business day"),
    ("A3", "Sentosa Outdoor Gear Pte Ltd", "Enterprise", "POS, Inventory, Online Store, Loyalty", "2027-02-28", "4-hour response"),
    ("A4", "Tiong Bahru Bakehouse", "Growth", "POS, Inventory", "2027-05-31", "8-hour response"),
    ("A5", "Marina Wellness Studio", "Starter", "POS, Class Booking", "2027-01-31", "next business day"),
]

CONTACTS = [
    # id, name, account, CRM job title, agreed to personalised memory, agreed to marketing
    ("C101", "Mei Ling Tan", "A1", "Operations Manager", True, True),
    ("C102", "Arjun Nair", "A1", "Finance Lead", True, False),
    ("C201", "Nur Aisyah Salleh", "A2", "Owner", True, True),
    ("C301", "Daniel Koh", "A3", "IT Manager", True, False),
    ("C302", "Grace Lim", "A3", "Procurement Manager", True, True),
    ("C401", "Hafiz Rahman", "A4", "Owner", False, False),
    ("C501", "Ong Siew Ping", "A5", "Studio Manager", True, True),
]


def build(store: Store) -> None:
    with store.transaction():
        for aid, name, plan, modules, renewal, sla in ACCOUNTS:
            store.add_account(aid, name, START)
            for predicate, value in (("plan_tier", plan), ("licensed_modules", modules), ("renewal_date", renewal),
                                     ("sla", sla)):
                fid = store.add_fact(aid, predicate, value, "system", START, None)
                store.add_evidence(fid, None, None, "billing system", None, "stated", START)
        for cid, name, aid, title, personalisation, marketing in CONTACTS:
            store.add_contact(cid, name, aid, START, personalisation=personalisation, marketing=marketing)
            fid = store.add_fact(cid, "role", title, "system", START, None)
            store.add_evidence(fid, None, None, "CRM", None, "stated", START)


if __name__ == "__main__":
    import sys

    from . import config

    if config.DB_PATH.exists() and "--reset" not in sys.argv:
        sys.exit(f"{config.DB_PATH} exists; pass --reset to rebuild it")
    for suffix in ("", "-wal", "-shm"):
        p = config.DB_PATH.with_name(config.DB_PATH.name + suffix)
        if p.exists():
            p.unlink()
    build(Store(config.DB_PATH))
    print(f"seeded {config.DB_PATH}: {len(ACCOUNTS)} companies, {len(CONTACTS)} people")
