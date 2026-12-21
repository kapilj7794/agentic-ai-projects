"""Settings and the memory policy. Every rule about what may be remembered, for how long and for what purpose lives here."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

PROJECT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("MEMORY_DB", str(PROJECT_DIR / "data" / "memory.db")))

COMPANY_NAME = "Harbourline Systems"  # sells a cloud POS and inventory platform to shops and cafes in Singapore

# The demo runs on a fixed clock, so expiry (and therefore eval results) never drifts.
NOW = datetime(2026, 12, 19, 9, 0)


@dataclass(frozen=True)
class Kind:
    category: str
    subject: str             # "person" or "account": what the fact is attached to
    single: bool             # one current value at a time; a new value replaces the old one
    ttl_days: int | None     # forget this long after it was last heard, unless heard again
    description: str


# The only things the memory may hold. The model cannot invent a new kind of fact: the schema is a closed list.
PREDICATES: dict[str, Kind] = {
    "preferred_channel": Kind("contact_preference", "person", True, None, "how the person wants to be contacted: email, phone, WhatsApp, chat"),
    "preferred_language": Kind("contact_preference", "person", True, None, "the language the person wants us to use with them"),
    "contact_hours": Kind("contact_preference", "person", True, None, "when the person can or cannot be contacted"),
    "away": Kind("contact_preference", "person", True, 21, "a period the person will be away, as 'YYYY-MM-DD to YYYY-MM-DD'"),
    "role": Kind("business_profile", "person", True, None, "the person's job title"),
    "responsible_for": Kind("business_profile", "person", False, None, "an area the person looks after at their company"),
    "planned_change": Kind("business_profile", "account", False, 180, "a stated plan for the company: new outlet, move, launch, closure"),
    "uses_feature": Kind("product_usage", "account", False, None, "a part of our product the company uses"),
    "pain_point": Kind("feedback", "account", False, 180, "an ongoing complaint about our product or service"),
    "feature_request": Kind("feedback", "account", False, 365, "something the company wants the product to do"),
    "open_issue": Kind("support_case", "account", False, 60, "a current fault or problem they reported"),
    "considering_competitor": Kind("sales_signal", "account", False, 180, "a competing product the company itself says it is evaluating or moving to"),
    # Entitlements come from the billing system only. They are in the list so that a claim can be reported, and refused.
    "plan_tier": Kind("entitlement", "account", True, None, "the subscription plan"),
    "discount": Kind("entitlement", "account", False, None, "a discount"),
    "contract_price": Kind("entitlement", "account", False, None, "a contracted price"),
    "sla": Kind("entitlement", "account", True, None, "a contracted response or resolution time"),
    "licensed_modules": Kind("entitlement", "account", True, None, "the product modules on the contract"),
    "renewal_date": Kind("entitlement", "account", True, None, "the contract renewal date"),
}
EXTRACTABLE = [p for p in PREDICATES if p not in {"licensed_modules", "renewal_date"}]

# Written only from the system of record (seed data or a reviewer), never from a conversation.
PROTECTED = {p for p, k in PREDICATES.items() if k.category == "entitlement"}

# What may be remembered about a colleague who is mentioned but is not in the conversation: business contact details only.
THIRD_PARTY_PREDICATES = {"role", "responsible_for", "preferred_channel", "away"}

# Facts a conversation may close ("the printer works now", "we're not looking at Shopify any more").
ENDABLE = {"open_issue", "pain_point", "planned_change", "considering_competitor", "away", "responsible_for", "feature_request"}

# Kept even for a person who opted out of personalised memory: what is needed to serve them at all.
OPERATIONAL = {"contact_preference", "support_case"}

# Purpose limitation: who asks for memory, and why, decides what they get.
PURPOSES: dict[str, set[str]] = {
    "support": {"contact_preference", "business_profile", "product_usage", "feedback", "support_case", "entitlement"},
    "account_management": {"contact_preference", "business_profile", "product_usage", "feedback", "support_case",
                           "entitlement", "sales_signal"},
    "marketing": {"contact_preference", "product_usage"},  # and only for people who agreed to marketing
}

# How much each source is trusted when two disagree. A lower-trust source cannot overwrite a higher one by itself.
# "customer" is a person speaking about themselves or their company; "colleague" is a customer speaking about someone
# else at their company, so a person's own word outranks what a colleague says about them.
TRUST = {"system": 3, "reviewed": 3, "customer": 2, "colleague": 1, "agent": 1}

# Model that reads the conversations. Sonnet is the default: across 3 eval runs it missed 1 of 162 labelled decisions,
# against 6 for Haiku at medium effort (see the README). Haiku's price per token is a twentieth of Sonnet's; its misses are mostly safe ones.
MODEL = os.getenv("MEMORY_MODEL", "claude-sonnet-5-5")
EFFORT = os.getenv("MEMORY_EFFORT", "low")
MAX_OUTPUT_TOKENS = 8000
MODEL_TIMEOUT_S = 90

# USD per million tokens, December 2026. The instructions are the same for every conversation, so they are sent with
# a cache marker: reading them back from the cache costs a fraction of the input price, and writing them (once per
# five idle minutes) costs 1.25 times it.
PRICES_PER_MTOK = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_write": 2.50},
}

# API keys. The chat platform and support assistant use the service key; reviewers and the privacy officer use the
# staff key. If a key is missing, its endpoints refuse every request.
SERVICE_API_KEY = os.getenv("SERVICE_API_KEY", "")
STAFF_API_KEY = os.getenv("STAFF_API_KEY", "")


def model_cost_usd(model: str, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0,
                   cache_write_tokens: int = 0) -> float:
    """input_tokens is the uncached part of the prompt, as the API reports it."""
    p = PRICES_PER_MTOK.get(model)
    if not p:
        return 0.0
    return (input_tokens * p["input"] + output_tokens * p["output"] + cache_read_tokens * p["cache_read"]
            + cache_write_tokens * p["cache_write"]) / 1_000_000
