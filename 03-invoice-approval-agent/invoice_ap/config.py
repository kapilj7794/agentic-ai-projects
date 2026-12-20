"""Settings and finance rules. Every number the workflow depends on lives here."""

import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

PROJECT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("AP_DB", str(PROJECT_DIR / "data" / "ap.db")))
PAYMENTS_DIR = Path(os.getenv("AP_PAYMENTS_DIR", str(PROJECT_DIR / "data" / "payments")))

# The demo company runs on a fixed date, so due dates and discounts (and therefore eval results) never drift.
TODAY = date(2026, 12, 15)

# The company that receives the invoices
COMPANY_NAME = "Kestrel Home Retail Pte Ltd"
BASE_CURRENCY = "SGD"
FX_TO_SGD = {"SGD": 1.0, "USD": 1.35}  # fixed booking rates; a real system would read the day's rate
GST_RATE = 0.09                        # Singapore GST, charged only by GST-registered suppliers

# Matching rules
PRICE_TOLERANCE = 0.02         # a billed unit price may be up to 2% above the purchase order price
MONEY_TOLERANCE = 0.02         # rounding allowed when checking line, tax and total arithmetic
DUPLICATE_WINDOW_DAYS = 7      # same supplier, same total, dates this close: probably the same invoice again
MAX_INVOICE_AGE_DAYS = 365     # older invoice dates are treated as misread

# Approval limits, in SGD
AUTO_APPROVE_LIMIT = 2_000.00  # a clean, fully matched invoice up to this amount is approved with no person involved
DIRECTOR_LIMIT = 10_000.00     # above this, a finance director must approve as well as an AP manager

# Payment runs
PAYMENT_HORIZON_DAYS = 7       # a run pays everything due within this many days, plus any invoice whose discount ends sooner

# Model that reads the invoices
EXTRACT_MODEL = os.getenv("EXTRACT_MODEL", "claude-haiku-5-5")
EXTRACT_EFFORT = os.getenv("EXTRACT_EFFORT", "low")
MAX_OUTPUT_TOKENS = 8000
MODEL_TIMEOUT_S = 90
WORKERS = int(os.getenv("WORKERS", "4"))

# USD per million tokens (input, output), December 2026. Used to report cost per invoice.
PRICES_PER_MTOK = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}

# API secrets. If either is missing, the matching endpoints refuse every request.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
STAFF_API_KEY = os.getenv("STAFF_API_KEY", "")


def model_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICES_PER_MTOK.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000
