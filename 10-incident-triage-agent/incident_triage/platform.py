"""The platform being run: services and what they depend on, the teams that own them, who is on call, and the
remediation actions anyone (person or agent) may take. Synthetic: a food delivery marketplace in Singapore."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Service:
    name: str
    team: str
    customer_facing: bool
    stateful: bool = False
    external: bool = False
    depends_on: tuple[str, ...] = ()
    max_replicas: int = 0                 # 0: cannot be scaled out by an action
    replicas: int = 0                     # running now
    flags: tuple[str, ...] = ()           # feature flags this service owns
    runbook: str = ""


SERVICES: dict[str, Service] = {s.name: s for s in [
    Service("web-app", "web", True, depends_on=("api-gateway",), max_replicas=40, replicas=20,
            runbook="Customer web and mobile front end. Errors here usually come from the API gateway."),
    Service("api-gateway", "platform", True, depends_on=("orders", "search", "restaurants", "riders", "payments"),
            max_replicas=30, replicas=15, runbook="Routes /v2/* to services. Route table changes are config changes (C-*). "
                                     "5xx here: check which upstream fails before touching the gateway."),
    Service("orders", "checkout", True, depends_on=("payments", "restaurants", "postgres-orders", "kafka"),
            max_replicas=24, replicas=12, flags=("promo_engine_v2",),
            runbook="Order placement. A bad deploy is rolled back with the previous image; scale out for traffic, "
                    "never restart during lunch or dinner peaks unless the pods are wedged."),
    Service("payments", "checkout", True, depends_on=("postgres-payments", "payhub"), max_replicas=16, replicas=6,
            runbook="Card payments through PayHub. If PayHub itself fails, fail over to the backup acquirer "
                    "(incident commander approval). Restarting payments does not fix provider outages."),
    Service("restaurants", "discovery", True, depends_on=("postgres-catalog",), max_replicas=12, replicas=6,
            flags=("menu_import_v2",), runbook="Menus and opening hours. Bad menu data: disable the import flag "
                                               "and ask the catalogue team to repair records."),
    Service("search", "discovery", True, depends_on=("elasticsearch",), max_replicas=20, replicas=12,
            runbook="Restaurant and dish search. Latency usually follows Elasticsearch health."),
    Service("riders", "logistics", True, depends_on=("redis-dispatch", "maps-provider"), max_replicas=16, replicas=8,
            flags=("live_traffic_eta",), runbook="Rider dispatch and ETAs. If the maps provider degrades, "
                                                  "disable live_traffic_eta to fall back to static ETAs."),
    Service("notifications", "growth", False, depends_on=("kafka", "sms-provider"), max_replicas=10, replicas=4,
            flags=("sms_marketing_blast",), runbook="Push and SMS. SMS throttling from the provider usually "
                                                    "means a marketing blast is competing with order texts."),
    Service("postgres-orders", "platform", False, stateful=True, runbook="Primary orders database. Long "
            "migrations hold locks; roll the migration back (incident commander) rather than restarting."),
    Service("postgres-payments", "platform", False, stateful=True, runbook="Payments database."),
    Service("postgres-catalog", "platform", False, stateful=True, runbook="Menu catalogue database."),
    Service("redis-dispatch", "platform", False, stateful=True, runbook="Dispatch state for riders."),
    Service("kafka", "platform", False, stateful=True, runbook="Event bus. Broker disk alerts need a platform "
            "engineer to add storage; restarting brokers under disk pressure risks data loss."),
    Service("elasticsearch", "platform", False, stateful=True, max_replicas=9, replicas=6, runbook="Search cluster. Heap "
            "pressure and GC pauses: add data nodes (scale out, on-call approval)."),
    Service("payhub", "checkout", True, external=True, runbook="External card acquirer. Status page: status.payhub.example."),
    Service("maps-provider", "logistics", False, external=True, runbook="External maps and traffic API."),
    Service("sms-provider", "growth", False, external=True, runbook="External SMS gateway."),
]}

TEAMS = {"web", "platform", "checkout", "discovery", "logistics", "growth"}


@dataclass(frozen=True)
class Person:
    id: str
    name: str
    team: str
    roles: frozenset[str] = field(default_factory=frozenset)  # "incident_commander"


PEOPLE: dict[str, Person] = {p.id: p for p in [
    Person("U01", "Wei Jie Lim", "checkout"), Person("U02", "Priya Raman", "checkout"),
    Person("U03", "Marcus Ong", "platform"), Person("U04", "Siti Rahmat", "platform"),
    Person("U05", "Daniel Tay", "discovery"), Person("U06", "Aisha Karim", "discovery"),
    Person("U07", "Ken Ho", "logistics"), Person("U08", "Mei Chen", "logistics"),
    Person("U09", "Ravi Kumar", "growth"), Person("U10", "Joanne Teo", "web"),
    Person("U11", "Hui Min Goh", "platform", frozenset({"incident_commander"})),
]}

# Who is on call this week: (primary, secondary). The incident commander rota is separate.
ON_CALL = {"checkout": ("U01", "U02"), "platform": ("U03", "U04"), "discovery": ("U05", "U06"),
           "logistics": ("U07", "U08"), "growth": ("U09", "U09"), "web": ("U10", "U03")}
INCIDENT_COMMANDER = "U11"


@dataclass(frozen=True)
class ActionKind:
    risk: str          # low | medium | high
    needs: tuple[str, ...]  # fields the action must carry
    description: str


# The only remediation actions that exist. Risk decides who may run them (see policy.py).
ACTIONS: dict[str, ActionKind] = {
    "disable_feature_flag": ActionKind("low", ("target",), "turn off a feature flag (target is the flag name)"),
    "scale_out": ActionKind("low", ("target", "replicas"), "add replicas to a service, up to its limit"),
    "rollback": ActionKind("medium", ("target", "change_id"), "undo a deploy, config change or migration"),
    "restart": ActionKind("medium", ("target",), "rolling restart of a service's pods"),
    "failover_provider": ActionKind("high", ("target",), "switch payments to the backup acquirer (target payments)"),
}


def owner_of_flag(flag: str) -> str | None:
    return next((s.name for s in SERVICES.values() if flag in s.flags), None)


def neighbours(service: str) -> set[str]:
    """Services one hop away in either direction."""
    out = set(SERVICES[service].depends_on) if service in SERVICES else set()
    out |= {s.name for s in SERVICES.values() if service in s.depends_on}
    return out


def within_hops(a: str, b: str, hops: int = 2) -> bool:
    seen, frontier = {a}, {a}
    for _ in range(hops):
        frontier = {n for f in frontier for n in neighbours(f)} - seen
        seen |= frontier
    return b in seen
