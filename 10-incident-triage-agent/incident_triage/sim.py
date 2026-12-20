"""A simulated observability stack and infrastructure, loaded from one scenario: metrics, logs and the change log
that the agent's tools read, and the place where approved actions take effect.

A scenario says which actions really fix it. After one of those runs, every metric returns to its baseline, so the
system can check recovery the same way it would in production: by reading the metrics again.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from . import config
from .platform import SERVICES

_DEFAULT_METRICS = {"error_rate": (0.2, "%"), "p99_latency_ms": (300, "ms")}


def load_scenarios() -> dict[str, dict]:
    return {s["id"]: s for s in json.loads(config.SCENARIOS.read_text(encoding="utf-8"))}


class Stack:
    def __init__(self, scenario: dict):
        self.scenario = scenario
        self.at = datetime.fromisoformat(scenario["at"])
        self.fixed = False
        self.applied: list[dict] = []

    # ---- reads (the agent's tools use these) ----

    def metrics(self, service: str) -> list[dict]:
        if SERVICES.get(service) and SERVICES[service].external:
            return []
        spec = self.scenario["metrics"].get(service, {})
        out = []
        for name in dict.fromkeys([*_DEFAULT_METRICS, *spec]):
            if name in spec:
                m = spec[name]
                baseline, current = m["baseline"], m["current"]
                row = {"id": f"M-{service}-{name}", "metric": name, "unit": m.get("unit", _DEFAULT_METRICS.get(name, (0, ""))[1]),
                       "baseline": baseline, "current": baseline if self.fixed else current}
                if m.get("since") and not self.fixed:
                    row["changed_since"] = m["since"]
                for extra in ("peak", "recovered_at", "slo_max"):
                    if extra in m:
                        row[extra] = m[extra]
            else:
                baseline, unit = _DEFAULT_METRICS[name]
                row = {"id": f"M-{service}-{name}", "metric": name, "unit": unit, "baseline": baseline, "current": baseline}
            out.append(row)
        return out

    def logs(self, service: str, query: str = "") -> list[dict]:
        lines = [l for l in self.scenario["logs"] if l["service"] == service]
        if not lines and service in SERVICES and not SERVICES[service].external:
            lines = [{"id": f"L-{service}-ok", "service": service, "ts": self.scenario["at"][11:16] + ":00",
                      "level": "INFO", "msg": "health check passed"}]
        terms = [t for t in query.lower().split() if t]
        if terms:
            lines = [l for l in lines if any(t in l["msg"].lower() for t in terms)] or \
                    [{"id": None, "msg": f"no lines matching {query!r}; try fewer or other words, or no query"}]
        return sorted(lines, key=lambda l: l.get("ts") or "", reverse=True)[:15]

    def changes(self, service: str | None = None) -> list[dict]:
        since = self.at - timedelta(hours=24)
        rows = [c for c in self.scenario["changes"] if datetime.fromisoformat(c["at"]) >= since]
        if service and service != "all":
            rows = [c for c in rows if c["service"] == service]
        return sorted(rows, key=lambda c: c["at"], reverse=True)

    def change(self, change_id: str) -> dict | None:
        return next((c for c in self.scenario["changes"] if c["id"] == change_id), None)

    # ---- writes (approved or automatic actions) ----

    def apply(self, action: dict) -> dict:
        self.applied.append(action)
        for fix in self.scenario["fixed_by"]:
            if all(action.get(k) == v for k, v in fix.items()):
                self.fixed = True
        return {"applied": True, "now_fixed": self.fixed}

    def recovered(self, services: list[str]) -> bool:
        """True when every metric of these services is back near its baseline."""
        for s in services:
            for m in self.metrics(s):
                if m["current"] > max(m["baseline"] * 1.5, m["baseline"] + 0.5):
                    return False
        return True
