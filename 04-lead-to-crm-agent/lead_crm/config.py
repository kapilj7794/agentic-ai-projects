"""Settings and sales rules. Every number the workflow depends on lives here."""

import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

PROJECT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("CRM_DB", str(PROJECT_DIR / "data" / "crm.db")))
CHECKPOINT_DB = Path(os.getenv("CHECKPOINT_DB", str(PROJECT_DIR / "data" / "checkpoints.db")))

# The demo company runs on a fixed date, so timelines (and therefore eval results) never drift.
TODAY = date(2026, 12, 15)
COMPANY = "Tideline Systems"
MEETING_LINK = "https://meet.tideline.example/book"

# Where we sell, and which team covers it
TEAM_FOR_COUNTRY = {"SG": "SG-MY", "MY": "SG-MY", "ID": "SEA", "TH": "SEA", "VN": "SEA", "PH": "SEA",
                    "AU": "ANZ", "NZ": "ANZ"}
ENTERPRISE_EMPLOYEES = 1000      # companies this size or larger go to the enterprise team
FREE_EMAIL_DOMAINS = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "live.com", "proton.me"}
DUPLICATE_LEAD_DAYS = 30         # a second enquiry from the same person within this window joins the open lead

# Qualification score (0-100) and grades
GRADE_A, GRADE_B, GRADE_C = 70, 50, 30   # A and B get a rep and a reply; C and D go to the nurture list

# Model that reads the enquiries and writes the opening lines
READ_MODEL = os.getenv("READ_MODEL", "mistralai/mistral-5-flash")
OPENROUTER_URL = "https://openrouter.ai/api/v1"
REASONING_EFFORT = os.getenv("REASONING_EFFORT", "low")
# How structured output is requested. "function_calling" (a tool call) gave the same answer every time in testing;
# "json_schema" (a response format) made DeepSeek give different answers to the same enquiry, some invented.
STRUCTURED_METHOD = os.getenv("STRUCTURED_METHOD", "function_calling")
MODEL_TIMEOUT_S = 60
WORKERS = int(os.getenv("WORKERS", "4"))

# USD per million tokens (input, output) on OpenRouter, December 2026. Used to report cost per lead.
PRICES_PER_MTOK = {
    "deepseek/deepseek-v4.1-flash": (0.05, 0.48),
    "mistralai/mistral-5-flash": (0.08, 0.24),
}

# The opening lines a model writes must pass these checks, or a fixed sentence is used instead
OPENER_MAX_WORDS = 60
OPENER_BANNED_WORDS = ("discount", "free", "guarantee", "promise", "price", "pricing", "cost")
OPENER_BANNED_MARKS = ("%", "$", "http", "www.")

# API secrets. If either is missing, the matching endpoints refuse every request.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
STAFF_API_KEY = os.getenv("STAFF_API_KEY", "")


def model_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICES_PER_MTOK.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000
