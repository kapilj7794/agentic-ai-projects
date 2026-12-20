"""Settings and limits. Every number the system depends on lives here."""

import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DB = Path(os.getenv("DATA_DB", str(PROJECT_DIR / "data" / "shop.db")))
LOG_DB = Path(os.getenv("LOG_DB", str(PROJECT_DIR / "data" / "questions.db")))

# The demo company runs on a fixed date, so "last month" (and therefore eval results) never drift.
TODAY = date(2026, 12, 15)
COMPANY = "Harbourview Home"

# Query limits
MAX_ROWS = 200                 # rows a query may return
ROWS_SHOWN_TO_MODEL = 40       # rows the model sees from each query (it is told when there are more)
QUERY_TIMEOUT_S = 3.0          # a query running longer is stopped
MAX_TURNS = 8                  # model turns per question
QUESTIONS_PER_USER_PER_DAY = 100

# The model
MODEL = os.getenv("MODEL", "mistralai/mistral-5-flash")
OPENROUTER_URL = "https://openrouter.ai/api/v1"
REASONING_EFFORT = os.getenv("REASONING_EFFORT", "low")
MODEL_TIMEOUT_S = 60

# USD per million tokens (input, output) on OpenRouter, December 2026. Used to report cost per question.
PRICES_PER_MTOK = {"mistralai/mistral-5-flash": (0.08, 0.24), "deepseek/deepseek-v4.1-flash": (0.05, 0.48)}

STAFF_API_KEY = os.getenv("STAFF_API_KEY", "")


def model_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICES_PER_MTOK.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000
