"""Settings, severity thresholds, timers and model prices."""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

PROJECT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("INCIDENT_DB", str(PROJECT_DIR / "data" / "incidents.db")))
SCENARIOS = PROJECT_DIR / "evals" / "scenarios.json"

# Grouping: an alert joins an open incident if it starts within this window and its service is this close in the graph
GROUP_WINDOW_MIN = 15
GROUP_HOPS = 2

# Severity, from the metrics (not from the model). Error rates in percent.
SEV1_ERROR_RATE = 5.0        # orders, payments or the gateway failing this much: checkout is broken
SEV2_ERROR_RATE = 1.0        # any customer-facing service
SEV2_LATENCY_FACTOR = 3.0    # p99 latency this many times its baseline
CHECKOUT_PATH = {"orders", "payments", "api-gateway", "web-app"}

# Paging: how long a page may go unacknowledged before it escalates to the next person
ACK_TIMEOUT_MIN = {"SEV1": 5, "SEV2": 15}

# Change window: a rollback may only target a change made this many hours before the incident
ROLLBACK_WINDOW_H = 6

# Model and the agent's limits
MODEL = os.getenv("TRIAGE_MODEL", "claude-haiku-5-5")
EFFORT = os.getenv("TRIAGE_EFFORT", "low")
MAX_TURNS = 12               # model calls per triage
MAX_TOOL_CALLS = 20
MAX_OUTPUT_TOKENS = 8000
MODEL_TIMEOUT_S = 90

PRICES_PER_MTOK = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.00, 10.00)}

# Secrets. If one is missing, the matching endpoints refuse every request.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
STAFF_API_KEY = os.getenv("STAFF_API_KEY", "")


def model_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICES_PER_MTOK.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000
