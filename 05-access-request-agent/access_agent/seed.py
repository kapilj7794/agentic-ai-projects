"""Builds the demo identity system: people, business systems, roles, conflicting roles and current access.
Fixed seed, so every run (and every eval) starts from the same state.

Run:  python -m access_agent.seed
"""

from __future__ import annotations

import json
import random

from . import config
from .identity import Identity
from .store import Store

D = "meridianfreight.example"

PEOPLE = [
    # id, name, department, title, manager, kind, status, contract end, IT admin, security
    ("E003", "Daniel Ong", "Operations", "Chief Operating Officer", None, "employee", "active", None, 0, 0),
    ("E001", "Helen Park", "Finance", "Chief Financial Officer", "E003", "employee", "active", None, 0, 0),
    ("E002", "Marcus Chen", "Engineering", "Chief Technology Officer", "E003", "employee", "active", None, 0, 0),
    ("E100", "Priya Raman", "Finance", "Finance Manager", "E001", "employee", "active", None, 0, 0),
    ("E101", "Jane Tan", "Finance", "Accountant", "E100", "employee", "active", None, 0, 0),
    ("E102", "Omar Haddad", "Finance", "Accounts Payable Specialist", "E100", "employee", "active", None, 0, 0),
    ("E103", "Lisa Wong", "Finance", "Finance Contractor", "E100", "contractor", "active", "2027-01-31", 0, 0),
    ("E104", "Nina Shah", "Finance", "Financial Analyst", "E100", "employee", "active", None, 0, 0),
    ("E200", "Ken Ito", "Engineering", "Engineering Manager", "E002", "employee", "active", None, 0, 0),
    ("E201", "Dev Patel", "Engineering", "Software Engineer", "E200", "employee", "active", None, 0, 0),
    ("E202", "Sara Kim", "Engineering", "Site Reliability Engineer", "E200", "employee", "active", None, 0, 0),
    ("E300", "Maria Lopez", "Sales", "Sales Manager", "E003", "employee", "active", None, 0, 0),
    ("E301", "Tom Baker", "Sales", "Account Executive", "E300", "employee", "active", None, 0, 0),
    ("E400", "Aisha Noor", "HR", "HR Manager", "E003", "employee", "active", None, 0, 0),
    ("E401", "Ben Carter", "HR", "HR Specialist", "E400", "employee", "active", None, 0, 0),
    ("E500", "Grace Lim", "IT", "Security Lead", "E002", "employee", "active", None, 0, 1),
    ("E501", "Raj Menon", "IT", "IT Administrator", "E500", "employee", "active", None, 1, 0),
    ("E900", "Peter Ng", "Finance", "Accountant", "E100", "employee", "left", None, 0, 0),
]

SYSTEMS = [
    # id, name, what it is for, owner, words people use for it (a request must name the system in one of these)
    ("gl", "General Ledger", "Company accounts: journals, month-end close and financial reports", "E001",
     "general ledger,ledger,journal,month-end,gl"),
    ("payments", "Payments", "Releases supplier and payroll payments from the company's bank accounts", "E001", "payment"),
    ("vendors", "Vendor Master", "Supplier records: names, addresses and bank details", "E100", "vendor,supplier"),
    ("payroll", "Payroll", "Salaries, payslips and payroll runs", "E400", "payroll,salar,payslip"),
    ("hr", "HR Records", "Employee records, contracts and personal data", "E400", "hr record,employee record,personnel"),
    ("crm", "CRM", "Customers, deals and the sales pipeline", "E300", "crm,customer record,deal,pipeline"),
    ("bi", "BI Dashboards", "Company dashboards and reports built from the data warehouse", "E200", "dashboard,bi,report"),
    ("repo", "Source Code", "The company's code repositories", "E200", "repo,source code,code,git"),
    ("cloud", "Production Cloud", "The cloud account that runs the live customer systems", "E200", "cloud,production,prod"),
    ("support", "Support Desk", "Customer support tickets", "E300", "support desk,support,ticket"),
]

ROLES = [
    # id, level, name, what it allows, risk, departments that may hold it
    ("gl.viewer", 1, "Viewer", "See journals and financial reports", "low", "Finance"),
    ("gl.editor", 2, "Editor", "Post and edit journals and run month-end close", "medium", "Finance"),
    ("gl.admin", 3, "Administrator", "Configure the chart of accounts, accounting periods and users", "high", "Finance"),
    ("payments.viewer", 1, "Viewer", "See payment runs and their status", "low", "Finance"),
    ("payments.approver", 2, "Approver", "Approve and release payments", "high", "Finance"),
    ("vendors.viewer", 1, "Viewer", "See supplier records", "low", "Finance,Operations"),
    ("vendors.editor", 2, "Editor", "Create suppliers and change their details, including bank accounts", "medium", "Finance"),
    ("payroll.viewer", 1, "Viewer", "See payroll runs and payslips", "medium", "HR,Finance"),
    ("payroll.editor", 2, "Editor", "Change salaries and run payroll", "high", "HR"),
    ("hr.viewer", 1, "Viewer", "See employee records", "medium", "HR"),
    ("hr.editor", 2, "Editor", "Create and change employee records", "high", "HR"),
    ("crm.user", 1, "User", "Work with customers and deals", "low", "Sales,Support,Finance"),
    ("crm.admin", 2, "Administrator", "Configure pipelines, fields and users", "medium", "Sales"),
    ("bi.viewer", 1, "Viewer", "See dashboards and reports", "low", "Finance,Engineering,Sales,HR,IT,Operations,Support"),
    ("bi.editor", 2, "Editor", "Build and change dashboards", "medium", "Finance,Engineering,Sales"),
    ("repo.read", 1, "Read", "Read code", "low", "Engineering,IT"),
    ("repo.write", 2, "Write", "Push code and open changes", "medium", "Engineering"),
    ("repo.admin", 3, "Administrator", "Manage repositories, branch protection and permissions", "high", "Engineering"),
    ("cloud.read", 1, "Read", "See resources, logs and metrics in production", "medium", "Engineering,IT"),
    ("cloud.admin", 2, "Administrator", "Change or delete anything in production", "high", "Engineering"),
    ("support.agent", 1, "Agent", "Answer customer tickets", "low", "Support,Sales"),
]

CONFLICTS = [
    ("vendors.editor", "payments.approver", "could add a supplier with their own bank account and then pay it"),
    ("payroll.editor", "hr.editor", "could create a fake employee and pay them"),
    ("gl.admin", "payments.approver", "could release a payment and then hide it in the accounts"),
]

GRANTS = {
    "E100": ["gl.editor", "vendors.viewer"], "E101": ["gl.viewer", "bi.viewer", "crm.user"],
    "E102": ["vendors.editor", "gl.viewer"], "E201": ["repo.read", "repo.write"], "E202": ["cloud.read", "repo.read"],
    "E301": ["crm.user"], "E401": ["hr.editor"],
}

BACKGROUND_DEPTS = {"Operations": "E003", "Sales": "E300", "Support": "E300", "Engineering": "E200", "Finance": "E100"}
FIRST = ["Alicia", "Bryan", "Chen", "Divya", "Eric", "Farid", "Gwen", "Hiro", "Ines", "Jun", "Kamal", "Leah", "Mateo",
         "Noor", "Oscar", "Pooja", "Quinn", "Rosa", "Samir", "Tanya"]
LAST = ["Abdullah", "Brooks", "Cruz", "Dass", "Elias", "Fong", "Gomez", "Hale", "Iyer", "Joshi", "Koh", "Lau"]


def email(name: str) -> str:
    return name.lower().replace(" ", ".") + "@" + D


def build(identity: Identity, store: Store | None = None, background: int = 20, seed: int = 42) -> None:
    identity.init()
    rng = random.Random(seed)
    people = [dict(id=p[0], name=p[1], email=email(p[1]), department=p[2], title=p[3], manager_id=p[4], kind=p[5],
                   status=p[6], contract_end=p[7], is_it_admin=p[8], is_security=p[9]) for p in PEOPLE]
    used = {p["name"] for p in people}
    n = 600
    while len(people) < len(PEOPLE) + background:
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        if name in used:
            continue
        used.add(name)
        dept = rng.choice(sorted(BACKGROUND_DEPTS))
        people.append(dict(id=f"E{n}", name=name, email=email(name), department=dept, title=f"{dept} Associate",
                           manager_id=BACKGROUND_DEPTS[dept], kind="employee", status="active", contract_end=None,
                           is_it_admin=0, is_security=0))
        n += 1
    identity.insert("people", people)
    identity.insert("systems", [dict(id=s[0], name=s[1], description=s[2], owner_id=s[3], aliases=s[4]) for s in SYSTEMS])
    identity.insert("roles", [dict(id=r[0], system_id=r[0].split(".")[0], level=r[1], name=r[2], description=r[3],
                                   risk=r[4], departments=r[5]) for r in ROLES])
    identity.insert("conflicts", [dict(role_a=a, role_b=b, why=w) for a, b, w in CONFLICTS])
    granted = f"{config.TODAY.isoformat()}T00:00:00+00:00"
    identity.insert("grants", [dict(person_id=pid, role_id=rid, granted_at=granted, expires_on="2027-06-30",
                                    request_ref=f"initial-{pid}-{rid}") for pid, rids in GRANTS.items() for rid in rids])
    if store is not None:
        store.init()


def main() -> None:
    for path in (config.IDENTITY_DB, config.REQUESTS_DB):
        for suffix in ("", "-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
    identity = Identity(config.IDENTITY_DB, config.TODAY)
    build(identity, Store(config.REQUESTS_DB))
    with identity._db() as conn:
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("people", "systems", "roles", "conflicts", "grants")}
    print(f"Built {config.IDENTITY_DB} and {config.REQUESTS_DB}")
    print(json.dumps(counts, indent=2))


if __name__ == "__main__":
    main()
