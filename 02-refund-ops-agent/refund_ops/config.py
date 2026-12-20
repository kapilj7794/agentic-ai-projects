"""Settings and business rules. Every number the workflow depends on lives here."""

import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

PROJECT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("STORE_DB", str(PROJECT_DIR / "data" / "store.db")))

# The demo store runs on a fixed date, so return windows (and therefore eval results) never drift.
TODAY = date(2026, 12, 15)

# Refund policy
RETURN_WINDOW_DAYS = 30      # days after delivery a damaged, defective or unwanted item can be refunded
AUTO_REFUND_LIMIT = 150.00   # refunds above this wait for a person to approve them
RISK_REFUND_COUNT = 2        # a customer with this many refunded orders recently...
RISK_LOOKBACK_DAYS = 90      # ...within this many days needs approval for the next one
LOST_AFTER_DAYS = 14         # a parcel still in transit this long after shipping counts as lost

# Triage agent
TRIAGE_MODEL = os.getenv("TRIAGE_MODEL", "gpt-5.4-mini")
AGENT_MAX_TURNS = 6

# Worker
WORKERS = int(os.getenv("WORKERS", "4"))
TICKET_TIMEOUT_S = 90
MAX_ATTEMPTS = 3
RETRY_BACKOFF_S = 2.0

# API secrets. If either is missing, the matching endpoints refuse every request.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
STAFF_API_KEY = os.getenv("STAFF_API_KEY", "")
