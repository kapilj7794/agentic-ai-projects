"""Builds the demo CRM: sales reps and their territories, accounts, contacts, competitors and open leads.
Fixed seed, so every run (and every eval) starts from the same CRM.

Run:  python -m lead_crm.seed
"""

from __future__ import annotations

import json
import random

from . import config
from .store import Store

REPS = [
    # id, name, team, role, capacity (open leads), on leave
    ("R01", "Daniel Tan", "SG-MY", "rep", 15, 0),
    ("R02", "Priya Menon", "SG-MY", "rep", 15, 0),
    ("R03", "Budi Santoso", "SEA", "rep", 15, 0),
    ("R04", "Linh Nguyen", "SEA", "rep", 15, 1),
    ("R05", "Olivia Hart", "ANZ", "rep", 15, 0),
    ("R06", "Marcus Lee", "ENT", "rep", 15, 0),
    ("M01", "Sarah Ong", "ALL", "manager", 0, 0),
]

# Accounts the eval enquiries refer to: id, name, domain, country, employees, status, owner
ACCOUNTS = [
    ("A0001", "Harbourline Distribution Pte Ltd", "harbourline.example", "SG", 300, "customer", "R01"),
    ("A0002", "Mekong Fresh Foods Co.", "mekongfresh.example", "VN", 450, "prospect", "R04"),
    ("A0003", "Orchard Lane Retail Pte Ltd", "orchardlane.example", "SG", 1400, "customer", "R02"),
    ("A0004", "Kinabalu Hardware Sdn Bhd", "kinabaluhw.example", "MY", 90, "prospect", None),
    ("A0005", "Southern Cross Pharma Pty Ltd", "scpharma.example", "AU", 220, "prospect", "R05"),
    ("A0006", "PT Batik Living Indonesia", "batikliving.example", "ID", 75, "customer", "R03"),
]

CONTACTS = [
    ("C0001", "A0001", "Wei Ling Koh", "weiling.koh@harbourline.example", "vp_director"),
    ("C0002", "A0006", "Andi Wijaya", "andi.wijaya@batikliving.example", "manager"),
    ("C0003", "A0004", "Farah Aziz", "farah@kinabaluhw.example", "manager"),
    ("C0004", "A0005", "Grace Liu", "grace.liu@scpharma.example", "manager"),
]

COMPETITORS = [("stockwise.example", "StockWise"), ("wareflow.example", "WareFlow")]

# Leads already open before the eval: (email, name, country, rep, days before today)
OPEN_LEADS = [("tom.reyes@pinoyparts.example", "Tom Reyes", "PH", "R03", 3)]
BACKGROUND_LOAD = {"R01": 6, "R02": 4, "R03": 5, "R05": 5, "R06": 7}

WORDS = ["Pacific", "Lotus", "Summit", "Coral", "Golden", "Eastern", "Bright", "Island", "Metro", "Prime", "Unity",
         "Jade", "Harbour", "Sunrise", "Evergreen", "Silver", "Monsoon", "Garuda", "Kopi", "Banyan"]
TRADES = ["Logistics", "Foods", "Retail", "Supplies", "Trading", "Pharma", "Electronics", "Apparel", "Packaging", "Motors"]
SUFFIX = {"SG": "Pte Ltd", "MY": "Sdn Bhd", "ID": "PT", "TH": "Co., Ltd.", "VN": "JSC", "PH": "Inc.", "AU": "Pty Ltd",
          "NZ": "Limited"}
OWNER = {"SG": "R01", "MY": "R02", "ID": "R03", "TH": "R03", "VN": "R03", "PH": "R03", "AU": "R05", "NZ": "R05"}


def build(store: Store, background_accounts: int = 40, seed: int = 42) -> None:
    store.init()
    store.insert("reps", [dict(id=r[0], name=r[1], team=r[2], role=r[3], capacity=r[4], on_leave=r[5],
                               email=r[1].lower().replace(" ", ".") + "@tideline.example") for r in REPS])
    created = f"{config.TODAY.isoformat()}T00:00:00+00:00"
    accounts = [dict(id=a[0], name=a[1], domain=a[2], country=a[3], employees=a[4], status=a[5], owner_id=a[6],
                     created_at=created) for a in ACCOUNTS]
    rng = random.Random(seed)
    names = set()
    while len(names) < background_accounts:
        names.add(f"{rng.choice(WORDS)} {rng.choice(TRADES)}")
    for n, name in enumerate(sorted(names), start=len(ACCOUNTS) + 1):
        country = rng.choice(sorted(SUFFIX))
        full = f"PT {name}" if country == "ID" else f"{name} {SUFFIX[country]}"
        employees = rng.choice([25, 60, 120, 250, 400, 800, 1500])
        accounts.append(dict(id=f"A{n:04d}", name=full, domain=name.lower().replace(" ", "") + ".example",
                             country=country, employees=employees, status=rng.choice(["prospect", "prospect", "customer"]),
                             owner_id="R06" if employees >= config.ENTERPRISE_EMPLOYEES else OWNER[country],
                             created_at=created))
    store.insert("accounts", accounts)
    contacts = [dict(id=c[0], account_id=c[1], name=c[2], email=c[3], seniority=c[4], created_at=created) for c in CONTACTS]
    for n, acct in enumerate(accounts[len(ACCOUNTS):], start=len(CONTACTS) + 1):
        contacts.append(dict(id=f"C{n:04d}", account_id=acct["id"], name=f"Contact {n}",
                             email=f"contact{n}@{acct['domain']}", seniority=rng.choice(["manager", "vp_director"]),
                             created_at=created))
    store.insert("contacts", contacts)
    store.insert("competitors", [dict(domain=d, name=n) for d, n in COMPETITORS])

    leads, k = [], 0
    for email, name, country, rep, ago in OPEN_LEADS:
        k += 1
        when = f"{config.TODAY.fromordinal(config.TODAY.toordinal() - ago).isoformat()}T09:00:00+00:00"
        leads.append(_open_lead(k, name, email, country, rep, when))
    for rep, count in BACKGROUND_LOAD.items():
        for _ in range(count):
            k += 1
            when = f"{config.TODAY.fromordinal(config.TODAY.toordinal() - rng.randint(5, 25)).isoformat()}T09:00:00+00:00"
            leads.append(_open_lead(k, f"Earlier lead {k}", f"earlier{k}@example.com", "SG", rep, when))
    store.insert("leads", leads)


def _open_lead(k: int, name: str, email: str, country: str, rep: str, when: str) -> dict:
    return dict(event_id=f"seed-{k}", name=name, email=email, company="", country=country, source="website_demo",
                message="(earlier enquiry)", state="contacted", rep_id=rep, received_at=when, updated_at=when)


def main() -> None:
    for path in (config.DB_PATH, config.CHECKPOINT_DB):
        for suffix in ("", "-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
    store = Store(config.DB_PATH)
    build(store)
    with store._db() as conn:
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("reps", "accounts", "contacts", "competitors", "leads")}
    print(f"Built {config.DB_PATH}")
    print(json.dumps(counts, indent=2))


if __name__ == "__main__":
    main()
