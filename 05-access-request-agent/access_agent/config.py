"""Settings and access rules. Every number the workflow depends on lives here."""

import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

PROJECT_DIR = Path(__file__).resolve().parent.parent
IDENTITY_DB = Path(os.getenv("IDENTITY_DB", str(PROJECT_DIR / "data" / "identity.db")))
REQUESTS_DB = Path(os.getenv("REQUESTS_DB", str(PROJECT_DIR / "data" / "requests.db")))

# The demo company runs on a fixed date, so expiry dates (and therefore eval results) never drift.
TODAY = date(2026, 12, 15)
COMPANY = "Meridian Freight"

# Longest a grant may last, by risk. A contractor's access also ends with their contract.
MAX_DAYS = {"low": 365, "medium": 180, "high": 7}

# The agent that reads requests
AGENT_MODEL = os.getenv("AGENT_MODEL", "gpt-5.4-mini")
AGENT_MAX_TURNS = 10
AGENT_TIMEOUT_S = 120
WORKERS = int(os.getenv("WORKERS", "4"))

# USD per million tokens (input, output), December 2026. Used to report cost per request.
PRICES_PER_MTOK = {"gpt-5.4-nano": (0.20, 1.25), "gpt-5.4-mini": (0.75, 4.50), "gpt-5.4": (2.50, 15.00)}

# API secrets. If either is missing, the matching endpoints refuse every request.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
STAFF_API_KEY = os.getenv("STAFF_API_KEY", "")


def model_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICES_PER_MTOK.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000
