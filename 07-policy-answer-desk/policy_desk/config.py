"""Settings. Every number the system depends on lives here."""

import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

PROJECT_DIR = Path(__file__).resolve().parent.parent
POLICY_DIR = Path(os.getenv("POLICY_DIR", str(PROJECT_DIR / "policies")))
INDEX_DB = Path(os.getenv("INDEX_DB", str(PROJECT_DIR / "data" / "index.db")))
LOG_DB = Path(os.getenv("LOG_DB", str(PROJECT_DIR / "data" / "questions.db")))

TODAY = date(2026, 12, 15)  # fixed, so "now" and "in March" mean the same thing on every run
COMPANY = "Meridian Freight"

# Search
TOP_K = 6                  # passages given to the model
CANDIDATES = 12            # taken from each of keyword and vector search before fusing
RRF_K = 60                 # reciprocal rank fusion constant
MIN_SIMILARITY = 0.30      # below this best cosine similarity (and no keyword hit), the answer is "not in the policies"

# Models
EMBED_MODEL = "text-embedding-3-small"
ANSWER_MODEL = os.getenv("ANSWER_MODEL", "gpt-5.4-mini")
MODEL_TIMEOUT_S = 60

# USD per million tokens (input, output), December 2026
PRICES_PER_MTOK = {"gpt-5.4-nano": (0.20, 1.25), "gpt-5.4-mini": (0.75, 4.50), "text-embedding-3-small": (0.02, 0.0)}

STAFF_API_KEY = os.getenv("STAFF_API_KEY", "")


def model_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICES_PER_MTOK.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000
